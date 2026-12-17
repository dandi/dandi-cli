"""Acknowledge individual local deletions without discarding other evidence."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
import responses

from .test_manifest import URL
from .test_organize_inventory import IDENTIFIED, WARN, add
from .test_organize_manifest import PRIOR, TARGET, asset, message
from ..exceptions import OrganizeImpossibleError
from ..support import manifest
from ..support.git_inventory import GitInventory

pytestmark = pytest.mark.ai_generated

ACK = "--acknowledge-removal"


@pytest.fixture
def checkout(
    tmp_path: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
) -> Path:
    manifest_server.get(URL, json=[])
    root = tmp_path / "dataset"
    root.mkdir()
    (root / "dandiset.yaml").write_text(IDENTIFIED)
    result = add(root, simple1_nwb_metadata, session="1")
    assert result.exit_code == 0, message(result)
    assert (root / PRIOR).is_file()
    return root


def test_each_missing_recording_requires_its_own_acknowledgment(
    checkout: Path, simple1_nwb_metadata: dict[str, Any]
) -> None:
    result = add(checkout, simple1_nwb_metadata)
    assert result.exit_code == 0, message(result)
    for path in (PRIOR, TARGET):
        (checkout / path).unlink()
    (checkout / PRIOR).parent.rmdir()

    result = add(checkout, simple1_nwb_metadata, ACK, PRIOR, session="3")
    assert result.exit_code != 0
    assert "[ambiguous inventory]" in message(result) and TARGET in message(result)
    assert f"{ACK} {TARGET}" in message(result)
    assert not list(checkout.rglob("*.nwb"))

    result = add(checkout, simple1_nwb_metadata, ACK, PRIOR, ACK, TARGET, session="3")
    assert result.exit_code == 0, message(result)
    result = add(checkout, simple1_nwb_metadata, session="4")
    assert result.exit_code == 0, message(result)
    assert len(list(checkout.rglob("*.nwb"))) == 2


def test_acknowledgment_preserves_other_recordings(
    checkout: Path, simple1_nwb_metadata: dict[str, Any]
) -> None:
    result = add(checkout, simple1_nwb_metadata)
    assert result.exit_code == 0, message(result)
    (checkout / PRIOR).unlink()
    result = add(checkout, simple1_nwb_metadata, ACK, PRIOR, session="3")
    assert result.exit_code == 0, message(result)
    (checkout / TARGET).unlink()
    result = add(checkout, simple1_nwb_metadata, session="4")
    assert result.exit_code != 0
    assert "[ambiguous inventory]" in message(result) and TARGET in message(result)
    assert PRIOR not in message(result)


def test_preview_does_not_register_untracked_files(
    checkout: Path, simple1_nwb_metadata: dict[str, Any]
) -> None:
    path = checkout / PRIOR
    extra = path.with_name("sub-X+Y_ses-1_ecephys.nwb")
    extra.write_bytes(path.read_bytes())
    result = add(checkout, simple1_nwb_metadata, mode="dry")
    assert result.exit_code == 0, message(result)
    extra.unlink()
    result = add(checkout, simple1_nwb_metadata)
    assert result.exit_code == 0, message(result)


def test_acknowledgment_requires_a_matching_addition(
    checkout: Path, simple1_nwb_metadata: dict[str, Any]
) -> None:
    (checkout / PRIOR).unlink()
    result = add(checkout, simple1_nwb_metadata, ACK, PRIOR, subject="U_V")
    assert result.exit_code == 1 and ACK in message(result)
    assert not (checkout / "sub-U+V").exists()
    result = add(checkout, simple1_nwb_metadata, ACK, PRIOR)
    assert result.exit_code == 0, message(result)


@pytest.mark.parametrize(
    "leftover", [None, "", ".DS_Store", "Thumbs.db", "desktop.ini", "notes.txt"]
)
def test_reused_path_is_still_in_the_inventory(
    checkout: Path, simple1_nwb_metadata: dict[str, Any], leftover: str | None
) -> None:
    (checkout / PRIOR).unlink()
    folder = (checkout / PRIOR).parent
    if leftover is None:
        folder.rmdir()
    elif leftover:
        (folder / leftover).touch()
    result = add(checkout, simple1_nwb_metadata, ACK, PRIOR, session="1")
    if leftover:
        assert (folder / leftover).exists()
    if leftover == "notes.txt":
        assert "[ambiguous unverified]" in message(result)
        assert "no direct NWB recordings" in message(result)
        return
    assert result.exit_code == 0, message(result)
    (checkout / PRIOR).unlink()
    result = add(checkout, simple1_nwb_metadata)
    assert result.exit_code != 0
    assert "[ambiguous inventory]" in message(result) and PRIOR in message(result)


@pytest.mark.parametrize("case", ["dry", "copy-error", "archive-conflict"])
def test_no_removal_without_successful_placement(
    checkout: Path,
    simple1_nwb_metadata: dict[str, Any],
    manifest_server: responses.RequestsMock,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    (checkout / PRIOR).unlink()
    (checkout / PRIOR).parent.rmdir()
    if case == "archive-conflict":
        manifest_server.replace(responses.GET, URL, json=[asset("X-Y")])
    elif case == "copy-error":
        copy = Mock(side_effect=OSError("copy failed"))
        monkeypatch.setattr("dandi.organize.copy_file", copy)

    mode = "dry" if case == "dry" else "copy"
    result = add(checkout, simple1_nwb_metadata, ACK, PRIOR, mode=mode)
    if case == "dry":
        assert result.exit_code == 0, message(result)
        assert PRIOR in result.output
    else:
        assert result.exit_code != 0
        if case == "archive-conflict":
            assert "[archive conflict]" in message(result) and PRIOR in message(result)
        else:
            copy.assert_called_once()
    assert not (checkout / TARGET).exists()

    result = add(checkout, simple1_nwb_metadata, session="3")
    assert result.exit_code != 0
    assert "[ambiguous inventory]" in message(result) and PRIOR in message(result)


@pytest.mark.parametrize(
    "case",
    [
        "unknown",
        "glob",
        "all",
        "traversal",
        "absolute",
        "backslash",
        "present",
        "dangling",
        "tracked",
        "staged",
        "git-error",
        "damaged",
    ],
)
def test_invalid_acknowledgment_is_fatal_even_when_warnings_are_enabled(
    checkout: Path,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    path = checkout / PRIOR
    if case != "present":
        path.unlink()
    if case == "dangling":
        path.symlink_to("missing.nwb")
    elif case in ("tracked", "staged"):
        staged = frozenset({PRIOR}) if case == "staged" else frozenset()
        snapshot = GitInventory({PRIOR}, True, staged=staged)
        monkeypatch.setattr("dandi.organize.git_inventory", lambda _: snapshot)
    elif case == "git-error":
        failure = Mock(side_effect=OrganizeImpossibleError("unreadable Git index"))
        monkeypatch.setattr("dandi.organize.git_inventory", failure)
    elif case == "damaged":
        record = next(manifest.cache_dir().glob("checkout*.json"))
        record.write_bytes(b"incomplete")
    value = {
        "unknown": "sub-X+Y/sub-X+Y_ses-99.nwb",
        "glob": "sub-X+Y/*.nwb",
        "all": "*",
        "traversal": f"sub-X+Y/../{PRIOR}",
        "absolute": str(path),
        "backslash": PRIOR.replace("/", "\\"),
    }.get(case, PRIOR)
    warn = [*WARN, "--identity-check", "ambiguous", "unverified", "warn"]
    result = add(checkout, simple1_nwb_metadata, *warn, ACK, value)
    assert result.exit_code != 0 and ACK in message(result)
    assert not (checkout / TARGET).exists()
    if case == "damaged":
        assert record.read_bytes() == b"incomplete"
    elif case == "git-error":
        assert "unreadable Git index" in message(result)
