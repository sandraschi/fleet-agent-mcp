"""Append-only JSONL movement ledger."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

LEDGER_KINDS = frozenset(
    {
        "call_admitted",
        "call_result",
        "call_refused",
        "approval_requested",
        "approval_granted",
        "approval_denied",
        "approval_expired",
        "ceiling_extended",
        "ceiling_error",
        "would_ask",
        "would_refuse",
    }
)

_FORBIDDEN_FIELDS = frozenset({"args", "arguments"})


def args_sha256(args: dict[str, Any]) -> str:
    blob = json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _parse_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    entries: list[dict] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and isinstance(obj.get("seq"), int):
                entries.append(obj)
    return entries


class Ledger:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        entries = _parse_lines(self.path)
        self.last_seq: int = max((e["seq"] for e in entries), default=0)
        self._ensure_newline_end()

    def _ensure_newline_end(self) -> None:
        """If a crash left a partial last line, start the next entry on a fresh line."""
        if not self.path.exists() or self.path.stat().st_size == 0:
            return
        with self.path.open("rb") as fh:
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                with self.path.open("ab") as out:
                    out.write(b"\n")

    def append(self, kind: str, **fields: Any) -> int:
        if kind not in LEDGER_KINDS:
            raise ValueError(f"unknown ledger kind: {kind}")
        bad = _FORBIDDEN_FIELDS & fields.keys()
        if bad:
            raise ValueError(f"ledger must not record arguments: {sorted(bad)}")
        with self._lock:
            seq = self.last_seq + 1
            entry: dict[str, Any] = {
                "seq": seq,
                "recorded_at": datetime.now(UTC).isoformat(),
                "kind": kind,
            }
            entry.update({k: v for k, v in fields.items() if v is not None})
            line = json.dumps(entry, ensure_ascii=True, default=str)
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            self.last_seq = seq
            return seq

    def read_since(self, since_seq: int | None, limit: int = 200) -> tuple[list[dict], int]:
        with self._lock:
            entries = _parse_lines(self.path)
            last = self.last_seq
        if since_seq is None:
            return entries[-limit:] if limit > 0 else [], last
        return [e for e in entries if e["seq"] > since_seq][:limit], last


_ledger: Ledger | None = None


def get_ledger() -> Ledger:
    global _ledger
    if _ledger is None:
        from fleet_agent.config import settings

        _ledger = Ledger(settings.data_dir / "ledger" / "movements.jsonl")
    return _ledger


def reset_ledger_for_tests(path: Path) -> None:
    global _ledger
    _ledger = Ledger(path)
