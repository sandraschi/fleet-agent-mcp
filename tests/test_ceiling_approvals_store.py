"""Approval store and Discord request posting."""

from __future__ import annotations

import json

import httpx
import pytest

from fleet_agent.ceiling import approvals as ap
from fleet_agent.config import settings
from fleet_agent.coworker import crosspost


@pytest.fixture
def store(tmp_path):
    return ap.ApprovalStore(tmp_path / "approvals.db")


@pytest.fixture
def fake_discord(monkeypatch, tmp_path):
    """Fake discord-mcp via MockTransport; returns the list of captured requests."""
    monkeypatch.setattr(crosspost, "_budget_file", tmp_path / "budget.json")
    monkeypatch.setitem(settings.sfb_channels, "approvals", "999")
    monkeypatch.setattr(settings, "discord_mcp_url", "http://discord.test")
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"message_id": f"m{len(sent)}"})

    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(ap.httpx, "AsyncClient", factory)
    return sent


def _kw(**over):
    base = {
        "actor": "flow:morning_brief",
        "task_id": "t1",
        "server": "email",
        "tool": "send_email",
        "args": {"to": "a@b.c"},
        "reason": "world_effect",
    }
    base.update(over)
    return base


def test_create_assigns_sequential_ids(store):
    a = store.create(**_kw(), ttl_hours=12)
    b = store.create(**_kw(args={"to": "x"}), ttl_hours=12)
    assert (a["id"], b["id"]) == ("A1", "A2")
    assert a["status"] == "pending"
    assert store.get("A1")["args_json"] == json.dumps({"to": "a@b.c"}, sort_keys=True)


def test_list_omits_args_json(store):
    store.create(**_kw(), ttl_hours=12)
    store.create(**_kw(args={"to": "x"}), ttl_hours=12)
    rows = store.list()
    assert [r["id"] for r in rows] == ["A2", "A1"]
    assert all("args_json" not in r for r in rows)
    assert rows[0]["args_summary"] == "to=x"


def test_summarize_args_truncates_and_redacts():
    out = ap.summarize_args({"body": "x" * 100})
    value = out.split("=", 1)[1]
    assert len(value) == 60 and value.endswith("...")
    tok = ap.summarize_args({"t": "ghp_" + "a" * 36})
    assert "[redacted]" in tok and "ghp_" not in tok
    assert len(ap.summarize_args({f"k{i}": "v" * 50 for i in range(30)})) <= 400


def test_meta_roundtrip_and_expired(store):
    from datetime import UTC, datetime, timedelta

    assert store.get_meta("k") is None
    store.set_meta("k", "v")
    assert store.get_meta("k") == "v"
    store.create(**_kw(), ttl_hours=-1)
    store.create(**_kw(args={"to": "x"}), ttl_hours=12)
    exp = store.expired_pending(datetime.now(UTC) + timedelta(minutes=1))
    assert [r["id"] for r in exp] == ["A1"]
    store.set_status("A1", "denied", decided_by="u1")
    assert store.get("A1")["decided_by"] == "u1"


async def test_request_posts_exact_text(fake_discord):
    res = await ap.request_approval(**_kw(args={"to": "a@b.c"}))
    assert res == {"approval_id": "A1", "posted": True, "refused": None}
    assert len(fake_discord) == 1
    req = fake_discord[0]
    assert str(req.url) == "http://discord.test/api/v1/channels/999/messages"
    content = json.loads(req.content)["content"]
    assert content == (
        "[Fritz] Approval A1: flow morning_brief wants email.send_email "
        "(world effect, not in ceiling). Args: to=a@b.c. "
        'Reply "approve A1" or "deny A1" within 12h.'
    )
    assert ap.get_approval_store().get("A1")["discord_message_id"] == "m1"


async def test_identical_pending_request_is_reused(fake_discord):
    first = await ap.request_approval(**_kw())
    second = await ap.request_approval(**_kw())
    assert second == {"approval_id": first["approval_id"], "posted": False, "refused": None}
    assert len(fake_discord) == 1
    assert len(ap.get_approval_store().list()) == 1


async def test_budget_exceeded_refuses_without_row(fake_discord):
    for i in range(20):
        r = await ap.request_approval(**_kw(args={"n": i}))
        assert r["refused"] is None
    res = await ap.request_approval(**_kw(args={"n": 99}))
    assert res == {"approval_id": None, "posted": False, "refused": "approval_budget"}
    assert len(ap.get_approval_store().list(limit=100)) == 20


async def test_empty_channel_refuses(fake_discord, monkeypatch):
    monkeypatch.setitem(settings.sfb_channels, "approvals", "")
    res = await ap.request_approval(**_kw())
    assert res == {"approval_id": None, "posted": False, "refused": "no_approvals_channel"}
    assert ap.get_approval_store().list() == []
    assert fake_discord == []


async def test_failed_post_keeps_row(monkeypatch, tmp_path):
    monkeypatch.setattr(crosspost, "_budget_file", tmp_path / "budget.json")
    monkeypatch.setitem(settings.sfb_channels, "approvals", "999")
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(lambda r: httpx.Response(500))
        return real(*args, **kwargs)

    monkeypatch.setattr(ap.httpx, "AsyncClient", factory)
    res = await ap.request_approval(**_kw())
    assert res == {"approval_id": "A1", "posted": False, "refused": None}
    assert ap.get_approval_store().get("A1") is not None


def test_summarize_args_redacts_secret_keys_and_nested_values():
    out = ap.summarize_args(
        {
            "password": "hunter2",
            "api_key": "abc123",
            "cfg": {"token": "xyz", "host": "example.org"},
            "smtp_pass": "p4ss",
            "items": [{"secret": "s3"}],
            "to": "a@b.c",
        }
    )
    for leaked in ("hunter2", "abc123", "xyz", "p4ss", "s3"):
        assert leaked not in out
    assert "password=[redacted]" in out
    assert "api_key=[redacted]" in out
    assert "cfg.token=[redacted]" in out
    assert "smtp_pass=[redacted]" in out
    assert "to=a@b.c" in out
    assert "cfg.host=example.org" in out


def test_summarize_args_sanitizes_key_value_pair_text():
    out = ap.summarize_args({"header": "Authorization: Bearer abcdef0123456789abcdef0123"})
    assert "abcdef0123456789abcdef0123" not in out
