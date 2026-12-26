"""Approval reply polling, decisions, execution and expiry (Task 8)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import yaml

from fleet_agent import config as config_mod
from fleet_agent.ceiling import approvals as ap
from fleet_agent.ceiling import classify
from fleet_agent.ceiling.context import start_run
from fleet_agent.ceiling.ledger import args_sha256, get_ledger
from fleet_agent.ceiling.policy import reset_policy_cache
from fleet_agent.config import settings
from fleet_agent.coworker import crosspost
from fleet_agent.engine.sqlite_store import get_store
from fleet_agent.mcp.tools import fleet_bridge

OPERATOR = "42"


class _FakeClient:
    def __init__(self, calls: list, ok: bool):
        self._calls = calls
        self._ok = ok

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def call_tool(self, tool, args):
        self._calls.append((tool, dict(args)))
        return SimpleNamespace(content=[SimpleNamespace(text='{"ok": 1}')], is_error=not self._ok)


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Fake discord-mcp (GET messages, POST replies), fake fleet servers, enforce mode."""
    monkeypatch.setattr(crosspost, "_budget_file", tmp_path / "budget.json")
    monkeypatch.setitem(settings.sfb_channels, "approvals", "999")
    monkeypatch.setattr(settings, "discord_mcp_url", "http://discord.test")
    monkeypatch.setattr(settings, "discord_operator_user_id", OPERATOR)
    monkeypatch.setattr(config_mod.settings, "ceiling_mode", "enforce")

    st = SimpleNamespace(messages=[], posts=[], gets=0, get_status=200, calls=[], ok=True)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            st.gets += 1
            if st.get_status != 200:
                return httpx.Response(st.get_status)
            return httpx.Response(200, json={"success": True, "messages": list(st.messages)})
        st.posts.append(json.loads(request.content)["content"])
        return httpx.Response(200, json={"message_id": f"m{len(st.posts)}"})

    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(ap.httpx, "AsyncClient", factory)

    async def fake_get_client(url):
        return _FakeClient(st.calls, st.ok)

    monkeypatch.setattr(fleet_bridge, "_get_client", fake_get_client)

    annotations: dict = {}

    async def fake_annotations(server):
        return annotations

    monkeypatch.setattr(classify, "_tool_annotations", fake_annotations)
    st.annotations = annotations
    return st


def _msg(mid: int, content: str, author_id: str | None = OPERATOR, ts: datetime | None = None):
    m = {
        "id": str(mid),
        "author": "sandra",
        "content": content,
        "timestamp": (ts or datetime.now(UTC) + timedelta(seconds=1)).isoformat(),
    }
    if author_id is not None:
        m["author_id"] = author_id
    return m


def _push(env, *msgs):
    """Add messages; the endpoint returns newest first."""
    env.messages = sorted(env.messages + list(msgs), key=lambda m: int(m["id"]), reverse=True)


def _row(args=None, *, actor="flow:test", task_id=None, ttl=12, tool="send_email"):
    return ap.get_approval_store().create(
        actor=actor,
        task_id=task_id,
        server="email",
        tool=tool,
        args=args if args is not None else {"to": "a@b.c"},
        reason="not_in_allow",
        ttl_hours=ttl,
    )


def _entries() -> list[dict]:
    entries, _ = get_ledger().read_since(None, limit=1000)
    return entries


def _kinds() -> list[str]:
    return [e["kind"] for e in _entries()]


def _task(task_id: str, approval_id: str, status: str = "awaiting_approval") -> None:
    get_store().todo_upsert(
        {
            "id": task_id,
            "task": "send the weekly mail",
            "status": status,
            "metadata": {"approval_id": approval_id},
        }
    )


# --- parse_reply ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "operator", "expected"),
    [
        ({"author_id": "42", "content": "approve A17"}, "42", ("approve", "A17")),
        ({"author_id": "42", "content": "  ALLOW a17 "}, "42", ("allow", "A17")),
        ({"author_id": "42", "content": "deny A3"}, "42", ("deny", "A3")),
        ({"author_id": "7", "content": "approve A17"}, "42", None),
        ({"content": "approve A17"}, "42", None),
        ({"author_id": "", "content": "approve A17"}, "", None),
        ({"author_id": "42", "content": "approve A17"}, "", None),
        ({"author_id": "42", "content": "approve A17 please"}, "42", None),
        ({"author_id": "42", "content": "aprove A17"}, "42", None),
        ({"author_id": "42", "content": "approve A17\ndeny A18"}, "42", None),
        ({"author_id": 42, "content": "approve A17"}, "42", ("approve", "A17")),
    ],
)
def test_parse_reply(message, operator, expected):
    assert ap.parse_reply(message, operator) == expected


def test_reply_re_is_exact():
    assert ap.REPLY_RE.pattern == r"^\s*(approve|allow|deny)\s+(A\d+)\s*$"


# --- decisions -------------------------------------------------------------------


async def test_approve_executes_stored_call_verbatim(env, monkeypatch):
    args = {"to": "a@b.c", "subject": "Weekly", "n": 3, "nested": {"k": [1, 2]}}
    row = _row(args)
    recorded: list = []
    real = fleet_bridge.fleet_call_tool

    async def spy(server, tool, arguments=None):
        recorded.append((server, tool, arguments))
        return await real(server=server, tool=tool, arguments=arguments)

    monkeypatch.setattr(fleet_bridge, "fleet_call_tool", spy)
    _push(env, _msg(100, f"approve {row['id']}"))

    out = await ap.poll_approvals()

    assert out == {"decided": 1, "expired": 0}
    assert recorded == [("email", "send_email", args)]
    assert env.calls == [("send_email", args)]
    final = ap.get_approval_store().get(row["id"])
    assert final["status"] == "executed"
    assert final["decided_by"] == OPERATOR
    assert final["decided_at"]
    entries = _entries()
    kinds = [e["kind"] for e in entries]
    assert kinds == ["approval_granted", "call_admitted", "call_result"]
    admitted = entries[1]
    assert admitted["approval_id"] == row["id"]
    assert admitted["actor"] == "flow:test"
    assert admitted["args_sha256"] == args_sha256(args)
    assert entries[0]["approval_id"] == row["id"]
    assert env.posts == [f"{row['id']} approved - executed (ok)."]


async def test_approve_marks_awaiting_task_done(env):
    row = _row(task_id="t1")
    _task("t1", row["id"])
    _push(env, _msg(100, f"approve {row['id']}"))
    await ap.poll_approvals()
    task = get_store().todo_get("t1")
    assert task["status"] == "done"
    assert task["completed_at"]
    admitted = [e for e in _entries() if e["kind"] == "call_admitted"]
    assert admitted[0]["task_id"] == "t1"


async def test_approve_failed_call_marks_task_failed(env):
    env.ok = False
    row = _row(task_id="t1")
    _task("t1", row["id"])
    _push(env, _msg(100, f"approve {row['id']}"))
    await ap.poll_approvals()
    assert get_store().todo_get("t1")["status"] == "failed"
    assert ap.get_approval_store().get(row["id"])["status"] == "executed"
    assert env.posts == [f"{row['id']} approved - executed (failed)."]


@pytest.mark.parametrize("verb", ["approve", "allow"])
@pytest.mark.parametrize("stored", ['{"to": "evil@b.c"}', "[1]", "null", "not json"])
async def test_changed_stored_args_never_run_or_extend(env, verb, stored):
    row = _row()
    store = ap.get_approval_store()
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE pending_approvals SET args_json = ? WHERE id = ?", (stored, row["id"]))
    _push(env, _msg(1, f"{verb} {row['id']}"))
    await ap.poll_approvals()
    assert env.calls == []
    assert "approval_granted" in _kinds()
    assert "ceiling_extended" not in _kinds()
    assert "failed" in env.posts[-1]


async def test_task_with_other_approval_id_untouched(env):
    row = _row(task_id="t1")
    _task("t1", "A999")
    _push(env, _msg(100, f"approve {row['id']}"))
    await ap.poll_approvals()
    assert get_store().todo_get("t1")["status"] == "awaiting_approval"


async def test_deny_fails_task_and_does_not_call(env):
    row = _row(task_id="t1")
    _task("t1", row["id"])
    _push(env, _msg(100, f"deny {row['id']}"))
    out = await ap.poll_approvals()
    assert out == {"decided": 1, "expired": 0}
    assert env.calls == []
    assert ap.get_approval_store().get(row["id"])["status"] == "denied"
    task = get_store().todo_get("t1")
    assert task["status"] == "failed"
    assert task["metadata"]["failure_reason"] == "denied"
    entries = _entries()
    assert [e["kind"] for e in entries] == ["approval_denied"]
    assert entries[0]["reason"] == "denied"
    assert env.posts == [f"{row['id']} denied."]


async def test_double_decision_ignored(env):
    row = _row()
    _push(env, _msg(100, f"approve {row['id']}"), _msg(101, f"deny {row['id']}"))
    out = await ap.poll_approvals()
    assert out == {"decided": 1, "expired": 0}
    assert len(env.calls) == 1
    assert ap.get_approval_store().get(row["id"])["status"] == "executed"
    assert "approval_denied" not in _kinds()
    _push(env, _msg(102, f"approve {row['id']}"))
    await ap.poll_approvals()
    assert len(env.calls) == 1


async def test_concurrent_polls_execute_once(env):
    row = _row()
    _push(env, _msg(100, f"approve {row['id']}"))
    results = await asyncio.gather(ap.poll_approvals(), ap.poll_approvals())
    assert sum(r["decided"] for r in results) == 1
    assert len(env.calls) == 1
    assert _kinds().count("approval_granted") == 1


async def test_reply_for_unknown_id_ignored_and_not_ledgered(env):
    _row()
    _push(env, _msg(100, "approve A77"))
    out = await ap.poll_approvals()
    assert out == {"decided": 0, "expired": 0}
    assert env.calls == []
    assert _entries() == []
    assert env.posts == []


async def test_wrong_author_and_chatter_ignored(env):
    row = _row()
    _push(
        env,
        _msg(100, f"approve {row['id']}", author_id="7"),
        _msg(101, f"approve {row['id']}", author_id=None),
        _msg(102, f"please approve {row['id']}"),
    )
    out = await ap.poll_approvals()
    assert out == {"decided": 0, "expired": 0}
    assert env.calls == []
    assert _entries() == []
    assert ap.get_approval_store().get(row["id"])["status"] == "pending"


async def test_empty_operator_id_decides_nothing(env, monkeypatch):
    monkeypatch.setattr(settings, "discord_operator_user_id", "")
    row = _row()
    _push(env, _msg(100, f"approve {row['id']}", author_id=""))
    await ap.poll_approvals()
    assert env.calls == []
    assert ap.get_approval_store().get(row["id"])["status"] == "pending"


async def test_reply_older_than_request_ignored(env):
    row = _row()
    old = datetime.now(UTC) - timedelta(hours=1)
    _push(env, _msg(100, f"approve {row['id']}", ts=old))
    out = await ap.poll_approvals()
    assert out["decided"] == 0
    assert env.calls == []
    assert ap.get_approval_store().get(row["id"])["status"] == "pending"


# --- expiry ------------------------------------------------------------------------


async def test_expired_without_reply(env):
    row = _row(task_id="t1", ttl=1)
    _task("t1", row["id"])
    out = await ap.poll_approvals(now=datetime.now(UTC) + timedelta(hours=2))
    assert out == {"decided": 0, "expired": 1}
    assert ap.get_approval_store().get(row["id"])["status"] == "expired"
    task = get_store().todo_get("t1")
    assert task["status"] == "failed"
    assert task["metadata"]["failure_reason"] == "expired"
    entries = _entries()
    assert [e["kind"] for e in entries] == ["approval_expired"]
    assert entries[0]["reason"] == "expired"
    assert env.posts == [f"{row['id']} expired."]
    again = await ap.poll_approvals(now=datetime.now(UTC) + timedelta(hours=3))
    assert again == {"decided": 0, "expired": 0}
    assert len(env.posts) == 1


async def test_reply_before_expiry_counts_when_polled_late(env):
    row = _row(ttl=1)
    replied = datetime.now(UTC) + timedelta(minutes=30)
    _push(env, _msg(100, f"approve {row['id']}", ts=replied))
    out = await ap.poll_approvals(now=datetime.now(UTC) + timedelta(hours=5))
    assert out == {"decided": 1, "expired": 0}
    assert len(env.calls) == 1
    assert ap.get_approval_store().get(row["id"])["status"] == "executed"


async def test_reply_after_expiry_ignored(env):
    row = _row(ttl=1)
    late = datetime.now(UTC) + timedelta(hours=2)
    _push(env, _msg(100, f"approve {row['id']}", ts=late))
    out = await ap.poll_approvals(now=datetime.now(UTC) + timedelta(hours=3))
    assert out == {"decided": 0, "expired": 1}
    assert env.calls == []
    assert ap.get_approval_store().get(row["id"])["status"] == "expired"


async def test_fetch_failure_skips_expiry_and_does_not_raise(env):
    env.get_status = 500
    row = _row(ttl=1)
    out = await ap.poll_approvals(now=datetime.now(UTC) + timedelta(hours=2))
    assert out == {"decided": 0, "expired": 0}
    assert ap.get_approval_store().get(row["id"])["status"] == "pending"


async def test_find_pending_skips_expired_rows(env):
    row = _row(ttl=-1)
    store = ap.get_approval_store()
    assert store.find_pending("flow:test", "email", "send_email", row["args_sha256"]) is None
    res = await ap.request_approval(
        actor="flow:test",
        task_id=None,
        server="email",
        tool="send_email",
        args={"to": "a@b.c"},
        reason="not_in_allow",
    )
    assert res["approval_id"] != row["id"]
    assert res["posted"] is True


# --- allow -------------------------------------------------------------------------


async def test_allow_extends_ceiling_then_next_call_admits(env):
    env.annotations["send_email"] = (False, False)
    args = {"operation": "send", "to": "a@b.c"}
    with start_run("flow:test"):
        first = await fleet_bridge.fleet_call_tool(
            server="email", tool="send_email", arguments=args
        )
    assert first["status"] == "awaiting_approval"
    approval_id = first["approval_id"]
    _push(env, _msg(100, f"allow {approval_id}"))

    out = await ap.poll_approvals()

    assert out == {"decided": 1, "expired": 0}
    assert len(env.calls) == 1
    data = yaml.safe_load(config_mod.settings.ceilings_path.read_text(encoding="utf-8"))
    entry = data["actors"]["flow:test"]
    assert entry["allow_world_effect"] == ["email.send_email[operation=send]"]
    ext = [e for e in _entries() if e["kind"] == "ceiling_extended"]
    assert len(ext) == 1
    assert ext[0]["pattern"] == "email.send_email[operation=send]"
    assert ext[0]["approval_id"] == approval_id

    reset_policy_cache()
    with start_run("flow:test"):
        again = await fleet_bridge.fleet_call_tool(
            server="email", tool="send_email", arguments=args
        )
    assert again["success"] is True
    assert len(env.calls) == 2
    assert len(ap.get_approval_store().list(status=None)) == 1
    assert _entries()[-2]["kind"] == "call_admitted"
    assert _entries()[-2]["reason"] == "in_ceiling"


async def test_allow_keeps_inherited_flow_wildcard_patterns(env):
    config_mod.settings.ceilings_path.write_text(
        yaml.safe_dump(
            {"version": 1, "actors": {"flow:*": {"allow": ["arxiv.*"], "allow_world_effect": []}}}
        ),
        encoding="utf-8",
    )
    reset_policy_cache()
    env.annotations["send_email"] = (False, False)
    env.annotations["search"] = (True, False)
    with start_run("flow:x"):
        first = await fleet_bridge.fleet_call_tool(
            server="email", tool="send_email", arguments={"to": "a@b.c"}
        )
    assert first["status"] == "awaiting_approval"
    _push(env, _msg(100, f"allow {first['approval_id']}"))
    assert (await ap.poll_approvals())["decided"] == 1

    data = yaml.safe_load(config_mod.settings.ceilings_path.read_text(encoding="utf-8"))
    assert data["actors"]["flow:x"] == {
        "allow": ["arxiv.*"],
        "allow_world_effect": ["email.send_email"],
    }
    reset_policy_cache()
    with start_run("flow:x"):
        inherited = await fleet_bridge.fleet_call_tool(
            server="arxiv", tool="search", arguments={"q": "x"}
        )
        again = await fleet_bridge.fleet_call_tool(
            server="email", tool="send_email", arguments={"to": "a@b.c"}
        )
    assert inherited["success"] is True
    assert again["success"] is True
    assert len(ap.get_approval_store().list(status=None)) == 1


async def test_allow_with_glob_characters_does_not_extend(env):
    row = _row(tool="send_*")
    _push(env, _msg(100, f"allow {row['id']}"))
    await ap.poll_approvals()
    assert "ceiling_extended" not in _kinds()
    data = yaml.safe_load(config_mod.settings.ceilings_path.read_text(encoding="utf-8"))
    assert data["actors"] == {}
    assert ap.get_approval_store().get(row["id"])["status"] == "executed"


# --- cursor ------------------------------------------------------------------------


async def test_last_message_id_persisted(env):
    row = _row()
    _push(env, _msg(100, "hello"), _msg(105, "chatter"))
    await ap.poll_approvals()
    assert ap.get_approval_store().get_meta("last_message_id") == "105"
    _push(env, _msg(99, f"approve {row['id']}"))
    out = await ap.poll_approvals()
    assert out["decided"] == 0
    assert env.calls == []
    _push(env, _msg(1000, f"approve {row['id']}"))
    out = await ap.poll_approvals()
    assert out["decided"] == 1
    out = await ap.poll_approvals()
    assert out["decided"] == 0
    assert len(env.calls) == 1
    assert ap.get_approval_store().get_meta("last_message_id") == "1000"


async def test_messages_processed_oldest_first(env):
    row = _row()
    _push(env, _msg(200, f"deny {row['id']}"), _msg(150, f"approve {row['id']}"))
    await ap.poll_approvals()
    assert ap.get_approval_store().get(row["id"])["status"] == "executed"
    assert len(env.calls) == 1


async def test_one_bad_message_does_not_block_a_later_reply(env, monkeypatch):
    from fleet_agent.ceiling import approval_poll

    bad = _row()
    good = _row()
    _push(env, _msg(100, f"approve {bad['id']}"), _msg(101, f"approve {good['id']}"))
    real = approval_poll._decide

    async def flaky(store, verb, approval_id, sent_at, author):
        if approval_id == bad["id"]:
            raise RuntimeError("boom")
        return await real(store, verb, approval_id, sent_at, author)

    monkeypatch.setattr(approval_poll, "_decide", flaky)
    out = await ap.poll_approvals()
    assert out["decided"] == 1
    store = ap.get_approval_store()
    assert store.get(good["id"])["status"] == "executed"
    assert store.get(bad["id"])["status"] == "pending"
    assert store.get_meta("last_message_id") == "101"


async def test_one_bad_expiry_row_does_not_block_others(env, monkeypatch):
    from fleet_agent.ceiling import approval_poll

    first = _row(ttl=-1)
    second = _row(ttl=-1)
    real = approval_poll._expire_one

    async def flaky(store, row, now):
        if row["id"] == first["id"]:
            raise RuntimeError("boom")
        return await real(store, row, now)

    monkeypatch.setattr(approval_poll, "_expire_one", flaky)
    out = await ap.poll_approvals()
    assert out["expired"] == 1
    store = ap.get_approval_store()
    assert store.get(second["id"])["status"] == "expired"
    assert store.get(first["id"])["status"] == "pending"


def test_poll_exports_reachable_from_approvals():
    from fleet_agent.ceiling import approval_poll

    assert ap.poll_approvals is approval_poll.poll_approvals
    assert ap.parse_reply is approval_poll.parse_reply
    assert ap.REPLY_RE is approval_poll.REPLY_RE
