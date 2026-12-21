"""Dispatch recurring pulse tasks to coworker executors."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from ..ceiling.context import start_run
from .artifact_pack import run_artifact_pack
from .board_pack import run_board_pack
from .check_email import run_check_email
from .common import coworker_type
from .contribution_watch import run_contribution_dogfood
from .day_prep import run_day_prep
from .devices_watch import run_devices_watch
from .docs_drift import run_docs_drift
from .fleet_pulse import run_fleet_pulse
from .grade_watch import run_grade_watch
from .inbox_briefing import run_inbox_briefing
from .morning_brief import run_morning_brief
from .pc_supervision_watch import (
    run_disk_watch,
    run_gpu_vram_watch,
    run_task_backlog_watch,
    run_workflow_health_watch,
)
from .scribe_watch import run_scribe_watch
from .surveillance_watch import run_surveillance_watch
from .weekly_report_pdf import run_weekly_report_pdf

logger = logging.getLogger("fleet_agent.coworker.tasks")

_COWORKER_RUNNERS = {
    "fleet_pulse": run_fleet_pulse,
    "inbox_briefing": run_inbox_briefing,
    "docs_drift": run_docs_drift,
    "grade_watch": run_grade_watch,
    "day_prep": run_day_prep,
    "morning_brief": run_morning_brief,
    "weekly_report_pdf": run_weekly_report_pdf,
    "board_pack": run_board_pack,
    "artifact_pack": run_artifact_pack,
    "devices_watch": run_devices_watch,
    "scribe_watch": run_scribe_watch,
    "surveillance_watch": run_surveillance_watch,
    "check_email": run_check_email,
    "gpu_vram_watch": run_gpu_vram_watch,
    "workflow_health_watch": run_workflow_health_watch,
    "task_backlog_watch": run_task_backlog_watch,
    "disk_watch": run_disk_watch,
    "contribution_dogfood": run_contribution_dogfood,
}


async def execute_recurring_task(task: dict[str, Any]) -> dict[str, Any]:
    """Run a recurring pulse task. Returns executor result summary."""
    flow = coworker_type(task)
    if flow and flow in _COWORKER_RUNNERS:
        with start_run(f"flow:{flow}", task.get("id")) as state:
            result = await _COWORKER_RUNNERS[flow](deliver=True)
        if state.held_approval_id:
            return _held_result(flow, state.held_approval_id)
        return {
            "handler": flow,
            "success": result.get("success", False),
            "message": result.get("message", ""),
            "artifact_path": result.get("artifact_path") or result.get("pdf_path"),
        }

    with start_run("router", task.get("id")) as state:
        out = await _execute_router_task(task)
    if state.held_approval_id:
        return _held_result("router", state.held_approval_id)
    return out


def _held_result(handler: str, approval_id: str) -> dict[str, Any]:
    return {
        "handler": handler,
        "success": False,
        "status": "held",
        "approval_id": approval_id,
        "message": f"held for approval {approval_id}",
    }


async def _call(server: str, tool: str, args: dict) -> dict[str, Any]:
    """Dispatch one fleet tool call in-process (guarded and ledgered)."""
    from ..mcp.tools.fleet_bridge import fleet_call_tool

    return await fleet_call_tool(server=server, tool=tool, arguments=args)


async def _execute_router_task(task: dict[str, Any]) -> dict[str, Any]:
    """Keyword dispatch, then LLM routing, for a non-flow task."""
    task_lower = (task.get("task") or "").lower()

    try:
        if "arxiv" in task_lower or "paper" in task_lower:
            from ..llm_client import chat_completion

            query = await chat_completion(
                [
                    {
                        "role": "system",
                        "content": "Extract a short arxiv search query. Reply with ONLY the query.",
                    },
                    {"role": "user", "content": task["task"]},
                ]
            )
            await _call("arxiv", "search_papers", {"query": query, "limit": 3})
            return {"handler": "arxiv", "success": True, "message": f"Searched arxiv: {query}"}

        if any(k in task_lower for k in ("speak", "sonnet", "say", "tts")):
            from ..llm_client import chat_completion

            text = await chat_completion(
                [
                    {
                        "role": "system",
                        "content": "Extract what text to speak. Reply with ONLY the text to speak.",
                    },
                    {"role": "user", "content": task["task"]},
                ]
            )
            await _call("speech", "speech_say", {"text": text})
            return {"handler": "speech", "success": True, "message": "Speech dispatched"}

        if any(k in task_lower for k in ("yahboom", "robot", "car", "patrol")):
            await _call("yahboom", "yahboom_patrol", {"enable": True})
            return {"handler": "yahboom", "success": True, "message": "Patrol dispatched"}

        if any(k in task_lower for k in ("browser", "chrome", "website", "tab")):
            await _call("browser", "browser_open", {"urls": task.get("urls", [])})
            return {"handler": "browser", "success": True, "message": "Browser dispatched"}

        from ..llm_client import chat_completion

        route = await chat_completion(
            [
                {
                    "role": "system",
                    "content": (
                        "You are a task router. Output JSON: "
                        '{"server":"...","tool":"...","args":{...}}'
                    ),
                },
                {"role": "user", "content": task["task"]},
            ]
        )
        return {"handler": "router", "success": True, "message": route[:200]}

    except Exception as exc:
        logger.exception("Recurring task failed: %s", task.get("task", "")[:80])
        return {"handler": "error", "success": False, "message": str(exc)}


def touch_recurring_task(store: Any, task: dict[str, Any]) -> None:
    """Mark recurring task as fired for today."""
    task = dict(task)
    if "group_name" in task and "group" not in task:
        task["group"] = task["group_name"]
    task["updated_at"] = datetime.now(UTC).isoformat()
    store.todo_upsert(task)


def coworker_sends_own_email(result: dict[str, Any]) -> bool:
    """Coworker flows deliver their own report email when configured."""
    return result.get("handler") in _COWORKER_RUNNERS
