"""Tests for the YAML ceiling policy."""

import os
from pathlib import Path

import pytest
import yaml

from fleet_agent.ceiling import policy as policy_mod
from fleet_agent.ceiling.ledger import get_ledger
from fleet_agent.ceiling.policy import CeilingPolicy, get_policy, match_pattern
from fleet_agent.config import settings

YAML_TEXT = """
version: 1
defaults:
  approval_ttl_hours: 12
actors:
  "flow:morning_brief":
    allow: ["memops.*", "email.list_emails"]
    allow_world_effect: ["email.send_email"]
  "flow:*":
    allow: ["arxiv.*"]
    allow_world_effect: []
overrides:
  readonly: ["arxiv.search_papers", "discord.discord_tool[operation=list_*]"]
  world_effect: ["arxiv.search_papers", "email.send_email"]
"""


@pytest.fixture(autouse=True)
def _reset_policy_cache():
    policy_mod.reset_policy_cache()
    yield
    policy_mod.reset_policy_cache()


@pytest.fixture
def pol(tmp_path: Path) -> CeilingPolicy:
    path = tmp_path / "ceilings.yaml"
    path.write_text(YAML_TEXT, encoding="utf-8")
    return CeilingPolicy.load(path)


def ev(pol, actor, server, tool, **kw):
    kw.setdefault("world_effect", False)
    kw.setdefault("known_server", True)
    kw.setdefault("raw_url", False)
    return pol.evaluate(actor, server, tool, {}, **kw)


def test_loads_valid(pol):
    assert pol.valid and pol.error is None and pol.ttl_hours == 12


def test_unknown_server_refused(pol):
    v = ev(pol, "flow:morning_brief", "nope", "x", known_server=False)
    assert (v.action, v.reason) == ("refuse", "unknown_server")


def test_raw_url_refused(pol):
    v = ev(pol, "flow:morning_brief", "http://x", "t", raw_url=True)
    assert (v.action, v.reason) == ("refuse", "raw_url")


def test_not_in_allow_asks(pol):
    v = ev(pol, "flow:morning_brief", "other", "tool")
    assert (v.action, v.reason) == ("ask", "not_in_allow")


def test_world_effect_not_allowed_asks(pol):
    v = ev(pol, "flow:morning_brief", "memops", "adn_notes", world_effect=True)
    assert (v.action, v.reason) == ("ask", "world_effect")


def test_world_effect_allowed_admits(pol):
    v = ev(pol, "flow:morning_brief", "email", "send_email", world_effect=True)
    assert (v.action, v.reason) == ("admit", "in_ceiling")


def test_readonly_tool_in_allow_admits(pol):
    v = ev(pol, "flow:morning_brief", "memops", "adn_search")
    assert (v.action, v.reason) == ("admit", "in_ceiling")


def test_flow_fallback_entry_used(pol):
    assert ev(pol, "flow:new_flow", "arxiv", "search").action == "admit"
    assert ev(pol, "flow:new_flow", "memops", "x").reason == "not_in_allow"


def test_unlisted_non_flow_actor_asks(pol):
    v = ev(pol, "mcp-client:x", "arxiv", "search")
    assert (v.action, v.reason) == ("ask", "not_in_allow")


def test_operation_suffix_matches_only_that_operation():
    p = "discord.discord_tool[operation=list_*]"
    assert match_pattern(p, "discord", "discord_tool", {"operation": "list_guilds"})
    assert not match_pattern(p, "discord", "discord_tool", {"operation": "send_message"})
    assert not match_pattern(p, "discord", "discord_tool", {})
    plain = "discord.discord_tool"
    assert match_pattern(plain, "discord", "discord_tool", {"operation": "list_guilds"})
    assert match_pattern(plain, "discord", "discord_tool", {"operation": "send_message"})


def test_override_world_effect_beats_readonly(pol):
    assert pol.override("arxiv", "search_papers", {}) == "world_effect"
    assert pol.override("discord", "discord_tool", {"operation": "list_guilds"}) == "readonly"
    assert pol.override("discord", "discord_tool", {"operation": "send_message"}) is None


def test_missing_file_asks_everything(tmp_path):
    p = CeilingPolicy.load(tmp_path / "absent.yaml")
    assert p.valid is False
    v = ev(p, "flow:x", "arxiv", "search")
    assert (v.action, v.reason) == ("ask", "ceiling_invalid")


def test_invalid_yaml_asks_everything(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("actors: [unclosed", encoding="utf-8")
    p = CeilingPolicy.load(path)
    assert p.valid is False and p.error
    v = ev(p, "flow:x", "arxiv", "search")
    assert (v.action, v.reason) == ("ask", "ceiling_invalid")


def test_reload_on_mtime_change_logs_one_ceiling_error(tmp_path, monkeypatch):
    path = tmp_path / "ceilings.yaml"
    path.write_text(YAML_TEXT, encoding="utf-8")
    monkeypatch.setattr(settings, "ceilings_path", path)
    assert get_policy().valid
    path.write_text("actors: [unclosed", encoding="utf-8")
    st = path.stat()
    os.utime(path, (st.st_atime + 10, st.st_mtime + 10))
    for _ in range(3):
        assert get_policy().valid is False
    entries, _ = get_ledger().read_since(0)
    errors = [e for e in entries if e["kind"] == "ceiling_error"]
    assert len(errors) == 1
    assert errors[0]["reason"] == "ceiling_invalid"


def test_missing_file_logs_once(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ceilings_path", tmp_path / "absent.yaml")
    for _ in range(3):
        assert get_policy().valid is False
    entries, _ = get_ledger().read_since(0)
    assert len([e for e in entries if e["kind"] == "ceiling_error"]) == 1


def test_extend_appends_pattern_and_reloads(tmp_path):
    path = tmp_path / "ceilings.yaml"
    path.write_text(YAML_TEXT, encoding="utf-8")
    p = CeilingPolicy.load(path)
    p.extend(path, "flow:x", "email.send_email", world_effect=True)
    p.extend(path, "flow:morning_brief", "arxiv.*", world_effect=False)
    reloaded = CeilingPolicy.load(path)
    assert reloaded.valid
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert "email.send_email" in data["actors"]["flow:x"]["allow_world_effect"]
    assert "memops.*" in data["actors"]["flow:morning_brief"]["allow"]
    assert "arxiv.*" in data["actors"]["flow:morning_brief"]["allow"]
    assert "flow:*" in data["actors"]
    assert path.read_text(encoding="utf-8").startswith("# Tool ceilings for Fritz.")
    v = ev(reloaded, "flow:x", "email", "send_email", world_effect=True)
    assert v.action == "admit"


def test_extend_from_missing_file(tmp_path):
    path = tmp_path / "sub" / "ceilings.yaml"
    p = CeilingPolicy.load(path)
    p.extend(path, "flow:x", "arxiv.*", world_effect=False)
    r = CeilingPolicy.load(path)
    assert r.valid and r.ttl_hours == 12


def test_extend_new_flow_entry_seeded_from_flow_wildcard(tmp_path):
    path = tmp_path / "ceilings.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "actors": {
                    "flow:*": {
                        "allow": ["arxiv.*", "memops.*"],
                        "allow_world_effect": ["email.send_email"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    p = CeilingPolicy.load(path)
    p.extend(path, "flow:x", "discord.discord_tool", world_effect=True)
    p.extend(path, "flow:x", "arxiv.*", world_effect=False)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["actors"]["flow:x"]["allow"] == ["arxiv.*", "memops.*"]
    assert data["actors"]["flow:x"]["allow_world_effect"] == [
        "email.send_email",
        "discord.discord_tool",
    ]
    assert data["actors"]["flow:*"] == {
        "allow": ["arxiv.*", "memops.*"],
        "allow_world_effect": ["email.send_email"],
    }
    r = CeilingPolicy.load(path)
    assert ev(r, "flow:x", "arxiv", "search", world_effect=False).action == "admit"
    assert ev(r, "flow:x", "email", "send_email", world_effect=True).action == "admit"
    assert ev(r, "flow:x", "discord", "discord_tool", world_effect=True).action == "admit"
    assert ev(r, "flow:y", "discord", "discord_tool", world_effect=True).action == "ask"


def test_extend_non_flow_actor_not_seeded(tmp_path):
    path = tmp_path / "ceilings.yaml"
    path.write_text(YAML_TEXT, encoding="utf-8")
    CeilingPolicy.load(path).extend(path, "router", "email.send_email", world_effect=True)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["actors"]["router"] == {"allow": [], "allow_world_effect": ["email.send_email"]}


def test_extend_reads_file_fresh_and_leaves_cached_policy_untouched(tmp_path):
    path = tmp_path / "ceilings.yaml"
    path.write_text(YAML_TEXT, encoding="utf-8")
    p = CeilingPolicy.load(path)
    path.write_text(
        YAML_TEXT.replace('allow: ["arxiv.*"]', 'allow: ["arxiv.*", "hand.edited"]'),
        encoding="utf-8",
    )
    p.extend(path, "flow:morning_brief", "x.y", world_effect=False)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["actors"]["flow:*"]["allow"] == ["arxiv.*", "hand.edited"]
    assert "x.y" in data["actors"]["flow:morning_brief"]["allow"]
    assert ev(p, "flow:morning_brief", "x", "y", world_effect=False).action == "ask"
    assert "x.y" not in p._data["actors"]["flow:morning_brief"]["allow"]


def test_extend_refuses_to_overwrite_invalid_file(tmp_path):
    path = tmp_path / "ceilings.yaml"
    path.write_text("actors: [broken", encoding="utf-8")
    with pytest.raises(ValueError):
        CeilingPolicy.load(path).extend(path, "flow:x", "a.b", world_effect=False)
    assert path.read_text(encoding="utf-8") == "actors: [broken"
