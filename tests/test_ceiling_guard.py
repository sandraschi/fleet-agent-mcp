"""Tests for the ceiling guard inside fleet_call_tool."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from fleet_agent import config as config_mod
from fleet_agent.ceiling import approvals, classify
from fleet_agent.ceiling.context import (
    ApprovalToken,
    acting_as,
    approval_token,
    start_run,
)
from fleet_agent.ceiling.ledger import args_sha256, get_ledger
from fleet_agent.ceiling.policy import reset_policy_cache
from fleet_agent.mcp.tools import fleet_bridge


class _FakeClient:
    def __init__(self, calls: list):
        self._calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def call_tool(self, tool, args):
        self._calls.append((tool, dict(args)))
        return SimpleNamespace(content=[SimpleNamespace(text='{"ok": 1}')], is_error=False)


@pytest.fixture
def client_calls(monkeypatch):
    calls: list = []
    opened: list = []

    async def fake_get_client(url):
        opened.append(url)
        return _FakeClient(calls)

    monkeypatch.setattr(fleet_bridge, "_get_client", fake_get_client)
    return SimpleNamespace(calls=calls, opened=opened)


@pytest.fixture
def annotations(monkeypatch):
    table: dict = {}

    async def fake(server):
        return table

    monkeypatch.setattr(classify, "_tool_annotations", fake)
    return table


@pytest.fixture
def approval_mock(monkeypatch):
    mock = AsyncMock(return_value={"approval_id": "A1", "posted": True, "refused": None})
    monkeypatch.setattr(approvals, "request_approval", mock)
    return mock


def _ceilings(actors: dict) -> None:
    path = config_mod.settings.ceilings_path
    path.write_text(yaml.safe_dump({"version": 1, "actors": actors}), encoding="utf-8")
    reset_policy_cache()


def _enforce(monkeypatch) -> None:
    monkeypatch.setattr(config_mod.settings, "ceiling_mode", "enforce")


def _entries() -> list[dict]:
    entries, _ = get_ledger().read_since(None, limit=1000)
    return entries


def _kinds() -> list[str]:
    return [e["kind"] for e in _entries()]


async def test_observe_mode_records_would_ask_and_still_calls(client_calls, annotations):
    with start_run("flow:test", task_id="t1"):
        out = await fleet_bridge.fleet_call_tool(server="email", tool="send_email", arguments={})
    assert out["success"] is True
    assert len(client_calls.calls) == 1
    entries = _entries()
    ask = [e for e in entries if e["kind"] == "would_ask"]
    assert len(ask) == 1
    assert ask[0]["actor"] == "flow:test"
    assert ask[0]["task_id"] == "t1"
    assert ask[0]["server"] == "email"
    assert ask[0]["tool"] == "send_email"
    assert ask[0]["args_sha256"] == args_sha256({})
    result = [e for e in entries if e["kind"] == "call_result"]
    assert len(result) == 1 and result[0]["ok"] is True


async def test_enforce_admit_calls_and_ledgers_admitted_and_result(
    client_calls, annotations, monkeypatch
):
    _enforce(monkeypatch)
    _ceilings({"flow:test": {"allow": ["email.list_emails"], "allow_world_effect": []}})
    annotations["list_emails"] = (True, False)
    with start_run("flow:test"):
        out = await fleet_bridge.fleet_call_tool(server="email", tool="list_emails")
    assert out["success"] is True
    assert len(client_calls.calls) == 1
    assert _kinds() == ["call_admitted", "call_result"]
    assert _entries()[0]["reason"] == "in_ceiling"


async def test_enforce_ask_returns_awaiting_and_does_not_call(
    client_calls, annotations, approval_mock, monkeypatch
):
    _enforce(monkeypatch)
    with start_run("flow:test", task_id="t9"):
        out = await fleet_bridge.fleet_call_tool(
            server="email", tool="send_email", arguments={"to": "a@b.c"}
        )
    assert out["success"] is False
    assert out["status"] == "awaiting_approval"
    assert out["approval_id"] == "A1"
    assert out["data"] == {}
    assert client_calls.opened == []
    kw = approval_mock.await_args.kwargs
    assert kw["actor"] == "flow:test" and kw["task_id"] == "t9"
    assert kw["server"] == "email" and kw["tool"] == "send_email"
    assert kw["args"] == {"to": "a@b.c"}
    assert kw["reason"] == "not_in_allow"
    entries = _entries()
    assert [e["kind"] for e in entries] == ["approval_requested"]
    assert entries[0]["approval_id"] == "A1"


async def test_enforce_ask_refused_by_approval_store(client_calls, annotations, monkeypatch):
    _enforce(monkeypatch)
    monkeypatch.setattr(
        approvals,
        "request_approval",
        AsyncMock(
            return_value={"approval_id": None, "posted": False, "refused": "approval_budget"}
        ),
    )
    with start_run("flow:test"):
        out = await fleet_bridge.fleet_call_tool(server="email", tool="send_email")
    assert out["status"] == "refused"
    assert out["reason"] == "approval_budget"
    assert client_calls.opened == []
    assert _kinds() == ["call_refused"]


async def test_enforce_unknown_server_refused_and_ledgered(client_calls, monkeypatch):
    _enforce(monkeypatch)
    with start_run("flow:test"):
        out = await fleet_bridge.fleet_call_tool(server="nonexistent", tool="x")
    assert out["success"] is False
    assert out["status"] == "refused"
    assert out["reason"] == "unknown_server"
    assert client_calls.opened == []
    entries = _entries()
    assert [e["kind"] for e in entries] == ["call_refused"]
    assert entries[0]["reason"] == "unknown_server"
    assert entries[0]["server"] == "nonexistent"


async def test_enforce_raw_url_refused_for_unattended(client_calls, monkeypatch):
    _enforce(monkeypatch)
    out = await fleet_bridge.fleet_call_tool(server="http://127.0.0.1:1/mcp", tool="x")
    assert out["status"] == "refused"
    assert out["reason"] == "raw_url"
    assert client_calls.opened == []
    entries = _entries()
    assert entries[0]["server"] == "http://127.0.0.1:1/mcp"
    assert entries[0]["actor"] == "unknown"


async def test_interactive_actor_not_gated_but_ledgered(client_calls, annotations, monkeypatch):
    _enforce(monkeypatch)
    with acting_as("voice"):
        out = await fleet_bridge.fleet_call_tool(server="email", tool="send_email")
    assert out["success"] is True
    assert len(client_calls.calls) == 1
    entries = _entries()
    assert [e["kind"] for e in entries] == ["call_admitted", "call_result"]
    assert entries[0]["reason"] == "interactive"
    assert entries[0]["actor"] == "voice"


async def test_held_run_refuses_later_calls(client_calls, annotations, approval_mock, monkeypatch):
    _enforce(monkeypatch)
    with start_run("flow:test") as state:
        first = await fleet_bridge.fleet_call_tool(server="email", tool="send_email")
        assert state.held_approval_id == "A1"
        second = await fleet_bridge.fleet_call_tool(
            server="arxiv", tool="search", arguments={"q": "x"}
        )
    assert first["status"] == "awaiting_approval"
    assert second["success"] is False
    assert second["status"] == "held"
    assert second["approval_id"] == "A1"
    assert approval_mock.await_count == 1
    assert client_calls.opened == []
    entries = _entries()
    assert [e["kind"] for e in entries] == ["approval_requested", "call_refused"]
    assert entries[1]["reason"] == "run_held"
    assert entries[1]["approval_id"] == "A1"


async def test_approval_token_admits_once_matching_hash_only(
    client_calls, annotations, approval_mock, monkeypatch
):
    _enforce(monkeypatch)
    args = {"to": "a@b.c"}
    with start_run("flow:test"):
        tok = approval_token.set(ApprovalToken("A5", args_sha256(args), "email", "send_email"))
        try:
            first = await fleet_bridge.fleet_call_tool(
                server="email", tool="send_email", arguments=args
            )
            second = await fleet_bridge.fleet_call_tool(
                server="email", tool="send_email", arguments=args
            )
        finally:
            approval_token.reset(tok)
    assert first["success"] is True
    assert second["status"] == "awaiting_approval"
    assert len(client_calls.calls) == 1
    admitted = [e for e in _entries() if e["kind"] == "call_admitted"]
    assert len(admitted) == 1 and admitted[0]["approval_id"] == "A5"

    other = approval_token.set(
        ApprovalToken("A6", args_sha256({"to": "other"}), "email", "send_email")
    )
    try:
        with start_run("flow:test"):
            third = await fleet_bridge.fleet_call_tool(
                server="email", tool="send_email", arguments=args
            )
    finally:
        approval_token.reset(other)
    assert third["status"] == "awaiting_approval"
    assert len(client_calls.calls) == 1


async def test_approval_token_does_not_admit_other_tool_or_server_with_same_args(
    client_calls, annotations, approval_mock, monkeypatch
):
    _enforce(monkeypatch)
    args = {"to": "a@b.c"}
    tok = approval_token.set(ApprovalToken("A5", args_sha256(args), "email", "send_email"))
    try:
        with start_run("flow:test"):
            other_tool = await fleet_bridge.fleet_call_tool(
                server="email", tool="delete_email", arguments=args
            )
        with start_run("flow:test"):
            other_server = await fleet_bridge.fleet_call_tool(
                server="arxiv", tool="send_email", arguments=args
            )
        token = approval_token.get()
    finally:
        approval_token.reset(tok)
    assert other_tool["status"] == "awaiting_approval"
    assert other_server["status"] == "awaiting_approval"
    assert token is not None and token.used is False
    assert client_calls.calls == []
    assert not [e for e in _entries() if e.get("approval_id") == "A5"]


async def test_ledger_never_contains_argument_values(
    client_calls, annotations, approval_mock, monkeypatch
):
    args = {"to": "secret@x.y"}
    with start_run("flow:test"):
        await fleet_bridge.fleet_call_tool(server="email", tool="send_email", arguments=args)
    _enforce(monkeypatch)
    with start_run("flow:test"):
        await fleet_bridge.fleet_call_tool(server="email", tool="send_email", arguments=args)
    with acting_as("voice"):
        await fleet_bridge.fleet_call_tool(server="email", tool="send_email", arguments=args)
    text = get_ledger().path.read_text(encoding="utf-8")
    assert len(_entries()) >= 4
    assert "secret@x.y" not in text
    assert "secret" not in text


async def test_loopback_runs_in_process_with_actor(client_calls, annotations, monkeypatch):
    local = AsyncMock(return_value={"success": True, "message": "pulse ok", "items": []})
    monkeypatch.setattr(fleet_bridge, "call_local_tool", local)
    with start_run("flow:loop"):
        out = await fleet_bridge.fleet_call_tool(
            server="fleet-agent", tool="pulse_list", arguments={"limit": 3}
        )
    local.assert_awaited_once_with("pulse_list", {"limit": 3})
    assert client_calls.opened == []
    assert out["success"] is True
    assert out["data"] == {"success": True, "message": "pulse ok", "items": []}
    entries = _entries()
    assert entries
    assert all(e["actor"] == "flow:loop" for e in entries)
    result = [e for e in entries if e["kind"] == "call_result"]
    assert len(result) == 1 and result[0]["ok"] is True and result[0]["server"] == "fleet-agent"


async def test_loopback_failure_recorded_not_ok(client_calls, annotations, monkeypatch):
    local = AsyncMock(return_value={"success": False, "message": "boom"})
    monkeypatch.setattr(fleet_bridge, "call_local_tool", local)
    with acting_as("voice"):
        out = await fleet_bridge.fleet_call_tool(server="fleet-agent", tool="pulse_list")
    assert out["success"] is False
    result = [e for e in _entries() if e["kind"] == "call_result"]
    assert result[0]["ok"] is False


async def test_mcp_client_actor_from_client_info():
    from fastmcp import Client
    from mcp.types import Implementation

    import fleet_agent.mcp.tools  # noqa: F401  (registers tools)
    from fleet_agent.mcp.registry import mcp

    async with Client(mcp, client_info=Implementation(name="opencode", version="1")) as client:
        await client.call_tool("fleet_call_tool", {"server": "nonexistent", "tool": "x"})
    entries = _entries()
    assert entries
    assert entries[0]["kind"] == "would_refuse"
    assert entries[0]["actor"] == "mcp-client:opencode"


async def test_mcp_client_actor_does_not_override_set_actor():
    import fleet_agent.mcp.tools  # noqa: F401  (registers tools)
    from fleet_agent.mcp.registry import mcp

    with start_run("flow:inner"):
        await mcp.call_tool("fleet_call_tool", {"server": "nonexistent", "tool": "x"})
    assert _entries()[0]["actor"] == "flow:inner"


# --- guard containment (final review) -------------------------------------------------


async def test_observe_guard_error_lets_call_proceed(client_calls, annotations, monkeypatch):
    from fleet_agent.ceiling.policy import CeilingPolicy

    def boom(self, *a, **k):
        raise RuntimeError("policy exploded")

    monkeypatch.setattr(CeilingPolicy, "evaluate", boom)
    with start_run("flow:test"):
        out = await fleet_bridge.fleet_call_tool(server="email", tool="send_email", arguments={})
    assert out["success"] is True
    assert len(client_calls.calls) == 1


async def test_enforce_guard_error_refuses_without_dispatch(client_calls, annotations, monkeypatch):
    from fleet_agent.ceiling.policy import CeilingPolicy

    _enforce(monkeypatch)

    def boom(self, *a, **k):
        raise RuntimeError("policy exploded")

    monkeypatch.setattr(CeilingPolicy, "evaluate", boom)
    with start_run("flow:test"):
        out = await fleet_bridge.fleet_call_tool(server="email", tool="send_email", arguments={})
    assert out["success"] is False
    assert out["reason"] == "guard_error"
    assert client_calls.calls == []
    refused = [e for e in _entries() if e["kind"] == "call_refused"]
    assert refused and refused[0]["reason"] == "guard_error"


async def test_enforce_classify_error_refuses(client_calls, annotations, monkeypatch):
    _enforce(monkeypatch)

    async def boom(*a, **k):
        raise RuntimeError("classify exploded")

    monkeypatch.setattr(classify, "is_world_effect", boom)
    with start_run("flow:test"):
        out = await fleet_bridge.fleet_call_tool(server="email", tool="send_email", arguments={})
    assert out["reason"] == "guard_error"
    assert client_calls.calls == []


async def test_non_oserror_ledger_failure_does_not_fail_completed_call(
    client_calls, annotations, monkeypatch
):
    def boom(*a, **k):
        raise ValueError("not an OSError")

    monkeypatch.setattr(get_ledger(), "append", boom)
    with start_run("flow:test"):
        out = await fleet_bridge.fleet_call_tool(server="email", tool="send_email", arguments={})
    assert out["success"] is True
    assert len(client_calls.calls) == 1


async def test_string_arguments_return_failure_dict(client_calls, annotations):
    out = await fleet_bridge.fleet_call_tool(server="email", tool="send_email", arguments="q")
    assert out["success"] is False
    assert "dict" in out["message"]
    assert client_calls.calls == []
    assert _entries() == []
