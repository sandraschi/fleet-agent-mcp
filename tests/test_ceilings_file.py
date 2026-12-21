"""The shipped config/ceilings.yaml must load and cover every coworker flow."""

from __future__ import annotations

from pathlib import Path

from fleet_agent.ceiling.policy import CeilingPolicy
from fleet_agent.coworker.tasks import _COWORKER_RUNNERS

CEILINGS_PATH = Path(__file__).resolve().parent.parent / "config" / "ceilings.yaml"


def _actors() -> dict:
    policy = CeilingPolicy.load(CEILINGS_PATH)
    assert policy.valid, policy.error
    return policy._section("actors")


def test_ceilings_file_is_valid():
    assert CeilingPolicy.load(CEILINGS_PATH).valid is True


def test_every_coworker_runner_has_an_entry():
    actors = _actors()
    missing = [k for k in _COWORKER_RUNNERS if f"flow:{k}" not in actors]
    assert missing == []
    assert "router" in actors
    assert "flow:*" in actors


def test_no_bare_wildcard_in_world_effect():
    for actor, entry in _actors().items():
        for pattern in entry.get("allow_world_effect") or []:
            assert pattern.strip() != "*", actor


def test_ceiling_mode_typo_fails_at_startup():
    import pytest
    from pydantic import ValidationError

    from fleet_agent.config import Settings

    with pytest.raises(ValidationError):
        Settings(ceiling_mode="enforced")
    assert Settings(ceiling_mode="enforce").ceiling_mode == "enforce"
