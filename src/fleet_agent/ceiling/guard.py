"""The ceiling guard: one check before every fleet_call_tool dispatch."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fleet_agent.ceiling import approvals, classify
from fleet_agent.ceiling.context import (
    approval_token,
    call_task_id,
    current_actor,
    is_interactive,
    run_state,
)
from fleet_agent.ceiling.ledger import args_sha256, get_ledger
from fleet_agent.ceiling.policy import get_policy

logger = logging.getLogger(__name__)


def _append(kind: str, **fields: Any) -> None:
    """Ledger one line. Disk trouble is logged, never turned into a blocked call."""
    try:
        get_ledger().append(kind, **fields)
    except Exception as exc:  # noqa: BLE001 - the ledger must never break a call
        logger.error("ledger append failed (%s): %s", kind, exc)


def _fields(server: str, tool: str, args: dict) -> dict[str, Any]:
    return {
        "actor": current_actor(),
        "task_id": call_task_id.get(),
        "server": server,
        "tool": tool,
        "args_sha256": args_sha256(args),
    }


def _refused(server: str, tool: str, reason: str) -> dict[str, Any]:
    return {
        "success": False,
        "status": "refused",
        "reason": reason,
        "message": f"Call {server}.{tool} refused by tool ceiling ({reason}).",
        "data": {},
    }


def _mode() -> str:
    from fleet_agent.config import settings

    return str(settings.ceiling_mode or "observe").strip().lower()


async def check_call(
    server: str, tool: str, args: dict, *, known_server: bool, raw_url: bool
) -> dict | None:
    """Check one outgoing call. None means proceed; a dict is the response to return.

    An unexpected error inside the guard never escapes: observe mode lets the call
    proceed (the error is logged), enforce mode refuses it with reason guard_error.
    """
    try:
        return await _check_call(server, tool, args, known_server=known_server, raw_url=raw_url)
    except Exception as exc:  # noqa: BLE001 - containment boundary
        logger.exception("ceiling guard error for %s.%s: %s", server, tool, exc)
        if _mode() != "enforce":
            return None
        try:
            fields = _fields(server, tool, args)
            await asyncio.to_thread(_append, "call_refused", **fields, reason="guard_error")
        except Exception:  # noqa: BLE001 - best effort
            logger.error("could not ledger guard_error for %s.%s", server, tool)
        return _refused(server, tool, "guard_error")


async def _check_call(
    server: str, tool: str, args: dict, *, known_server: bool, raw_url: bool
) -> dict | None:
    base = _fields(server, tool, args)
    actor = base["actor"]

    token = approval_token.get()
    if (
        token is not None
        and not token.used
        and token.server == server
        and token.tool == tool
        and token.args_sha256 == base["args_sha256"]
    ):
        token.used = True
        await asyncio.to_thread(
            _append, "call_admitted", **base, approval_id=token.approval_id, reason="approved"
        )
        return None

    state = run_state.get()
    if state is not None and state.held_approval_id:
        held_id = state.held_approval_id
        await asyncio.to_thread(
            _append, "call_refused", **base, approval_id=held_id, reason="run_held"
        )
        return {
            "success": False,
            "status": "held",
            "approval_id": held_id,
            "message": f"Run is held on approval {held_id}; call {server}.{tool} not made.",
            "data": {},
        }

    if is_interactive(actor):
        await asyncio.to_thread(_append, "call_admitted", **base, reason="interactive")
        return None

    policy = await asyncio.to_thread(get_policy)
    world_effect = True
    if known_server and not raw_url:
        world_effect = await classify.is_world_effect(server, tool, args, policy)
    verdict = policy.evaluate(
        actor,
        server,
        tool,
        args,
        world_effect=world_effect,
        known_server=known_server,
        raw_url=raw_url,
    )

    if verdict.action == "admit":
        await asyncio.to_thread(_append, "call_admitted", **base, reason=verdict.reason)
        return None

    if _mode() != "enforce":
        kind = "would_ask" if verdict.action == "ask" else "would_refuse"
        await asyncio.to_thread(_append, kind, **base, reason=verdict.reason)
        return None

    if verdict.action == "refuse":
        await asyncio.to_thread(_append, "call_refused", **base, reason=verdict.reason)
        return _refused(server, tool, verdict.reason)

    res = await approvals.request_approval(
        actor=actor,
        task_id=base["task_id"],
        server=server,
        tool=tool,
        args=args,
        reason=verdict.reason,
    )
    approval_id = res.get("approval_id")
    if res.get("refused") or not approval_id:
        reason = res.get("refused") or "approval_failed"
        await asyncio.to_thread(_append, "call_refused", **base, reason=reason)
        return _refused(server, tool, reason)

    await asyncio.to_thread(
        _append, "approval_requested", **base, approval_id=approval_id, reason=verdict.reason
    )
    if state is not None:
        state.held_approval_id = approval_id
    return {
        "success": False,
        "status": "awaiting_approval",
        "approval_id": approval_id,
        "message": (
            f"Call {server}.{tool} needs approval ({verdict.reason}); "
            f"approval {approval_id} is pending."
        ),
        "data": {},
    }


def record_result(server: str, tool: str, args: dict, ok: bool) -> None:
    """Ledger the outcome of a dispatched call (sync; run it in a thread from async code)."""
    try:
        _append("call_result", **_fields(server, tool, args), ok=bool(ok))
    except Exception as exc:  # noqa: BLE001 - the call already happened
        logger.error("could not record call result for %s.%s: %s", server, tool, exc)
