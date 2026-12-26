"""Approval reply polling, decisions, execution and expiry.

Split out of approvals.py (store + request posting). poll_approvals is re-exported
from fleet_agent.ceiling.approvals.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from ..config import settings
from . import classify
from .approvals import ApprovalStore, _iso, _post_message, get_approval_store
from .context import ApprovalToken, approval_token, start_run
from .ledger import args_sha256, get_ledger
from .policy import get_policy, reset_policy_cache

logger = logging.getLogger(__name__)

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
        stored = json.loads(row["args_json"])
    except ValueError:
        stored = None
    # None means unusable: not a dict, or not the arguments that were approved.
    args: dict[str, Any] | None = None
    if isinstance(stored, dict) and args_sha256(stored) == row["args_sha256"]:
        args = stored
    if args is None:
        logger.warning("approval %s: stored args do not match their hash", approval_id)
    if verb == "allow" and args is not None:
        try:
            await _extend_ceiling(row, args)
        except Exception as exc:  # noqa: BLE001
            logger.warning("approval %s: ceiling extension failed: %s", approval_id, exc)
    ok = await _execute(row, args) if args is not None else False
    await asyncio.to_thread(store.transition, approval_id, "approved", "executed")
    await _close_task_async(row["task_id"], approval_id, "done" if ok else "failed", None)
    await _confirm(f"{approval_id} approved - executed ({'ok' if ok else 'failed'}).")
    return True


async def _expire_one(store: ApprovalStore, row: dict[str, Any], now: datetime) -> bool:
    moved = await asyncio.to_thread(
        store.transition, row["id"], "pending", "expired", decided_at=_iso(now)
    )
    if not moved:
        return False
    await asyncio.to_thread(_ledger, "approval_expired", **_row_fields(row), reason="expired")
    await _close_task_async(row["task_id"], row["id"], "failed", "expired")
    await _confirm(f"{row['id']} expired.")
    return True


async def _expire(store: ApprovalStore, now: datetime) -> int:
    count = 0
    for row in await asyncio.to_thread(store.expired_pending, now):
        try:
            if await _expire_one(store, row, now):
                count += 1
        except Exception:  # noqa: BLE001 - one bad row must not block the rest
            logger.exception("approval %s: expiry failed", row.get("id"))
    return count


async def _handle_message(
    store: ApprovalStore, message: dict, operator: str, result: dict[str, int]
) -> None:
    parsed = parse_reply(message, operator)
    if parsed is None:
        return
    sent_at = _parse_ts(message.get("timestamp"))
    if sent_at is None:
        return
    verb, approval_id = parsed
    author = str(message.get("author_id")).strip()
    if await _decide(store, verb, approval_id, sent_at, author):
        result["decided"] += 1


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
    for mid, message in fresh:
        try:
            await _handle_message(store, message, operator, result)
        except Exception:  # noqa: BLE001 - the cursor still moves past a message that raises
            logger.exception("approval poll: message %s failed", mid)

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
