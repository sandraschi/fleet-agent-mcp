"""Approval replies are polled on their own timer, whatever the agentic loop interval is."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from fleet_agent.ceiling import approval_poll
from fleet_agent.config import settings
from fleet_agent.engine import agentic_loop


@pytest.fixture
def poll(monkeypatch):
    mock = AsyncMock(return_value={"decided": 0, "expired": 0})
    monkeypatch.setattr(approval_poll, "poll_approvals", mock)
    monkeypatch.setattr(agentic_loop, "_APPROVAL_POLL_SECONDS", 0.01)
    # A slow agentic loop: 600 s is the interval configured on Goliath.
    monkeypatch.setattr(agentic_loop, "_get_interval", lambda: 600)
    monkeypatch.setattr(agentic_loop, "_handle_task_tick", AsyncMock())
    return mock


async def _run_loops_briefly() -> None:
    agentic_loop.start_agentic_loop()
    try:
        await asyncio.sleep(0.3)
    finally:
        agentic_loop.stop_agentic_loop()
        await asyncio.sleep(0)


async def test_replies_are_polled_while_the_agentic_loop_sleeps(poll):
    await _run_loops_briefly()
    assert poll.await_count >= 2
    count = poll.await_count
    await asyncio.sleep(0.05)
    assert poll.await_count == count  # stopped together with the loop


async def test_a_failing_poll_does_not_end_the_timer(poll):
    poll.side_effect = RuntimeError("boom")
    await _run_loops_briefly()
    assert poll.await_count >= 2


async def test_polling_can_be_switched_off(poll, monkeypatch):
    monkeypatch.setattr(settings, "approval_poll_enabled", False)
    await _run_loops_briefly()
    poll.assert_not_awaited()
