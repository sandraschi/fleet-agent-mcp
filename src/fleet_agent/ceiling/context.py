"""Caller context for tool-call ceilings (ContextVars)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class RunState:
    held_approval_id: str | None = None


@dataclass
class ApprovalToken:
    """One-shot admission for exactly one stored call (server, tool and args hash)."""

    approval_id: str
    args_sha256: str
    server: str
    tool: str
    used: bool = False


call_actor: ContextVar[str | None] = ContextVar("call_actor", default=None)
call_task_id: ContextVar[str | None] = ContextVar("call_task_id", default=None)
run_state: ContextVar[RunState | None] = ContextVar("run_state", default=None)
approval_token: ContextVar[ApprovalToken | None] = ContextVar("approval_token", default=None)

INTERACTIVE_ACTORS = frozenset({"voice", "webapp"})


def current_actor() -> str:
    return call_actor.get() or "unknown"


def is_interactive(actor: str) -> bool:
    return actor in INTERACTIVE_ACTORS


@contextmanager
def start_run(actor: str, task_id: str | None = None) -> Iterator[RunState]:
    state = RunState()
    t_actor = call_actor.set(actor)
    t_task = call_task_id.set(task_id)
    t_state = run_state.set(state)
    try:
        yield state
    finally:
        run_state.reset(t_state)
        call_task_id.reset(t_task)
        call_actor.reset(t_actor)


@contextmanager
def acting_as(actor: str) -> Iterator[None]:
    token = call_actor.set(actor)
    try:
        yield
    finally:
        call_actor.reset(token)
