"""Approval store (SQLite) and Discord request posting for held tool calls."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from ..config import settings
from ..coworker.crosspost import _budget_check, _sanitize
from . import classify
from .context import ApprovalToken, approval_token, start_run
from .ledger import args_sha256, get_ledger
from .policy import get_policy, reset_policy_cache

logger = logging.getLogger(__name__)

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


_SECRET_KEY_RE = re.compile(
    r"pass|pwd|secret|token|api_?key|auth|credential|cookie|session|bearer", re.IGNORECASE
)


def _summarize_item(key: str, value: Any) -> list[str]:
    if _SECRET_KEY_RE.search(key):
        return [f"{key}=[redacted]"]
    if isinstance(value, dict):
        return [p for k, v in value.items() for p in _summarize_item(f"{key}.{k}", v)]
    if isinstance(value, list | tuple):
        return [p for i, v in enumerate(value) for p in _summarize_item(f"{key}[{i}]", v)]
    prefix = f"{key}="
    text = _sanitize(f"{prefix}{value}")
    if not text.startswith(prefix):  # the key itself was caught by a secret pattern
        return [text[:_VALUE_MAX]]
    shown = text[len(prefix) :]
    if len(shown) > _VALUE_MAX:
        shown = shown[: _VALUE_MAX - 3] + "..."
    return [prefix + shown]


def summarize_args(args: dict[str, Any]) -> str:
    """Short, sanitized `k=v` summary of call arguments (safe for Discord).

    Values under secret-looking keys are redacted whole; nested dicts and lists
    are walked with the same rule; everything else goes through the crosspost
    sanitizer on the joined `key=value` text.
    """
    parts: list[str] = []
    for key, value in args.items():
        parts.extend(_summarize_item(str(key), value))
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
        """Newest identical pending request that has not passed expires_at (else None)."""
        now = datetime.now(UTC)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM pending_approvals WHERE status = 'pending' AND actor = ?"
                " AND server = ? AND tool = ? AND args_sha256 = ?"
                " ORDER BY CAST(SUBSTR(id, 2) AS INTEGER) DESC",
                (actor, server, tool, sha),
            ).fetchall()
        for row in rows:
            if datetime.fromisoformat(row["expires_at"]) > now:
                return dict(row)
        return None

    @staticmethod
    def _set_clause(status: str, fields: dict[str, Any]) -> tuple[str, tuple]:
        allowed = {"discord_message_id", "decided_at", "decided_by"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"unknown approval fields: {sorted(bad)}")
        cols = ["status = ?", *(f"{k} = ?" for k in fields)]
        return ", ".join(cols), (status, *fields.values())

    def set_status(self, approval_id: str, status: str, **fields: Any) -> None:
        clause, params = self._set_clause(status, fields)
        with self._lock, self._connect() as conn:
            conn.execute(
                f"UPDATE pending_approvals SET {clause} WHERE id = ?",  # noqa: S608
                (*params, approval_id),
            )

    def transition(self, approval_id: str, from_status: str, to_status: str, **fields: Any) -> bool:
        """Atomic compare-and-set of the status. True only for the caller that moved the row."""
        clause, params = self._set_clause(to_status, fields)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                f"UPDATE pending_approvals SET {clause} WHERE id = ? AND status = ?",  # noqa: S608
                (*params, approval_id, from_status),
            )
            return cur.rowcount == 1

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


# --- Reply polling, decisions, execution, expiry -------------------------------------

REPLY_RE = re.compile(r"^\s*(approve|allow|deny)\s+(A\d+)\s*$", re.IGNORECASE)

# A reply must not predate its request (guards against "approve A5" typed before a
# different A5 existed); this much clock skew between Discord and Fritz is tolerated.
_REQUEST_SKEW = timedelta(seconds=60)

# Only exact names are written into ceilings.yaml; glob characters would widen the grant.
_PATTERN_PART_RE = re.compile(r"^[A-Za-z0-9_.:\-]+$")


def parse_reply(message: dict, operator_id: str) -> tuple[str, str] | None:
    """(verb_lower, approval_id_upper) for an operator reply, else None."""
    operator = str(operator_id or "").strip()
    if not operator:
        return None
    author = message.get("author_id")
    if author is None or str(author).strip() != operator:
        return None
    content = message.get("content")
    if not isinstance(content, str):
        return None
    match = REPLY_RE.match(content)
    if not match:
        return None
    return match.group(1).lower(), match.group(2).upper()


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment


def _ledger(kind: str, **fields: Any) -> None:
    try:
        get_ledger().append(kind, **fields)
    except Exception as exc:  # noqa: BLE001 - ledger trouble must not break the poll
        logger.error("ledger append failed (%s): %s", kind, exc)


def _row_fields(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "approval_id": row["id"],
        "actor": row["actor"],
        "task_id": row["task_id"],
        "server": row["server"],
        "tool": row["tool"],
        "args_sha256": row["args_sha256"],
    }


def _close_task(task_id: str | None, approval_id: str, status: str, reason: str | None) -> None:
    """Move a one-off task parked on this approval to done/failed (others untouched)."""
    if not task_id:
        return
    from ..engine.sqlite_store import get_store

    store = get_store()
    task = store.todo_get(task_id)
    if not task or task.get("status") != "awaiting_approval":
        return
    meta = task.get("metadata") or {}
    if not isinstance(meta, dict) or meta.get("approval_id") != approval_id:
        return
    now = datetime.now(UTC).isoformat()
    if reason:
        meta["failure_reason"] = reason
    item = {**task, "status": status, "updated_at": now, "metadata": meta}
    if status == "done":
        item["completed_at"] = now
    store.todo_upsert(item)


async def _close_task_async(
    task_id: str | None, approval_id: str, status: str, reason: str | None
) -> None:
    try:
        await asyncio.to_thread(_close_task, task_id, approval_id, status, reason)
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not close task %s for %s: %s", task_id, approval_id, exc)


async def _confirm(text: str) -> None:
    channel = settings.sfb_channels.get("approvals", "")
    if not channel:
        return
    try:
        await _post_message(channel, text)
    except Exception as exc:  # noqa: BLE001 - a confirmation is best effort
        logger.warning("approval confirmation post failed: %s", exc)


async def _fetch_messages(channel: str) -> list[dict]:
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"{settings.discord_mcp_url.rstrip('/')}/api/v1/channels/{channel}/messages",
            params={"limit": 50},
        )
        resp.raise_for_status()
        data = resp.json()
    if not isinstance(data, dict) or data.get("success") is False:
        raise RuntimeError(f"discord-mcp returned no messages: {str(data)[:200]}")
    messages = data.get("messages") or []
    return [m for m in messages if isinstance(m, dict)]


async def _extend_ceiling(row: dict[str, Any], args: dict[str, Any]) -> None:
    """Append the exact call pattern to the actor's ceiling (allow verb only)."""
    parts = [row["server"], row["tool"]]
    pattern = f"{row['server']}.{row['tool']}"
    if "operation" in args:
        op = str(args["operation"])
        parts.append(op)
        pattern += f"[operation={op}]"
    if not all(_PATTERN_PART_RE.match(p) for p in parts):
        logger.warning("approval %s: not extending ceiling, unsafe pattern", row["id"])
        return
    policy = await asyncio.to_thread(get_policy)
    if not policy.valid:
        logger.warning("approval %s: not extending ceiling, ceilings file invalid", row["id"])
        return
    world_effect = row["reason"] == "world_effect"
    if not world_effect:
        try:
            world_effect = await classify.is_world_effect(row["server"], row["tool"], args, policy)
        except Exception:  # noqa: BLE001 - unknown means world effect
            world_effect = True
    await asyncio.to_thread(
        policy.extend,
        settings.ceilings_path,
        row["actor"],
        pattern,
        world_effect=world_effect,
    )
    reset_policy_cache()
    await asyncio.to_thread(
        _ledger,
        "ceiling_extended",
        **_row_fields(row),
        pattern=pattern,
        world_effect=world_effect,
        reason="allow",
    )


async def _execute(row: dict[str, Any], args: dict[str, Any]) -> bool:
    """Run exactly the stored call, as the original actor, with a one-shot token."""
    from ..mcp.tools import fleet_bridge

    token = ApprovalToken(row["id"], row["args_sha256"], row["server"], row["tool"])
    try:
        with start_run(row["actor"], row["task_id"]):
            reset = approval_token.set(token)
            try:
                out = await fleet_bridge.fleet_call_tool(
                    server=row["server"], tool=row["tool"], arguments=args
                )
            finally:
                approval_token.reset(reset)
    except Exception as exc:  # noqa: BLE001
        logger.warning("approval %s: execution raised: %s", row["id"], exc)
        return False
    if not token.used:
        logger.warning("approval %s: token not consumed, call was not the stored one", row["id"])
        return False
    return bool(isinstance(out, dict) and out.get("success"))


async def _decide(
    store: ApprovalStore, verb: str, approval_id: str, sent_at: datetime, author: str
) -> bool:
    row = await asyncio.to_thread(store.get, approval_id)
    if row is None or row["status"] != "pending":
        return False
    requested = datetime.fromisoformat(row["requested_at"])
    expires = datetime.fromisoformat(row["expires_at"])
    if sent_at > expires or sent_at < requested - _REQUEST_SKEW:
        return False
    decided = {"decided_at": _iso(datetime.now(UTC)), "decided_by": author}

    if verb == "deny":
        if not await asyncio.to_thread(
            store.transition, approval_id, "pending", "denied", **decided
        ):
            return False
        await asyncio.to_thread(
            _ledger, "approval_denied", **_row_fields(row), reason="denied", decided_by=author
        )
        await _close_task_async(row["task_id"], approval_id, "failed", "denied")
        await _confirm(f"{approval_id} denied.")
        return True

    if not await asyncio.to_thread(store.transition, approval_id, "pending", "approved", **decided):
        return False
    await asyncio.to_thread(
        _ledger, "approval_granted", **_row_fields(row), reason=verb, decided_by=author
    )
    try:
        args = json.loads(row["args_json"])
    except ValueError:
        args = None
    valid_args = isinstance(args, dict) and args_sha256(args) == row["args_sha256"]
    if not valid_args:
        logger.warning("approval %s: stored args do not match their hash", approval_id)
    if verb == "allow" and valid_args:
        try:
            await _extend_ceiling(row, args)
        except Exception as exc:  # noqa: BLE001
            logger.warning("approval %s: ceiling extension failed: %s", approval_id, exc)
    ok = await _execute(row, args) if valid_args else False
    await asyncio.to_thread(store.transition, approval_id, "approved", "executed")
    await _close_task_async(row["task_id"], approval_id, "done" if ok else "failed", None)
    await _confirm(f"{approval_id} approved - executed ({'ok' if ok else 'failed'}).")
    return True


async def _expire(store: ApprovalStore, now: datetime) -> int:
    count = 0
    for row in await asyncio.to_thread(store.expired_pending, now):
        moved = await asyncio.to_thread(
            store.transition, row["id"], "pending", "expired", decided_at=_iso(now)
        )
        if not moved:
            continue
        count += 1
        await asyncio.to_thread(_ledger, "approval_expired", **_row_fields(row), reason="expired")
        await _close_task_async(row["task_id"], row["id"], "failed", "expired")
        await _confirm(f"{row['id']} expired.")
    return count


async def _poll(now: datetime, result: dict[str, int]) -> None:
    channel = settings.sfb_channels.get("approvals", "")
    if not channel:
        return
    try:
        messages = await _fetch_messages(channel)
    except Exception as exc:  # noqa: BLE001
        # Without the replies we cannot tell a late-polled approval from silence, so
        # nothing expires on this tick (Review Focus 1).
        logger.warning("approval poll: fetching replies failed: %s", exc)
        return

    store = get_approval_store()
    last_raw = await asyncio.to_thread(store.get_meta, "last_message_id")
    last = int(last_raw) if last_raw and last_raw.isascii() and last_raw.isdigit() else 0
    fresh: list[tuple[int, dict]] = []
    for message in messages:
        mid = str(message.get("id", ""))
        if mid.isascii() and mid.isdigit() and int(mid) > last:
            fresh.append((int(mid), message))
    fresh.sort(key=lambda pair: pair[0])

    operator = settings.discord_operator_user_id
    for _, message in fresh:
        parsed = parse_reply(message, operator)
        if parsed is None:
            continue
        sent_at = _parse_ts(message.get("timestamp"))
        if sent_at is None:
            continue
        verb, approval_id = parsed
        author = str(message.get("author_id")).strip()
        if await _decide(store, verb, approval_id, sent_at, author):
            result["decided"] += 1

    if fresh:
        await asyncio.to_thread(store.set_meta, "last_message_id", str(fresh[-1][0]))
    result["expired"] += await _expire(store, now)


async def poll_approvals(now: datetime | None = None) -> dict:
    """Apply operator replies from the approvals channel, then expire stale requests.

    Never raises; returns {"decided": int, "expired": int}.
    """
    result = {"decided": 0, "expired": 0}
    try:
        await _poll(now or datetime.now(UTC), result)
    except Exception:  # noqa: BLE001 - the maintenance tick must keep running
        logger.exception("approval poll failed")
    return result
