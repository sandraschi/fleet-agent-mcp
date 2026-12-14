"""teleport_unpack must only write regular files inside the target directory."""

import tarfile

from fleet_agent.mcp.tools.teleport import _safe_member_path


def _file(name: str) -> tarfile.TarInfo:
    return tarfile.TarInfo(name)


def test_member_inside_target_is_allowed(tmp_path):
    target = tmp_path / "agent"
    target.mkdir()
    path = _safe_member_path(target, _file("memory/notes.md"))
    assert path == (target / "memory" / "notes.md").resolve()


def test_traversal_member_is_skipped(tmp_path):
    target = tmp_path / "agent"
    target.mkdir()
    assert _safe_member_path(target, _file("../escaped.txt")) is None


def test_sibling_prefix_is_skipped(tmp_path):
    # The old check was str(resolved).startswith(str(target)), which let
    # "<target>-evil/x" through.
    target = tmp_path / "agent"
    target.mkdir()
    assert _safe_member_path(target, _file("../agent-evil/x.txt")) is None


def test_absolute_member_is_skipped(tmp_path):
    target = tmp_path / "agent"
    target.mkdir()
    assert _safe_member_path(target, _file(str(tmp_path / "elsewhere.txt"))) is None


def test_links_and_dirs_are_skipped(tmp_path):
    target = tmp_path / "agent"
    target.mkdir()
    link = _file("memory/link")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc/passwd"
    folder = _file("memory")
    folder.type = tarfile.DIRTYPE
    assert _safe_member_path(target, link) is None
    assert _safe_member_path(target, folder) is None
