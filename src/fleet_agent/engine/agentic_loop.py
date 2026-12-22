"""Autonomous agent loop - picks up pending tasks and executes them.

This is the core loop that makes Fritz an autonomous agent rather than a
passive tool provider. It runs every AGENTIC_INTERVAL seconds and:

1. Checks for active workflow instances and advances them
2. Picks up ALL pending non-recurring tasks and executes them
3. Runs periodic maintenance (stale task detection, memory lint)
4. Logs every tick to the internal log store for observability
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any

from ..ceiling.context import acting_as, start_run

logger = logging.getLogger("fleet_agent.engine.agentic_loop")

_HELD_STATUSES = ("held", "awaiting_approval")

_APPROVAL_POLL_SECONDS = 60.0

_AGENTIC_TASK: asyncio.Task | None = None
_APPROVAL_TASK: asyncio.Task | None = None


def _get_interval() -> int:
    try:
        from ..settings_store import get_settings_store

        return int(get_settings_store().get("agentic_loop_interval", 30))
    except Exception:
        return 30


def _get_max_instance_age_hours() -> float:
    try:
        from ..settings_store import get_settings_store

        return float(get_settings_store().get("workflow_instance_max_age_hours", 6))
    except Exception:
        return 6.0


def _get_max_instance_history_len() -> int:
    try:
        from ..settings_store import get_settings_store

        return int(get_settings_store().get("workflow_instance_max_history", 50))
    except Exception:
        return 50


async def _reap_if_stalled(instance: Any) -> bool:
    """Force-archive a workflow instance that has run too long or cycled too
    many times without reaching a terminal node.

    get_active_instance() just returns the most-recently-touched non-archived
    row with no completion check, so a workflow oscillating between two nodes
    (e.g. gate <-> review, each hop resetting failure_count since it's a move
    to a *different* node) refreshes its own updated_at forever and never
    stops winning that query - which starves _handle_task_tick() from ever
    running. (Found 2026-09-08: a leftover 'gate-test' instance did exactly
    this from 2026-08-30 onward, blocking a week of real task processing.)
    This is a hard ceiling independent of the existing blocked/failure_count
    mechanism, which only detects a stall at the *same* node.
    """
    from ..engine.sqlite_store import get_store
    from ..log_store import get_log_store

    try:
        started = datetime.fromisoformat(instance.started_at)
    except ValueError:
        started = datetime.now(UTC)
    age_hours = (datetime.now(UTC) - started).total_seconds() / 3600
    max_age = _get_max_instance_age_hours()
    max_history = _get_max_instance_history_len()

    if age_hours <= max_age and len(instance.history) <= max_history:
        return False

    reason = (
        f"stalled: age={age_hours:.1f}h (max {max_age}h), "
        f"history={len(instance.history)} entries (max {max_history})"
    )
    logger.error("Reaping stalled workflow instance '%s': %s", instance.workflow_name, reason)
    logs = get_log_store()
    logs.add("error", f"Reaped stalled workflow '{instance.workflow_name}': {reason}", "agentic")

    store = get_store()
    instance.blocked = True
    instance.blocked_reason = reason
    store.save_instance(instance)
    store.log_event(instance.workflow_name, "blocked", reason)
    store.archive_instance(instance)
    return True


async def _execute_nonrecurring_task(task: dict[str, Any]) -> dict[str, Any]:
    """Execute a non-recurring task and mark it done.

    For coworker-labelled tasks: dispatches to the registered runner.
    For script-linked tasks: runs the script.
    For arbitrary tasks: uses LLM routing then dispatches the generated plan.
    """
    from ..coworker.common import coworker_type
    from ..coworker.tasks import execute_recurring_task

    # Delegate to the same runner chain as the scheduler for coworker tasks
    flow = coworker_type(task)
    if flow:
        return await execute_recurring_task(task)

    # Script-linked tasks
    meta = task.get("metadata") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except json.JSONDecodeError:
            meta = {}
    script_id = meta.get("script_id")
    if script_id:
        try:
            from ..mcp.tools.scripts import script_run

            with acting_as(f"script:{script_id}"):
                return await script_run(script_id=script_id, args=meta.get("args"))
        except Exception as exc:
            return {"success": False, "message": f"Script failed: {exc}"}

    # LLM route and dispatch
    route_json = ""
    try:
        from ..llm_client import chat_completion
        from ..mcp.tools.fleet_bridge import fleet_call_tool

        route_json = await chat_completion(
            [
                {
                    "role": "system",
                    "content": (
                        "You are a task router for an MCP agent fleet. "
                        "Given a task description, respond with EXACTLY this JSON "
                        "(no markdown, no extra text):\n"
                        '{"server":"<mcp-server-name>","tool":"<tool-name>","args":{...}}\n\n'
                        "Available servers and their tools:\n"
                        "- fleet-agent (this server): coworker_execute, pulse_list, "
                        "script_run, memory_note, workflow_start\n"
                        "- arxiv: search_papers, get_paper_details, fetch_full_text\n"
                        "- email-mcp: list_emails, search_emails, send_email\n"
                        "- speech: speech_say\n"
                        "- yahboom: yahboom_patrol\n"
                        "- browser: browser_open\n\n"
                        "If you cannot map the task, respond with: "
                        '{"server":"fleet-agent","tool":"memory_note","args":'
                        '{"title":"Unroutable task","content":"<task>"}}'
                    ),
                },
                {"role": "user", "content": task["task"]},
            ]
        )

        route = json.loads(route_json.strip().removeprefix("```json").removesuffix("```").strip())
        server = route.get("server", "")
        tool = route.get("tool", "")
        args = route.get("args", {})

        result = await fleet_call_tool(server=server, tool=tool, arguments=args)
        if result.get("status") in _HELD_STATUSES:
            return {
                "success": False,
                "handler": "router",
                "status": result["status"],
                "approval_id": result.get("approval_id"),
                "message": f"Held {server}/{tool} for approval {result.get('approval_id')}",
            }
        return {
            "success": result.get("success", False),
            "handler": "router",
            "message": f"Dispatched {server}/{tool}",
        }

    except json.JSONDecodeError:
        return {"success": False, "message": f"LLM returned invalid JSON: {route_json[:200]}"}
    except Exception as exc:
        logger.exception("Task routing failed: %s", task.get("task", "")[:80])
        return {"success": False, "message": str(exc)}


async def _handle_workflow_tick() -> None:
    """Check for active workflow and advance it with LLM evaluation on gate nodes."""
    from ..engine.sqlite_store import get_store
    from ..log_store import get_log_store
    from ..mcp.tools.flowforge import workflow_next, workflow_status

    logs = get_log_store()
    get_store()

    status = await workflow_status()
    if not status.get("active"):
        return

    node_type = status.get("node_type", "build")
    current_node = status.get("current_node", "?")
    workflow_name = status.get("workflow", "?")

    logs.add("info", f"Workflow tick: {workflow_name} -> {current_node} ({node_type})", "agentic")

    if node_type in ("review", "gate"):
        try:
            from ..llm_client import chat_completion

            task_desc = status.get("task", "")
            criteria = status.get("branches_map", {})
            branches_str = ", ".join(criteria.keys()) if criteria else "PASS, FAIL, ITERATE"
            eval_prompt = (
                f"Review work in workflow '{workflow_name}' at node '{current_node}'.\n"
                f"Task: {task_desc}\n"
                f"Verdicts: {branches_str}\n"
                f"Reply one word."
            )
            verdict = await chat_completion(
                [
                    {
                        "role": "system",
                        "content": "Reviewer. Reply one word: PASS, FAIL, ITERATE, or BLOCKED.",
                    },
                    {"role": "user", "content": eval_prompt},
                ]
            )
            verdict = verdict.strip().upper()
            if verdict not in ("PASS", "FAIL", "ITERATE", "BLOCKED"):
                logger.warning(
                    "Gate '%s': LLM returned invalid verdict '%s' - defaulting to PASS",
                    current_node,
                    verdict,
                )
                verdict = "PASS"
        except Exception as exc:
            logger.error("Gate '%s': LLM call failed - defaulting to PASS: %s", current_node, exc)
            verdict = "PASS"

        logs.add("info", f"Gate '{current_node}': verdict={verdict}", "agentic")
        result = await workflow_next(verdict=verdict)
        if result.get("completed"):
            logs.add("info", f"Workflow '{workflow_name}' completed", "agentic")
            from ..session_log import log_workflow_completed

            await asyncio.to_thread(log_workflow_completed, workflow_name, current_node)
    elif node_type == "agent":
        # SFB reasoning step: cline-mcp real session API (start/status/stop),
        # not a one-shot blocking call - see agent_step.py's module docstring
        # and docs/AGENT_ARCHITECTURE_AND_SAFETY.md for why. One tick either
        # starts a session or polls an existing one; completion or failure
        # both stop at exactly one workflow_next() call, same as before.
        from ..engine.state_machine import get_state_machine
        from .agent_step import tick_agent_step

        sm = get_state_machine()
        task_desc = status.get("task", "") or current_node
        prior = sm.get_node_outputs()
        try:
            result = await tick_agent_step(
                workflow_name=workflow_name,
                node_name=current_node,
                task=task_desc,
                prior_outputs=prior,
            )
        except Exception as exc:
            logger.exception("Agent step '%s' raised", current_node)
            result = {"phase": "failed", "session_id": None, "error": str(exc)}

        sm.record_node_output(current_node, result)
        phase = result.get("phase")

        if phase == "started":
            logs.add(
                "info",
                f"Agent step '{current_node}': session {result['session_id']} started",
                "agentic",
            )
            return  # next tick polls it - do not advance the workflow yet

        if phase == "running":
            logs.add(
                "info",
                f"Agent step '{current_node}': session {result['session_id']} still running "
                f"({result.get('age_seconds', 0):.0f}s)",
                "agentic",
            )
            return  # still waiting - check again next tick

        if phase == "completed":
            logs.add(
                "info",
                f"Agent step '{current_node}' OK - "
                f"{result.get('input_tokens', '?')} in / "
                f"{result.get('output_tokens', '?')} out tokens, "
                f"cost ${result.get('total_cost', 0) or 0:.4f}",
                "agentic",
            )
            result2 = await workflow_next()
            if result2.get("completed"):
                logs.add("info", f"Workflow '{workflow_name}' completed", "agentic")
                from ..session_log import log_workflow_completed

                await asyncio.to_thread(log_workflow_completed, workflow_name, current_node)
            return

        # phase in ("failed", "timeout"): real failure, not a silent advance -
        # reuses the existing anti-spin guard so repeated agent-step failures
        # visibly block the instance (workflow_health_watch surfaces this)
        # instead of degrading silently forever.
        logs.add(
            "warning",
            f"Agent step '{current_node}' {phase}: {result.get('error', 'unknown')}",
            "agentic",
        )
        sm.failure_record(reason=f"agent step '{current_node}' {phase}: {result.get('error', '')}")
    elif node_type in ("build", "execute", "discussion"):
        result = await workflow_next()
        if result.get("completed"):
            logs.add("info", f"Workflow '{workflow_name}' completed", "agentic")
            from ..session_log import log_workflow_completed

            await asyncio.to_thread(log_workflow_completed, workflow_name, current_node)
        else:
            logs.add("info", f"Exec node '{current_node}' advanced", "agentic")


async def _handle_task_tick() -> None:
    """Find and execute ALL pending non-recurring tasks."""
    from ..engine.sqlite_store import get_store
    from ..log_store import get_log_store

    store = get_store()
    logs = get_log_store()

    tasks = store.todo_list(status="pending")
    priority_order = {"high": 0, "medium": 1, "low": 2}
    tasks.sort(
        key=lambda t: (
            priority_order.get(t.get("priority", "medium"), 1),
            t.get("created_at", ""),
        )
    )

    executed = 0
    for task in tasks:
        if task.get("recurrence"):
            continue
        executed += 1

        meta = task.get("metadata") or {}
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except json.JSONDecodeError:
                meta = {}
        attempt = meta.get("attempt", 0) + 1

        logs.add(
            "info",
            f"Executing task: {task['task'][:100]} (id={task['id']}, attempt={attempt})",
            "agentic",
        )
        with start_run("router", task["id"]) as run:
            result = await _execute_nonrecurring_task(task)
        held_id = run.held_approval_id or (
            result.get("approval_id") if result.get("status") in _HELD_STATUSES else None
        )
        if held_id or result.get("status") in _HELD_STATUSES:
            meta["approval_id"] = held_id
            store.todo_upsert(
                {
                    **task,
                    "status": "awaiting_approval",
                    "updated_at": datetime.now(UTC).isoformat(),
                    "metadata": meta,
                }
            )
            logs.add(
                "info",
                f"Task awaiting approval {held_id}: {task['task'][:100]} (id={task['id']})",
                "agentic",
            )
            continue
        if result.get("success"):
            store.todo_upsert(
                {
                    **task,
                    "status": "done",
                    "completed_at": datetime.now(UTC).isoformat(),
                    "updated_at": datetime.now(UTC).isoformat(),
                }
            )
            logs.add("info", f"Task done: {task['task'][:100]}", "agentic")
        else:
            meta["attempt"] = attempt
            if attempt >= 3:
                store.todo_upsert(
                    {
                        **task,
                        "status": "failed",
                        "updated_at": datetime.now(UTC).isoformat(),
                        "metadata": meta,
                    }
                )
                logs.add(
                    "warning",
                    f"Task failed after {attempt} attempts: {task['task'][:100]} "
                    f"- {result.get('message', '')[:120]}",
                    "agentic",
                )
                try:
                    from ..memory.evolution import get_evolution_log

                    get_evolution_log().record(
                        correction=(f"Task gave up after 3 failed attempts: {task['task'][:150]}"),
                        lesson=(
                            f"{result.get('message', 'unknown error')[:200]} - "
                            "investigate the dispatch/routing path for this task type"
                        ),
                        context="agentic_loop._handle_task_tick, 3-attempt exhaustion",
                    )
                except Exception:
                    logger.exception("Failed to record evolution entry for exhausted task")
            else:
                store.todo_upsert(
                    {
                        **task,
                        "updated_at": datetime.now(UTC).isoformat(),
                        "metadata": meta,
                    }
                )
                logs.add(
                    "warning",
                    f"Task failed (attempt {attempt}/3): {task['task'][:100]} "
                    f"- {result.get('message', '')[:120]}",
                    "agentic",
                )

    if executed:
        logs.add("info", f"Executed {executed} task(s) this tick", "agentic")


async def _maintenance_tick() -> None:
    """Periodic maintenance tasks."""
    from ..engine.sqlite_store import get_store
    from ..log_store import get_log_store

    store = get_store()
    logs = get_log_store()

    tasks = store.todo_list(status="pending")
    stale = store.todo_stale(days=3)
    if stale:
        for t in stale[:3]:
            logs.add(
                "warning",
                f"Stale task: {t['task'][:80]} (updated {t.get('updated_at', '?')})",
                "agentic",
            )

    pending_count = sum(1 for t in tasks if t.get("status") == "pending")
    logs.add("info", f"Maintenance: {pending_count} pending, {len(stale)} stale", "agentic")


async def _approval_poll_loop() -> None:
    """Apply approval replies every minute, independent of the agentic loop interval."""
    from ..ceiling import approvals
    from ..config import settings
    from ..log_store import get_log_store

    logs = get_log_store()
    while True:
        if settings.approval_poll_enabled:
            try:
                res = await approvals.poll_approvals()
                if res.get("decided") or res.get("expired"):
                    decided, expired = res.get("decided", 0), res.get("expired", 0)
                    logs.add("info", f"Approvals: {decided} decided, {expired} expired", "agentic")
            except Exception:
                logger.exception("Approval poll failed")
                logs.add("error", "Approval poll failed", "agentic")
        await asyncio.sleep(_APPROVAL_POLL_SECONDS)


async def _agentic_loop() -> None:
    """Main autonomous agent loop."""
    from ..log_store import get_log_store

    logs = get_log_store()
    logs.add("info", "Agentic loop started", "agentic")

    tick = 0
    while True:
        try:
            tick += 1

            from ..engine.state_machine import get_state_machine

            sm = get_state_machine()
            instance = sm.status()

            if instance is not None and await _reap_if_stalled(instance):
                instance = None  # fall through to task_tick this same iteration

            if instance is not None:
                logs.add(
                    "info",
                    f"Workflow active: {instance.workflow_name} @ {instance.current_node}",
                    "agentic",
                )
                with start_run(f"workflow:{instance.workflow_name}"):
                    await _handle_workflow_tick()
            else:
                await _handle_task_tick()

            if tick % 20 == 0:
                await _maintenance_tick()

        except asyncio.CancelledError:
            logs.add("info", "Agentic loop cancelled", "agentic")
            raise
        except Exception:
            logger.exception("Agentic loop tick error")
            logs.add("error", f"Agentic loop tick {tick} failed", "agentic")

        await asyncio.sleep(_get_interval())


def start_agentic_loop() -> None:
    """Start the autonomous agent loop and the approval poll as background tasks."""
    global _AGENTIC_TASK, _APPROVAL_TASK
    if _APPROVAL_TASK is None or _APPROVAL_TASK.done():
        _APPROVAL_TASK = asyncio.create_task(_approval_poll_loop())
    if _AGENTIC_TASK is not None and not _AGENTIC_TASK.done():
        return
    _AGENTIC_TASK = asyncio.create_task(_agentic_loop())


def stop_agentic_loop() -> None:
    """Cancel the agentic loop and the approval poll."""
    global _AGENTIC_TASK, _APPROVAL_TASK
    if _APPROVAL_TASK is not None:
        _APPROVAL_TASK.cancel()
        _APPROVAL_TASK = None
    if _AGENTIC_TASK is not None and not _AGENTIC_TASK.done():
        _AGENTIC_TASK.cancel()
        _AGENTIC_TASK = None
