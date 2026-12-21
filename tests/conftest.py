"""Shared pytest fixtures."""

import pytest


@pytest.fixture(autouse=True)
def _isolated_fleet_agent_db(tmp_path, monkeypatch):
    """Redirect the SQLite store and state machine to a per-test temp DB.

    Without this, StateMachine.start(...) (used throughout test_state_machine.py,
    test_gate_engine.py, etc.) wrote workflow instances straight into the real
    ~/.fleet-agent/fleet-agent.db. Since the fleet-agent-mcp service normally
    runs live in the background, its agentic loop would pick those test
    instances up and tick them for real - including real Ollama LLM calls.
    That is how ~275 stray gate-test/typed-flow/agent-demo instances
    accumulated over three weeks and eventually starved real task processing
    (see agentic_loop._reap_if_stalled for the runtime-side hard ceiling that
    now also bounds this class of bug).
    """
    from fleet_agent import config as config_mod
    from fleet_agent.engine import sqlite_store as store_mod
    from fleet_agent.engine import state_machine as sm_mod

    test_db = tmp_path / "test-fleet-agent.db"
    monkeypatch.setattr(config_mod.settings, "db_path", test_db)
    store_mod._store = store_mod.SqliteStore(db_path=test_db)
    sm_mod._state_machine = sm_mod.StateMachine()
    yield
    store_mod._store = None
    sm_mod._state_machine = None


@pytest.fixture(autouse=True)
def _isolated_ledger(tmp_path):
    """Point the movement ledger at a per-test temp file."""
    from fleet_agent.ceiling import approvals as approvals_mod
    from fleet_agent.ceiling import ledger as ledger_mod

    ledger_mod.reset_ledger_for_tests(tmp_path / "ledger" / "movements.jsonl")
    approvals_mod.reset_approval_store_for_tests()
    yield
    ledger_mod._ledger = None
    approvals_mod.reset_approval_store_for_tests()


@pytest.fixture(autouse=True)
def _isolated_ceilings(tmp_path, monkeypatch):
    """Per-test ceilings file (valid, empty actors), observe mode, fresh caches."""
    from fleet_agent import config as config_mod
    from fleet_agent.ceiling.classify import clear_annotation_cache
    from fleet_agent.ceiling.policy import reset_policy_cache

    path = tmp_path / "ceilings.yaml"
    path.write_text("version: 1\nactors: {}\n", encoding="utf-8")
    monkeypatch.setattr(config_mod.settings, "ceilings_path", path)
    monkeypatch.setattr(config_mod.settings, "ceiling_mode", "observe")
    reset_policy_cache()
    clear_annotation_cache()
    yield
    reset_policy_cache()
    clear_annotation_cache()
