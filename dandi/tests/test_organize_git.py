"""Organizing into a checkout with paths missing from the working tree."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

from click.testing import CliRunner, Result
from pynwb.file import Subject
import pytest

from ..cli.cmd_organize import organize
from ..consts import dandiset_metadata_file
from ..exceptions import OrganizeImpossibleError
from ..pynwb_utils import make_nwb_file
from ..support import manifest
from ..support.git_inventory import git_inventory, tracked_nwb_paths

pytestmark = pytest.mark.usefixtures("unavailable_manifest")


def _git(root: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    subprocess.run(["git", *args], cwd=root, env=env, check=True)


@pytest.mark.ai_generated
@pytest.mark.skipif(shutil.which("git") is None, reason="Requires Git")
@pytest.mark.parametrize("case", ["sparse", "deleted", "unrelated"])
def test_missing_tracked_recording(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    root = tmp_path / "dataset"
    root.mkdir()
    # Exercise both a .git directory and a .git file.
    separate = (
        ["--separate-git-dir", str(tmp_path / "gitdir")] if case == "deleted" else []
    )
    _git(root, "init", "--quiet", "--template=", *separate)
    (root / dandiset_metadata_file).write_text("identifier: DANDI:000001\n")
    subject = "other" if case == "unrelated" else "A-B"
    prior = f"sub-{subject}/sub-{subject}_ses-day 1.nwb"
    for name in (prior, "sub-A-B/nested/ignored.nwb", "sub-A-B/notes.txt"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    _git(root, "add", "--", ".")
    if case == "sparse":
        _git(root, "update-index", "--skip-worktree", "--", prior)
    shutil.rmtree(root / "sub-A-B")
    (root / prior).unlink(missing_ok=True)
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "unrelated-index"))
    assert list(tracked_nwb_paths(root)) == [prior]

    incoming = tmp_path / "incoming.nwb"
    make_nwb_file(incoming, subject=Subject(subject_id="A_B"), **simple1_nwb_metadata)
    monkeypatch.setattr(
        "requests.get", lambda *a, **kw: pytest.fail("Unexpected archive lookup")
    )
    flags = ["--archive-lookup"] if case == "deleted" else []
    if case == "unrelated":
        flags.extend(["--identity-check", "ambiguous", "inventory", "warn"])
    result = CliRunner().invoke(
        organize, ["-f", "copy", "-d", str(root), *flags, str(incoming)]
    )
    if case == "unrelated":
        assert result.exit_code == 0, (result.output, result.exception)
        assert (root / "sub-A+B/sub-A+B.nwb").is_file()
    else:
        assert result.exit_code != 0
        assert "missing from this checkout" in result.output + str(result.exception)
        assert not list(root.glob("sub-*/*.nwb"))


@pytest.mark.ai_generated
@pytest.mark.skipif(shutil.which("git") is None, reason="Requires Git")
def test_unstaging_does_not_forget_an_unpublished_recording(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "dataset"
    root.mkdir()
    _git(root, "init", "--quiet", "--template=")
    (root / dandiset_metadata_file).write_text("identifier: DANDI:000001\n")
    monkeypatch.setattr(
        manifest, "load_manifest", lambda *a, **kw: manifest.Manifest({}, "0" * 64)
    )

    def add(subject: str) -> Result:
        source = tmp_path / f"{subject}.nwb"
        make_nwb_file(
            source, subject=Subject(subject_id=subject), **simple1_nwb_metadata
        )
        return CliRunner().invoke(
            organize, ["-f", "copy", "-d", str(root), str(source)]
        )

    assert add("A-B").exit_code == 0
    prior = "sub-A+B/sub-A+B.nwb"
    _git(root, "add", "--", prior)
    assert git_inventory(root).staged == {prior}
    # Organizing a different subject refreshes the inventory while the first
    # recording is staged. It is still missing from the archive and HEAD.
    assert add("other").exit_code == 0
    _git(root, "rm", "--cached", "--", prior)
    (root / prior).unlink()
    (root / prior).parent.rmdir()
    assert not git_inventory(root).paths

    result = add("A_B")
    message = result.output + str(result.exception)
    assert result.exit_code == 1 and "[ambiguous inventory]" in message
    assert prior in message and "unpublished" in message
    assert not (root / prior).parent.exists()


@pytest.mark.ai_generated
def test_git_optional(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    assert not list(tracked_nwb_paths(tmp_path))
    assert "Cannot check Git" not in caplog.text
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/index").touch()
    with pytest.raises(OrganizeImpossibleError, match="Cannot check Git.*git ls-files"):
        list(tracked_nwb_paths(tmp_path))


@pytest.mark.ai_generated
def test_unreadable_index_stops_before_archive_or_move(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "dataset"
    (root / ".git").mkdir(parents=True)
    (root / ".git/index").write_bytes(b"corrupt")
    (root / dandiset_metadata_file).write_text("identifier: DANDI:000001\n")
    incoming = tmp_path / "input.nwb"
    make_nwb_file(incoming, subject=Subject(subject_id="A_B"), **simple1_nwb_metadata)
    monkeypatch.setattr(
        "requests.get", lambda *a, **kw: pytest.fail("Unexpected request")
    )
    result = CliRunner().invoke(
        organize, ["-f", "move", "--archive-lookup", "-d", str(root), str(incoming)]
    )
    assert result.exit_code == 1
    assert "Cannot check Git" in result.output + str(result.exception)
    assert incoming.is_file()
    assert not list(root.rglob("*.nwb"))
