"""Approval store (SQLite) and Discord request posting for held tool calls."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from ..config import settings
from ..coworker.crosspost import _budget_check, _sanitize
from .ledger import args_sha256
from .policy import get_policy

_DDL = """
CREATE TABLE IF NOT EXISTS pending_approvals (
  id TEXT PRIMARY KEY,
  actor TEXT NOT NULL,
  task_id TEXT,
  server TEXT NOT NULL,
  tool TEXT NOT NULL,
  args_json TEXT NOT NULL,
  args_sha256 TEXT NOT NULL,
  reason TEXT NOT NULL,
  requested_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  status TEXT NOT NULL,
  discord_message_id TEXT,
  decided_at TEXT,
  decided_by TEXT,
  args_summary TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS approval_meta (
  key TEXT PRIMARY KEY,
  value TEXT
);
"""

_WHY = {
    "world_effect": "world effect, not in ceiling",
    "not_in_allow": "not in ceiling",
    "ceiling_invalid": "ceiling file invalid",
}

_VALUE_MAX = 60
_SUMMARY_MAX = 400


def summarize_args(args: dict[str, Any]) -> str:
    """Short, sanitized `k=v` summary of call arguments (safe for Discord)."""
    parts: list[str] = []
    for key, value in args.items():
        text = _sanitize(str(value))
        if len(text) > _VALUE_MAX:
            text = text[: _VALUE_MAX - 3] + "..."
        parts.append(f"{key}={text}")
    return ", ".join(parts)[:_SUMMARY_MAX]


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


class ApprovalStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_DDL)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def create(
        self,
        *,
        actor: str,
        task_id: str | None,
        server: str,
        tool: str,
        args: dict[str, Any],
        reason: str,
        ttl_hours: float,
    ) -> dict[str, Any]:
        now = datetime.now(UTC)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT MAX(CAST(SUBSTR(id, 2) AS INTEGER)) FROM pending_approvals"
            ).fetchone()
            approval_id = f"A{(row[0] or 0) + 1}"
            conn.execute(
                "INSERT INTO pending_approvals (id, actor, task_id, server, tool, args_json,"
                " args_sha256, reason, requested_at, expires_at, status, args_summary)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    approval_id,
                    actor,
                    task_id,
                    server,
                    tool,
                    json.dumps(args, sort_keys=True, default=str),
                    args_sha256(args),
                    reason,
                    _iso(now),
                    _iso(now + timedelta(hours=ttl_hours)),
                    "pending",
                    summarize_args(args),
                ),
            )
        found = self.get(approval_id)
        assert found is not None
        return found

    def get(self, approval_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pending_approvals WHERE id = ?", (approval_id,)
            ).fetchone()
        return dict(row) if row else None

    def find_pending(self, actor: str, server: str, tool: str, sha: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pending_approvals WHERE status = 'pending' AND actor = ?"
                " AND server = ? AND tool = ? AND args_sha256 = ?"
                " ORDER BY CAST(SUBSTR(id, 2) AS INTEGER) DESC LIMIT 1",
                (actor, server, tool, sha),
            ).fetchone()
        return dict(row) if row else None

    def set_status(self, approval_id: str, status: str, **fields: Any) -> None:
        allowed = {"discord_message_id", "decided_at", "decided_by"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"unknown approval fields: {sorted(bad)}")
        cols = ["status = ?", *(f"{k} = ?" for k in fields)]
        with self._lock, self._connect() as conn:
            conn.execute(
                f"UPDATE pending_approvals SET {', '.join(cols)} WHERE id = ?",  # noqa: S608
                (status, *fields.values(), approval_id),
            )

    def list(self, status: str | None = "pending", limit: int = 50) -> list[dict[str, Any]]:
        query = (
            "SELECT id, actor, task_id, server, tool, args_sha256, reason, requested_at,"
            " expires_at, status, discord_message_id, decided_at, decided_by, args_summary"
            " FROM pending_approvals"
        )
        params: list[Any] = []
        if status:
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY CAST(SUBSTR(id, 2) AS INTEGER) DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(query, params).fetchall()]

    def expired_pending(self, now: datetime) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM pending_approvals WHERE status = 'pending'"
                " ORDER BY CAST(SUBSTR(id, 2) AS INTEGER)"
            ).fetchall()
        return [dict(r) for r in rows if datetime.fromisoformat(r["expires_at"]) <= now]

    def get_meta(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM approval_meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO approval_meta (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )


_store: ApprovalStore | None = None
_store_lock = threading.Lock()


def get_approval_store() -> ApprovalStore:
    global _store
    with _store_lock:
        if _store is None:
            _store = ApprovalStore(settings.db_path)
        return _store


def reset_approval_store_for_tests() -> None:
    global _store
    _store = None


def _actor_label(actor: str) -> str:
    if actor.startswith("flow:"):
        return "flow " + actor[len("flow:") :]
    return actor


def _message_text(row: dict[str, Any], ttl_hours: float) -> str:
    why = _WHY.get(row["reason"], row["reason"])
    return (
        f"[Fritz] Approval {row['id']}: {_actor_label(row['actor'])} wants "
        f"{row['server']}.{row['tool']} ({why}). Args: {row['args_summary']}. "
        f'Reply "approve {row["id"]}" or "deny {row["id"]}" within {ttl_hours:g}h.'
    )


async def _post_message(channel: str, content: str) -> str | None:
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            f"{settings.discord_mcp_url.rstrip('/')}/api/v1/channels/{channel}/messages",
            json={"content": content},
        )
        resp.raise_for_status()
        data = resp.json()
    return (
        str(data.get("message_id") or (data.get("message") or {}).get("id") or data.get("id") or "")
        or None
    )


async def request_approval(
    *,
    actor: str,
    task_id: str | None,
    server: str,
    tool: str,
    args: dict[str, Any],
    reason: str,
) -> dict[str, Any]:
    """Store a pending approval and post it to Discord (reusing an identical pending one)."""
    store = get_approval_store()
    sha = args_sha256(args)
    existing = await asyncio.to_thread(store.find_pending, actor, server, tool, sha)
    if existing:
        return {"approval_id": existing["id"], "posted": False, "refused": None}

    channel = settings.sfb_channels.get("approvals", "")
    if not channel:
        return {"approval_id": None, "posted": False, "refused": "no_approvals_channel"}

    allowed, _ = await asyncio.to_thread(_budget_check, "approvals", "fritz", None)
    if not allowed:
        return {"approval_id": None, "posted": False, "refused": "approval_budget"}

    ttl_hours = get_policy().ttl_hours
    row = await asyncio.to_thread(
        lambda: store.create(
            actor=actor,
            task_id=task_id,
            server=server,
            tool=tool,
            args=args,
            reason=reason,
            ttl_hours=ttl_hours,
        )
    )
    try:
        message_id = await _post_message(channel, _message_text(row, ttl_hours))
    except Exception:
        return {"approval_id": row["id"], "posted": False, "refused": None}
    if message_id:
        await asyncio.to_thread(
            store.set_status, row["id"], "pending", discord_message_id=message_id
        )
    return {"approval_id": row["id"], "posted": True, "refused": None}
