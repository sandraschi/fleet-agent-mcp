"""Claim own repos on the stigmergy board before Fritz pushes to them."""

from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

logger = logging.getLogger("fleet_agent.tools.repo_claims")

REPOS_ROOT = Path("D:/Dev/repos")
STIG_SCRIPT = Path("D:/Dev/repos/mcp-central-docs/scripts/stig.ps1")
PWSH = Path("C:/Program Files/PowerShell/7/pwsh.exe")
AGENT = "fritz"


@dataclass
class ClaimOutcome:
    status: Literal["claimed", "busy", "no_checkout", "error"]
    detail: str


_NAME_RE = re.compile(r"[A-Za-z0-9][\w.-]*")


def _checkout_path(repo_name: str) -> Path | None:
    """REPOS_ROOT/<name> if the name is a plain single directory name, else None."""
    if not _NAME_RE.fullmatch(repo_name) or repo_name in (".", ".."):
        return None
    checkout = REPOS_ROOT / repo_name
    if checkout.resolve().parent != REPOS_ROOT.resolve():
        return None
    return checkout


def claim_repo(repo_name: str, summary: str, *, ttl_hours: float = 2.0) -> ClaimOutcome:
    """Claim the whole repo as agent fritz. `claim` itself refuses on a live
    overlapping claim, so no separate sense call (and no race) is needed."""
    checkout = _checkout_path(repo_name)
    if checkout is None:
        return ClaimOutcome("error", f"invalid repo name: {repo_name!r}")
    if not checkout.is_dir():
        return ClaimOutcome("no_checkout", f"no checkout at {checkout}")
    cmd = [
        str(PWSH),
        "-NoProfile",
        "-File",
        str(STIG_SCRIPT),
        "claim",
        "-Agent",
        AGENT,
        "-Repo",
        str(checkout),
        "-Scope",
        "*",
        "-Summary",
        summary,
        "-TtlHours",
        f"{ttl_hours:g}",
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except Exception as e:
        return ClaimOutcome("error", str(e)[:300])
    if r.returncode == 0:
        return ClaimOutcome("claimed", (r.stdout or "").strip()[:300])
    stderr = (r.stderr or "").strip()
    if r.returncode == 2 and "overlaps a live claim" in stderr:
        return ClaimOutcome("busy", stderr[:300])
    detail = stderr or (r.stdout or "").strip() or "no output"
    return ClaimOutcome("error", f"exit {r.returncode}: {detail}"[:300])


def release_repo(repo_name: str, summary: str) -> None:
    """Release the fritz claim on the repo. Best effort; failures are logged."""
    checkout = _checkout_path(repo_name)
    if checkout is None:
        logger.warning("stig release skipped, invalid repo name: %r", repo_name)
        return
    cmd = [
        str(PWSH),
        "-NoProfile",
        "-File",
        str(STIG_SCRIPT),
        "release",
        "-Agent",
        AGENT,
        "-Repo",
        str(checkout),
        "-Scope",
        "*",
        "-Summary",
        summary,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            logger.warning("stig release %s failed: exit %s %s", repo_name, r.returncode, r.stderr)
    except Exception as e:
        logger.warning("stig release %s failed: %s", repo_name, e)
