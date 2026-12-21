"""Tests that every dispatch path sets the right caller actor (Task 7)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fleet_agent.ceiling.context import acting_as, current_actor, run_state
from fleet_agent.coworker import tasks as cw_tasks
from fleet_agent.engine.sqlite_store import get_store
from fleet_agent.mcp.tools import fleet_bridge

from .test_voice_router import REGISTRY


def _asking_guard(approval_id: str = "A1"):
    """A check_call replacement that always asks and parks the run."""

    async def fake(server, tool, args, **kw):
        state = run_state.get()
        if state is not None:
            state.held_approval_id = approval_id
        return {
            "success": False,
            "status": "awaiting_approval",
            "approval_id": approval_id,
            "message": "asked",
            "data": {},
        }

    return fake


async def test_flow_run_sets_flow_actor(monkeypatch):
    seen: list[str] = []

    async def runner(deliver=True):
        seen.append(current_actor())
        return {"success": True, "message": "ok"}

    monkeypatch.setitem(cw_tasks._COWORKER_RUNNERS, "fake", runner)
    out = await cw_tasks.execute_recurring_task(
        {"id": "t1", "task": "x", "metadata": {"coworker": "fake"}}
    )
    assert seen == ["flow:fake"]
    assert out["success"] is True
    assert current_actor() == "unknown"


async def test_flow_held_returns_held_status(monkeypatch):
    monkeypatch.setattr(fleet_bridge, "check_call", _asking_guard("A1"))

    async def runner(deliver=True):
        await fleet_bridge.fleet_call_tool(server="arxiv", tool="x", arguments={})
        return {"success": True, "message": "ok"}

    monkeypatch.setitem(cw_tasks._COWORKER_RUNNERS, "fake", runner)
    out = await cw_tasks.execute_recurring_task(
        {"id": "t1", "task": "x", "metadata": {"coworker": "fake"}}
    )
    assert out["status"] == "held"
    assert out["approval_id"] == "A1"
    assert out["success"] is False
    assert out["handler"] == "fake"
    assert "A1" in out["message"]


async def test_task_tick_marks_awaiting_approval_without_attempt(monkeypatch):
    from fleet_agent.engine.agentic_loop import _handle_task_tick

    monkeypatch.setattr(fleet_bridge, "check_call", _asking_guard("A1"))
    route = json.dumps({"server": "arxiv", "tool": "search_papers", "args": {"query": "q"}})
    chat = AsyncMock(return_value=route)
    monkeypatch.setattr("fleet_agent.llm_client.chat_completion", chat)

    store = get_store()
    item = store.todo_add("do something unusual")
    await _handle_task_tick()

    row = store.todo_get(item["id"])
    assert row["status"] == "awaiting_approval"
    assert row["metadata"]["approval_id"] == "A1"
    assert "attempt" not in row["metadata"]

    await _handle_task_tick()
    assert chat.await_count == 1


async def test_script_run_actor_is_script_unless_webapp(monkeypatch):
    from fleet_agent.mcp.tools.scripts import script_run

    seen: list[str] = []

    async def fake_call(server, tool, arguments=None):
        seen.append(current_actor())
        return {"success": True, "data": {}}

    monkeypatch.setattr(fleet_bridge, "fleet_call_tool", fake_call)
    script = get_store().script_create(
        "s", json.dumps({"server": "arxiv", "tool": "x", "params": {}}), "mcp_call"
    )
    sid = script["id"] if isinstance(script, dict) else script
    await script_run(script_id=sid)
    with acting_as("webapp"):
        await script_run(script_id=sid)
    with acting_as("mcp-client:x"):
        await script_run(script_id=sid)
    assert seen == [f"script:{sid}", "webapp", "mcp-client:x"]


def _mcp_call_script() -> str:
    script = get_store().script_create(
        "s", json.dumps({"server": "arxiv", "tool": "x", "params": {}}), "mcp_call"
    )
    return script["id"]


async def test_tick_script_branch_actor_is_script(monkeypatch):
    from fleet_agent.engine.agentic_loop import _handle_task_tick

    seen: list[str] = []

    async def fake_call(server, tool, arguments=None):
        seen.append(current_actor())
        return {"success": True, "data": {}}

    monkeypatch.setattr(fleet_bridge, "fleet_call_tool", fake_call)
    sid = _mcp_call_script()
    store = get_store()
    item = store.todo_add("run my script")
    item["metadata"] = {"script_id": sid}
    store.todo_upsert(item)
    await _handle_task_tick()
    assert seen == [f"script:{sid}"]
    assert store.todo_get(item["id"])["status"] == "done"


async def test_tick_script_branch_hold_parks_task(monkeypatch):
    from fleet_agent.engine.agentic_loop import _handle_task_tick

    monkeypatch.setattr(fleet_bridge, "check_call", _asking_guard("A3"))
    sid = _mcp_call_script()
    store = get_store()
    item = store.todo_add("run my script")
    item["metadata"] = {"script_id": sid}
    store.todo_upsert(item)
    await _handle_task_tick()
    row = store.todo_get(item["id"])
    assert row["status"] == "awaiting_approval"
    assert row["metadata"]["approval_id"] == "A3"
    assert "attempt" not in row["metadata"]


async def test_non_held_failure_increments_attempt_and_fails_at_three(monkeypatch):
    from fleet_agent.engine.agentic_loop import _handle_task_tick

    monkeypatch.setattr(
        "fleet_agent.llm_client.chat_completion", AsyncMock(return_value="not json")
    )
    store = get_store()
    item = store.todo_add("unroutable thing")
    await _handle_task_tick()
    row = store.todo_get(item["id"])
    assert row["status"] == "pending"
    assert row["metadata"]["attempt"] == 1
    await _handle_task_tick()
    await _handle_task_tick()
    row = store.todo_get(item["id"])
    assert row["status"] == "failed"
    assert row["metadata"]["attempt"] == 3


async def test_keyword_dispatch_calls_in_process(monkeypatch):
    seen: list[tuple] = []

    async def fake_call(server, tool, arguments=None):
        seen.append((server, tool, current_actor()))
        return {"success": True, "data": {}}

    monkeypatch.setattr(fleet_bridge, "fleet_call_tool", fake_call)
    monkeypatch.setattr("fleet_agent.llm_client.chat_completion", AsyncMock(return_value="qubits"))
    with patch("httpx.post") as post:
        out = await cw_tasks.execute_recurring_task({"id": "t2", "task": "find arxiv papers"})
    post.assert_not_called()
    assert seen == [("arxiv", "search_papers", "router")]
    assert out["handler"] == "arxiv"


async def test_keyword_dispatch_held_returns_held(monkeypatch):
    monkeypatch.setattr(fleet_bridge, "check_call", _asking_guard("A7"))
    monkeypatch.setattr("fleet_agent.llm_client.chat_completion", AsyncMock(return_value="q"))
    out = await cw_tasks.execute_recurring_task({"id": "t2", "task": "find arxiv papers"})
    assert out["status"] == "held"
    assert out["approval_id"] == "A7"
    assert out["handler"] == "router"


async def test_voice_route_sets_voice_actor_when_unset(monkeypatch):
    from fleet_agent.voice_router import route_voice_intent

    seen: list[str] = []

    async def fake_call(server, tool, arguments=None):
        seen.append(current_actor())
        return {"success": True, "message": "ok", "data": {}}

    monkeypatch.setattr(fleet_bridge, "fleet_call_tool", fake_call)
    with patch("fleet_agent.voice_router.load_registry", return_value=REGISTRY):
        await route_voice_intent(wake="w", transcript="boomy go on patrol and report")
    assert seen == ["voice"]


async def test_voice_route_keeps_external_actor(monkeypatch):
    from fleet_agent.voice_router import route_voice_intent

    seen: list[str] = []

    async def fake_call(server, tool, arguments=None):
        seen.append(current_actor())
        return {"success": True, "message": "ok", "data": {}}

    monkeypatch.setattr(fleet_bridge, "fleet_call_tool", fake_call)
    with patch("fleet_agent.voice_router.load_registry", return_value=REGISTRY):
        with acting_as("mcp-client:x"):
            await route_voice_intent(wake="w", transcript="boomy go on patrol and report")
    assert seen == ["mcp-client:x"]


async def test_voice_fleet_agent_goes_through_bridge_with_summary(monkeypatch):
    from fleet_agent.voice_router import route_voice_intent

    seen: list[tuple] = []

    async def fake_call(server, tool, arguments=None):
        seen.append((server, current_actor()))
        return {
            "success": True,
            "message": "Called dev_ops on fleet-agent (in-process)",
            "data": {"success": True, "message": "RTX 4090: 12% load"},
        }

    monkeypatch.setattr(fleet_bridge, "fleet_call_tool", fake_call)
    with patch("fleet_agent.voice_router.load_registry", return_value=REGISTRY):
        out = await route_voice_intent(wake="w", transcript="fritz gpu status")
    assert seen == [("fleet-agent", "voice")]
    assert out["success"] is True
    assert out["message"] == "RTX 4090: 12% load"
    assert out["server"] == "fleet-agent"


async def test_server_call_tool_sets_webapp_unless_actor_set(monkeypatch):
    from fleet_agent import server

    seen: list[str] = []

    async def fake_call_tool(tool, args):
        seen.append(current_actor())
        return SimpleNamespace(content=[SimpleNamespace(text='{"success": true}')])

    monkeypatch.setattr("fleet_agent.mcp.registry.mcp.call_tool", fake_call_tool)
    await server._call_tool("pulse_list", {})
    with acting_as("mcp-client:y"):
        await server._call_tool("pulse_list", {})
    assert seen == ["webapp", "mcp-client:y"]
