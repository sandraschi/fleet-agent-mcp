"""Read-only approvals and ledger REST endpoints (consumed by devcraft)."""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from fleet_agent import server
from fleet_agent.ceiling.approvals import get_approval_store
from fleet_agent.ceiling.ledger import get_ledger


@pytest.fixture
def client():
    # The full app factory mounts the MCP ASGI app and runs heavy startup, so a
    # minimal app with the same Route definitions is used.
    app = Starlette(
        routes=[
            Route("/api/approvals", endpoint=server.api_approvals_list, methods=["GET"]),
            Route("/api/ledger", endpoint=server.api_ledger_list, methods=["GET"]),
        ]
    )
    return TestClient(app)


def _make_approval(tool: str = "script_run") -> dict:
    return get_approval_store().create(
        actor="flow:x",
        task_id=None,
        server="fleet-agent",
        tool=tool,
        args={"secret": "value"},
        reason="over ceiling",
        ttl_hours=12,
    )


def test_approvals_endpoint_omits_args_json(client):
    _make_approval()
    r = client.get("/api/approvals")
    assert r.status_code == 200
    body = r.json()
    assert body["success"] is True
    assert len(body["approvals"]) == 1
    assert "args_json" not in body["approvals"][0]
    assert body["approvals"][0]["status"] == "pending"


def test_approvals_status_all(client):
    a = _make_approval("one")
    _make_approval("two")
    get_approval_store().set_status(a["id"], "denied")
    assert len(client.get("/api/approvals").json()["approvals"]) == 1
    assert len(client.get("/api/approvals?status=all").json()["approvals"]) == 2
    assert client.get("/api/approvals?status=bogus").status_code == 400
    assert client.get("/api/approvals?limit=abc").status_code == 400


def test_ledger_since_seq_and_last_seq(client):
    ledger = get_ledger()
    for i in range(5):
        ledger.append("call_admitted", n=i)
    body = client.get("/api/ledger").json()
    assert body["success"] is True
    assert len(body["entries"]) == 5
    assert body["last_seq"] == body["entries"][-1]["seq"]
    first = body["entries"][1]["seq"]
    after = client.get(f"/api/ledger?since_seq={first}").json()
    assert [e["seq"] for e in after["entries"]] == [e["seq"] for e in body["entries"][2:]]
    assert len(client.get("/api/ledger?limit=2").json()["entries"]) == 2


def test_ledger_bad_since_seq_is_400(client):
    r = client.get("/api/ledger?since_seq=abc")
    assert r.status_code == 400
    assert r.json()["success"] is False
    assert client.get("/api/ledger?limit=x").status_code == 400
