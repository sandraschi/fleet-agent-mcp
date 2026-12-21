"""Tests for stig repo claims around Fritz's contribute pipeline."""

from types import SimpleNamespace

import pytest

from fleet_agent.ceiling.ledger import get_ledger
from fleet_agent.mcp.tools import contribute, repo_claims


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(repo_claims, "REPOS_ROOT", tmp_path)
    return tmp_path


def _fake_run(returncode=0, stdout="", stderr="", calls=None):
    def run(cmd, **kw):
        if calls is not None:
            calls.append(cmd)
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    return run


def test_no_checkout_skips_claim(root, monkeypatch):
    calls: list = []
    monkeypatch.setattr(repo_claims.subprocess, "run", _fake_run(calls=calls))
    out = repo_claims.claim_repo("ghost", "s")
    assert out.status == "no_checkout"
    assert calls == []


def test_claimed_on_exit_0(root, monkeypatch):
    (root / "myrepo").mkdir()
    calls: list = []
    monkeypatch.setattr(repo_claims.subprocess, "run", _fake_run(calls=calls))
    out = repo_claims.claim_repo("myrepo", "contribute")
    assert out.status == "claimed"
    cmd = calls[0]
    assert all(isinstance(c, str) for c in cmd)
    assert cmd[1:4] == ["-NoProfile", "-File", str(repo_claims.STIG_SCRIPT)]
    assert cmd[4:] == [
        "claim",
        "-Agent",
        "fritz",
        "-Repo",
        str(root / "myrepo"),
        "-Scope",
        "*",
        "-Summary",
        "contribute",
        "-TtlHours",
        "2",
    ]


def test_busy_on_live_claim(root, monkeypatch):
    (root / "myrepo").mkdir()
    err = "stig: REFUSED: scope '*' overlaps a live claim; pick other work or wait"
    monkeypatch.setattr(repo_claims.subprocess, "run", _fake_run(2, stderr=err))
    assert repo_claims.claim_repo("myrepo", "s").status == "busy"


def test_missing_script_is_error(root, monkeypatch):
    (root / "myrepo").mkdir()

    def boom(cmd, **kw):
        raise FileNotFoundError("pwsh")

    monkeypatch.setattr(repo_claims.subprocess, "run", boom)
    assert repo_claims.claim_repo("myrepo", "s").status == "error"


def test_other_exit_code_is_error(root, monkeypatch):
    (root / "myrepo").mkdir()
    monkeypatch.setattr(repo_claims.subprocess, "run", _fake_run(1, stderr="bad"))
    assert repo_claims.claim_repo("myrepo", "s").status == "error"


def _refusals() -> list[dict]:
    entries, _ = get_ledger().read_since(None, limit=100)
    return [e for e in entries if e["kind"] == "call_refused"]


@pytest.fixture
def pipeline(monkeypatch):
    state = SimpleNamespace(sh=[], released=[])

    def fake_sh(args, cwd=None, timeout=60, allow_nonzero=False):
        state.sh.append(args)
        return "<error: boom>" if args[:2] == ["git", "clone"] else ""

    monkeypatch.setattr(contribute, "_sh", fake_sh)
    monkeypatch.setattr(contribute, "_sh_shell", lambda cmd, timeout=60: "")
    monkeypatch.setattr(contribute, "_own_gh_user", lambda: "sandraschi")
    monkeypatch.setattr(
        contribute.repo_claims, "release_repo", lambda n, s: state.released.append(n)
    )
    return state


async def test_contribute_skips_busy_repo_and_ledgers(pipeline, monkeypatch):
    monkeypatch.setattr(
        contribute.repo_claims,
        "claim_repo",
        lambda n, s, **k: repo_claims.ClaimOutcome("busy", "x"),
    )
    res = await contribute.fritz_contribute("https://github.com/sandraschi/myrepo")
    assert res["success"] is False
    assert res["reason"] == "repo_claimed"
    assert not any(a[:2] == ["git", "clone"] for a in pipeline.sh)
    ref = _refusals()
    assert ref[-1]["reason"] == "repo_claimed"
    assert ref[-1]["server"] == "github"
    assert ref[-1]["tool"] == "fritz_contribute"
    assert pipeline.released == []


async def test_contribute_claim_error_skips(pipeline, monkeypatch):
    monkeypatch.setattr(
        contribute.repo_claims,
        "claim_repo",
        lambda n, s, **k: repo_claims.ClaimOutcome("error", "x"),
    )
    res = await contribute.fritz_contribute("https://github.com/sandraschi/myrepo")
    assert res["success"] is False
    assert res["reason"] == "claim_error"
    assert _refusals()[-1]["reason"] == "claim_error"
    assert not any(a[:2] == ["git", "clone"] for a in pipeline.sh)


async def test_contribute_releases_after_failure(pipeline, monkeypatch):
    monkeypatch.setattr(
        contribute.repo_claims,
        "claim_repo",
        lambda n, s, **k: repo_claims.ClaimOutcome("claimed", "ok"),
    )
    res = await contribute.fritz_contribute("https://github.com/sandraschi/myrepo")
    assert res["success"] is False  # clone fails
    assert any(a[:2] == ["git", "clone"] for a in pipeline.sh)
    assert pipeline.released == ["myrepo"]


async def test_start_busy_refuses_and_submit_releases(monkeypatch):
    released: list = []
    monkeypatch.setattr(contribute, "_own_gh_user", lambda: "sandraschi")
    monkeypatch.setattr(contribute, "_gogetajob", lambda args, timeout=60: "ok")
    monkeypatch.setattr(contribute.repo_claims, "release_repo", lambda n, s: released.append(n))
    monkeypatch.setattr(
        contribute.repo_claims,
        "claim_repo",
        lambda n, s, **k: repo_claims.ClaimOutcome("busy", "x"),
    )
    res = await contribute.gogetajob_start("sandraschi/myrepo#3")
    assert res["success"] is False
    assert res["reason"] == "repo_claimed"
    res = await contribute.gogetajob_submit("sandraschi/myrepo#3")
    assert res["success"] is True
    assert released == ["myrepo"]


@pytest.mark.parametrize("name", ["..", ".", "a/b", "a\\b", "..\\x", "", "-x", "a b"])
def test_invalid_names_are_error_and_never_run(root, monkeypatch, name):
    calls: list = []
    monkeypatch.setattr(repo_claims.subprocess, "run", _fake_run(calls=calls))
    assert repo_claims.claim_repo(name, "s").status == "error"
    repo_claims.release_repo(name, "s")
    assert calls == []


async def test_contribute_dotdot_url_refuses_with_claim_error(pipeline, root, monkeypatch):
    monkeypatch.setattr(repo_claims, "REPOS_ROOT", root)
    res = await contribute.fritz_contribute("https://github.com/sandraschi/..")
    assert res["success"] is False
    assert res["reason"] == "claim_error"
    assert not any(a[:2] == ["git", "clone"] for a in pipeline.sh)


async def test_contribute_git_suffix_claims_local_checkout(pipeline, root, monkeypatch):
    (root / "foo").mkdir()
    claimed: list = []

    def fake_claim(name, summary, **kw):
        claimed.append(name)
        return repo_claims.ClaimOutcome("claimed", "ok")

    monkeypatch.setattr(contribute.repo_claims, "claim_repo", fake_claim)
    await contribute.fritz_contribute("https://github.com/sandraschi/foo.git")
    assert claimed == ["foo"]
    assert pipeline.released == ["foo"]
