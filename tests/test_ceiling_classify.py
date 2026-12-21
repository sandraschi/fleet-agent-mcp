"""Tests for world-effect classification."""

from types import SimpleNamespace

import pytest

from fleet_agent.ceiling import classify
from fleet_agent.ceiling.classify import clear_annotation_cache, is_world_effect
from fleet_agent.ceiling.policy import CeilingPolicy


@pytest.fixture(autouse=True)
def _clear_cache():
    clear_annotation_cache()
    yield
    clear_annotation_cache()


def _policy(tmp_path, readonly=(), world_effect=()):
    import yaml

    p = tmp_path / "ceilings.yaml"
    p.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "defaults": {"approval_ttl_hours": 12},
                "actors": {},
                "overrides": {"readonly": list(readonly), "world_effect": list(world_effect)},
            }
        ),
        encoding="utf-8",
    )
    return CeilingPolicy.load(p)


def _patch_annotations(monkeypatch, table):
    async def fake(server):
        return table

    monkeypatch.setattr(classify, "_tool_annotations", fake)


async def test_dispatch_tool_always_world_effect(tmp_path, monkeypatch):
    _patch_annotations(monkeypatch, {"script_run": (True, False)})
    pol = _policy(tmp_path, readonly=["fleet-agent.script_run"])
    for tool in classify.DISPATCH_TOOLS:
        assert await is_world_effect("fleet-agent", tool, {}, pol) is True


async def test_override_readonly_wins_over_missing_annotation(tmp_path, monkeypatch):
    _patch_annotations(monkeypatch, {})
    pol = _policy(tmp_path, readonly=["email.list_emails"])
    assert await is_world_effect("email", "list_emails", {}, pol) is False


async def test_readonly_hint_is_readonly(tmp_path, monkeypatch):
    _patch_annotations(monkeypatch, {"search": (True, False)})
    assert await is_world_effect("arxiv", "search", {}, _policy(tmp_path)) is False


async def test_nonstandard_readonly_annotation_is_readonly(tmp_path, monkeypatch):
    # _tool_annotations folds readOnly into the readonly flag (see its own test)
    _patch_annotations(monkeypatch, {"fleet_discover": (True, False)})
    assert await is_world_effect("fleet-agent", "fleet_discover", {}, _policy(tmp_path)) is False


async def test_portmanteau_never_readonly_by_annotation(tmp_path, monkeypatch):
    _patch_annotations(monkeypatch, {"discord_tool": (True, True)})
    assert await is_world_effect("discord", "discord_tool", {}, _policy(tmp_path)) is True


async def test_unknown_tool_is_world_effect(tmp_path, monkeypatch):
    _patch_annotations(monkeypatch, {"other": (True, False)})
    assert await is_world_effect("arxiv", "nope", {}, _policy(tmp_path)) is True


async def test_fetch_failure_is_world_effect_and_not_cached(tmp_path, monkeypatch):
    import fleet_agent.mcp.tools.fleet_bridge as fb

    calls = {"n": 0}

    class Boom:
        async def __aenter__(self):
            calls["n"] += 1
            raise RuntimeError("down")

        async def __aexit__(self, *a):
            return False

    async def fake_get_client(url):
        return Boom()

    monkeypatch.setattr(fb, "_all_servers", lambda: {"arxiv": {"url": "http://x/mcp"}})
    monkeypatch.setattr(fb, "_get_client", fake_get_client)
    pol = _policy(tmp_path)
    assert await is_world_effect("arxiv", "search", {}, pol) is True
    assert await is_world_effect("arxiv", "search", {}, pol) is True
    assert calls["n"] == 2


async def test_unknown_server_url_is_world_effect(tmp_path, monkeypatch):
    import fleet_agent.mcp.tools.fleet_bridge as fb

    monkeypatch.setattr(fb, "_all_servers", lambda: {})
    assert await is_world_effect("ghost", "x", {}, _policy(tmp_path)) is True


async def test_tool_annotations_parsing_and_cache(monkeypatch):
    import fleet_agent.mcp.tools.fleet_bridge as fb

    def tool(name, ann, props):
        return SimpleNamespace(
            name=name, annotations=ann, inputSchema={"type": "object", "properties": props}
        )

    tools = [
        tool("hinted", SimpleNamespace(readOnlyHint=True, model_extra={}), {}),
        tool("extra", SimpleNamespace(readOnlyHint=None, model_extra={"readOnly": True}), {}),
        tool("dictann", {"readOnly": True}, {}),
        tool("portmanteau", SimpleNamespace(readOnlyHint=True, model_extra={}), {"operation": {}}),
        tool("plain", None, {}),
    ]
    fetches = {"n": 0}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def list_tools(self):
            fetches["n"] += 1
            return tools

    async def fake_get_client(url):
        return FakeClient()

    monkeypatch.setattr(fb, "_all_servers", lambda: {"srv": {"url": "http://x/mcp"}})
    monkeypatch.setattr(fb, "_get_client", fake_get_client)
    table = await classify._tool_annotations("srv")
    assert table == {
        "hinted": (True, False),
        "extra": (True, False),
        "dictann": (True, False),
        "portmanteau": (True, True),
        "plain": (False, False),
    }
    await classify._tool_annotations("srv")
    assert fetches["n"] == 1
    clear_annotation_cache()
    await classify._tool_annotations("srv")
    assert fetches["n"] == 2


async def test_fleet_agent_in_process_annotations():
    table = await classify._tool_annotations("fleet-agent")
    assert table.get("fleet_discover") == (True, False)


async def test_list_tools_timeout_is_world_effect(monkeypatch, tmp_path):
    import asyncio

    from fleet_agent.mcp.tools import fleet_bridge

    class _Hang:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def list_tools(self):
            await asyncio.sleep(30)

    async def fake_client(url):
        return _Hang()

    monkeypatch.setattr(classify, "_LIST_TOOLS_TIMEOUT", 0.05)
    monkeypatch.setattr(fleet_bridge, "_all_servers", lambda: {"slow": {"url": "http://x"}})
    monkeypatch.setattr(fleet_bridge, "_get_client", fake_client)
    assert await is_world_effect("slow", "anything", {}, _policy(tmp_path)) is True
    assert "slow" not in classify._CACHE
