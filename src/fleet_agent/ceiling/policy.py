"""YAML tool-ceiling policy: decides admit / ask / refuse for unattended callers."""

from __future__ import annotations

import copy
import fnmatch
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from fleet_agent.ceiling.ledger import get_ledger

HEADER = (
    '# Tool ceilings for Fritz. Edited by hand and by "allow A<n>" replies. '
    "Spec: docs/superpowers/specs/2026-12-21-tool-ceiling-ledger-approvals-design.md\n"
)
DEFAULT_TTL_HOURS = 12.0
_SUFFIX_RE = re.compile(r"^(?P<base>.*?)\[operation=(?P<op>[^\]]*)\]$")


@dataclass(frozen=True)
class Verdict:
    action: Literal["admit", "ask", "refuse"]
    reason: str


def match_pattern(pattern: str, server: str, tool: str, args: dict) -> bool:
    """fnmatch on "server.tool"; optional [operation=<glob>] suffix on args."""
    base = pattern
    op_glob: str | None = None
    m = _SUFFIX_RE.match(pattern)
    if m:
        base, op_glob = m.group("base"), m.group("op")
    if not fnmatch.fnmatchcase(f"{server}.{tool}", base):
        return False
    if op_glob is None:
        return True
    operation = (args or {}).get("operation", "")
    return fnmatch.fnmatchcase(str(operation), op_glob)


def _str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str)]


def _empty_data() -> dict:
    return {
        "version": 1,
        "defaults": {"approval_ttl_hours": 12},
        "actors": {},
        "overrides": {},
    }


class CeilingPolicy:
    def __init__(
        self,
        data: dict | None = None,
        *,
        valid: bool = True,
        error: str | None = None,
    ) -> None:
        self.valid = valid
        self.error = error
        self._data: dict = data or {}
        self.ttl_hours: float = DEFAULT_TTL_HOURS
        defaults = self._data.get("defaults")
        if isinstance(defaults, dict):
            try:
                self.ttl_hours = float(defaults.get("approval_ttl_hours", DEFAULT_TTL_HOURS))
            except (TypeError, ValueError):
                self.ttl_hours = DEFAULT_TTL_HOURS

    @classmethod
    def load(cls, path: Path) -> CeilingPolicy:
        """Load the ceilings file. Never raises; failures give valid=False."""
        try:
            text = Path(path).read_text(encoding="utf-8")
        except FileNotFoundError:
            return cls(valid=False, error="ceilings file missing")
        except (OSError, UnicodeDecodeError) as exc:
            return cls(valid=False, error=f"read failed: {exc}"[:200])
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            return cls(valid=False, error=f"yaml error: {exc}".replace("\n", " ")[:200])
        if not isinstance(data, dict):
            return cls(valid=False, error="top level is not a mapping")
        for key in ("actors", "overrides", "defaults"):
            if data.get(key) is not None and not isinstance(data[key], dict):
                return cls(valid=False, error=f"{key} is not a mapping")
        return cls(data)

    def _section(self, name: str) -> dict:
        value = self._data.get(name)
        return value if isinstance(value, dict) else {}

    def override(
        self, server: str, tool: str, args: dict
    ) -> Literal["readonly", "world_effect"] | None:
        overrides = self._section("overrides")
        for p in _str_list(overrides.get("world_effect")):
            if match_pattern(p, server, tool, args):
                return "world_effect"
        for p in _str_list(overrides.get("readonly")):
            if match_pattern(p, server, tool, args):
                return "readonly"
        return None

    def _actor_entry(self, actor: str) -> dict | None:
        actors = self._section("actors")
        entry = actors.get(actor)
        if entry is None and actor.startswith("flow:"):
            entry = actors.get("flow:*")
        return entry if isinstance(entry, dict) else None

    def evaluate(
        self,
        actor: str,
        server: str,
        tool: str,
        args: dict,
        *,
        world_effect: bool,
        known_server: bool,
        raw_url: bool,
    ) -> Verdict:
        if not known_server:
            return Verdict("refuse", "unknown_server")
        if raw_url:
            return Verdict("refuse", "raw_url")
        if not self.valid:
            return Verdict("ask", "ceiling_invalid")
        entry = self._actor_entry(actor)
        if entry is None:
            return Verdict("ask", "not_in_allow")
        allow = _str_list(entry.get("allow"))
        allow_we = _str_list(entry.get("allow_world_effect"))
        in_we = any(match_pattern(p, server, tool, args) for p in allow_we)
        in_allow = in_we or any(match_pattern(p, server, tool, args) for p in allow)
        if not in_allow:
            return Verdict("ask", "not_in_allow")
        if world_effect and not in_we:
            return Verdict("ask", "world_effect")
        return Verdict("admit", "in_ceiling")

    def extend(self, path: Path, actor: str, pattern: str, *, world_effect: bool) -> None:
        """Append pattern to the actor's allow list and rewrite the file atomically.

        Built from a fresh read of the file (never from, or into, this cached policy).
        A missing file starts empty; an invalid file raises ValueError and is left as is.
        A flow actor without its own entry starts from a copy of the flow:* lists, so the
        new entry does not shadow (and narrow) what the flow inherited.
        """
        path = Path(path)
        current = CeilingPolicy.load(path)
        if current.valid:
            data = {**_empty_data(), **copy.deepcopy(current._data)}
        elif path.exists():
            raise ValueError(f"ceilings file invalid, not extending: {current.error}")
        else:
            data = _empty_data()
        actors = data.get("actors")
        if not isinstance(actors, dict):
            actors = {}
        data["actors"] = actors
        entry = actors.get(actor)
        if not isinstance(entry, dict):
            entry = {}
            wildcard = actors.get("flow:*")
            if actor.startswith("flow:") and isinstance(wildcard, dict):
                for k in ("allow", "allow_world_effect"):
                    entry[k] = list(_str_list(wildcard.get(k)))
        actors[actor] = entry
        key = "allow_world_effect" if world_effect else "allow"
        for k in ("allow", "allow_world_effect"):
            if not isinstance(entry.get(k), list):
                entry[k] = []
        if pattern not in entry[key]:
            entry[key].append(pattern)
        body = HEADER + yaml.safe_dump(data, sort_keys=False, allow_unicode=False)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(body)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


_lock = threading.Lock()
_cache: CeilingPolicy | None = None
_cache_key: tuple[str, object] | None = None


def reset_policy_cache() -> None:
    global _cache, _cache_key
    with _lock:
        _cache = None
        _cache_key = None


def get_policy() -> CeilingPolicy:
    """Cached policy; reloads when settings.ceilings_path changes (mtime) or moves."""
    global _cache, _cache_key
    from fleet_agent.config import settings

    path = Path(settings.ceilings_path)
    try:
        stamp: object = path.stat().st_mtime_ns
    except OSError:
        stamp = "missing"
    key = (str(path), stamp)
    with _lock:
        if _cache is not None and _cache_key == key:
            return _cache
        policy = CeilingPolicy.load(path)
        _cache, _cache_key = policy, key
        if not policy.valid:
            try:
                get_ledger().append(
                    "ceiling_error",
                    reason="ceiling_invalid",
                    error=str(policy.error or "")[:200],
                )
            except Exception:  # noqa: BLE001 - ledger trouble must not break calls
                pass
        return policy
