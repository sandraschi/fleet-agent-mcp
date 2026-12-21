"""Tests for ceiling caller context."""

from fleet_agent.ceiling.context import (
    acting_as,
    call_task_id,
    current_actor,
    is_interactive,
    run_state,
    start_run,
)


def test_start_run_sets_and_resets():
    with start_run("flow:x", "t1") as state:
        assert current_actor() == "flow:x"
        assert call_task_id.get() == "t1"
        assert run_state.get() is state
    assert current_actor() == "unknown"
    assert call_task_id.get() is None
    assert run_state.get() is None


def test_acting_as_keeps_run_state():
    with start_run("flow:x") as state:
        with acting_as("script:s1"):
            assert current_actor() == "script:s1"
            assert run_state.get() is state
        assert current_actor() == "flow:x"


def test_is_interactive():
    assert is_interactive("voice")
    assert is_interactive("webapp")
    assert not is_interactive("mcp-client:opencode")
    assert not is_interactive("router")
    assert not is_interactive("unknown")
