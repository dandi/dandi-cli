"""Start a local recording inventory before the first upload or registration."""

from __future__ import annotations

from pathlib import Path
import shutil
from typing import Any

from click.testing import CliRunner, Result
from pynwb.file import Subject
import pytest
import responses

from .test_manifest import URL
from .test_organize_inventory import IDENTIFIED, add
from .test_organize_manifest import FORCE, PRIOR, TARGET, message
from ..cli.cmd_organize import organize
from ..exceptions import OrganizeImpossibleError
from ..pynwb_utils import make_nwb_file
from ..support import manifest
from ..support.git_inventory import GitInventory
from ..support.inventory import find_organize_root

pytestmark = pytest.mark.ai_generated
INIT = "--init-inventory"


def initialize(root: Path, *options: str) -> Result:
    return CliRunner().invoke(organize, [INIT, "-d", str(root), *options])


@pytest.mark.parametrize(
    "standalone, metadata",
    [(True, None), (False, None), (True, ""), (False, "{}"), (True, "name: Study")],
)
def test_new_inventory_survives_separate_additions(
    tmp_path: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
    standalone: bool,
    metadata: str | None,
) -> None:
    root = tmp_path / "dataset"
    if metadata is not None or not standalone:
        root.mkdir()
    if metadata is not None:
        (root / "dandiset.yaml").write_text(metadata)
    if standalone:
        result = initialize(root)
        assert result.exit_code == 0, message(result)
        assert initialize(root).exit_code != 0
    options = [] if standalone else [INIT]
    result = add(root, simple1_nwb_metadata, *options, session="1")
    assert result.exit_code == 0, message(result)
    result = add(root, simple1_nwb_metadata)
    assert result.exit_code == 0, message(result)
    assert (root / PRIOR).is_file() and (root / TARGET).is_file()
    if metadata is not None:
        assert (root / "dandiset.yaml").read_text() == metadata
    assert not manifest_server.calls


@pytest.mark.parametrize("case", ["registered", "damaged", "partial", "file", "live"])
def test_refuse_unsafe_initialization(
    tmp_path: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
    case: str,
) -> None:
    root = tmp_path / "dataset"
    root.mkdir()
    if case in ("registered", "damaged"):
        (root / "dandiset.yaml").write_text(IDENTIFIED if case == "registered" else "[")
    elif case == "partial":
        (root / "sub-other").mkdir()
    elif case == "file":
        (root / PRIOR).parent.mkdir()
        (root / PRIOR).symlink_to("missing-content")
    options = [FORCE] if case == "live" else []
    result = add(root, simple1_nwb_metadata, INIT, *options)
    assert result.exit_code == 1 or (
        case == "live" and result.exit_code == 2 and FORCE in message(result)
    ), message(result)
    assert not (root / TARGET).exists()
    assert not manifest_server.calls


def test_dry_run_leaves_no_inventory(
    tmp_path: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
) -> None:
    root = tmp_path / "dataset"
    root.mkdir()
    (root / "dandiset.yaml").write_text("{}")
    result = add(root, simple1_nwb_metadata, INIT, mode="dry")
    assert result.exit_code == 0, message(result)
    result = add(root, simple1_nwb_metadata)
    assert result.exit_code != 0 and "[ambiguous inventory]" in message(result)
    assert not (root / TARGET).exists()
    assert not manifest_server.calls


@pytest.mark.parametrize("register", [False, True])
def test_missing_recording_survives_registration(
    tmp_path: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
    register: bool,
) -> None:
    root = tmp_path / "dataset"
    result = add(root, simple1_nwb_metadata, INIT, session="1")
    assert result.exit_code == 0, message(result)
    (root / PRIOR).unlink()
    (root / PRIOR).parent.rmdir()
    assert initialize(root).exit_code != 0
    assert not manifest_server.calls

    if register:
        # Registration adds an archive to check. Its inventory cannot account
        # for an unpublished recording that disappeared before registration.
        (root / "dandiset.yaml").write_text(IDENTIFIED)
        manifest_server.get(URL, status=503)
        result = add(root, simple1_nwb_metadata, subject="U_V")
        assert result.exit_code != 0 and "[ambiguous inventory]" in message(result)
        assert not (root / "sub-U+V").exists()
        manifest_server.replace(responses.GET, URL, json=[])
        result = add(root, simple1_nwb_metadata, subject="U_V")
        assert result.exit_code == 0, message(result)

    result = add(root, simple1_nwb_metadata)
    assert result.exit_code != 0 and "[ambiguous inventory]" in message(result)
    assert PRIOR in message(result) and not (root / TARGET).exists()
    result = add(root, simple1_nwb_metadata, "--acknowledge-removal", PRIOR)
    assert result.exit_code == 0, message(result)
    assert (root / TARGET).is_file()
    if not register:
        assert not manifest_server.calls


@pytest.mark.parametrize(
    "case", ["missing-marker", "other-archive", "restricted", "git"]
)
def test_unpublished_paths_survive_changes_to_the_project(
    tmp_path: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    root = tmp_path / "dataset"
    assert add(root, simple1_nwb_metadata, INIT, session="1").exit_code == 0
    if case == "git":
        with monkeypatch.context() as patch:
            patch.setattr(
                "dandi.organize.git_inventory", lambda _: GitInventory({PRIOR}, True)
            )
            assert add(root, simple1_nwb_metadata, subject="Y_Z").exit_code == 0
    else:
        extra = "embargoed: true" if case == "restricted" else ""
        (root / "dandiset.yaml").write_text(IDENTIFIED + extra)
        if case == "missing-marker":
            (root / ".dandi/organize-id").unlink()
        else:
            monkeypatch.setattr(
                "dandi.organize.git_inventory", lambda _: GitInventory(set(), True)
            )
            if case == "other-archive":
                monkeypatch.setenv("DANDI_INSTANCE", "dandi-sandbox")

    (root / PRIOR).unlink()
    (root / PRIOR).parent.rmdir()
    result = add(root, simple1_nwb_metadata)
    expected = "organize-id" if case == "missing-marker" else PRIOR
    assert result.exit_code == 1 and expected in message(result)
    assert not (root / TARGET).exists() and not manifest_server.calls


def test_copy_cannot_inherit_an_initialized_inventory(
    tmp_path: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
) -> None:
    root = tmp_path / "original"
    assert add(root, simple1_nwb_metadata, INIT, session="1").exit_code == 0
    copy = tmp_path / "copy"
    shutil.copytree(root / ".dandi", copy / ".dandi")
    result = add(copy, simple1_nwb_metadata)
    assert "[ambiguous inventory]" in message(result)
    assert not (copy / TARGET).exists()
    renamed = root.rename(tmp_path / "renamed")
    result = add(renamed, simple1_nwb_metadata)
    assert result.exit_code == 0, message(result)
    assert not manifest_server.calls


@pytest.mark.parametrize(
    "metadata",
    [
        "identifier: bad",
        "dandiset: {identifier: '000001'}",
        "assetsSummary: {numberOfFiles: 0}",
        "version: draft",
    ],
)
def test_incomplete_archive_metadata_is_not_a_new_project(
    tmp_path: Path, metadata: str
) -> None:
    (tmp_path / "dandiset.yaml").write_text(metadata)
    result = initialize(tmp_path)
    assert result.exit_code == 1 and INIT in message(result)
    assert not (tmp_path / ".dandi").exists()


@pytest.mark.parametrize("registered_parent", [False, True])
def test_init_from_empty_current_directory(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    manifest_server: responses.RequestsMock,
    registered_parent: bool,
) -> None:
    if registered_parent:
        (tmp_path / "dandiset.yaml").write_text(IDENTIFIED)
    root = tmp_path / "new"
    root.mkdir()
    monkeypatch.chdir(root)
    runner = CliRunner()
    result = runner.invoke(organize, [INIT])
    assert result.exit_code == 0, message(result)
    assert add(root, simple1_nwb_metadata, session="1").exit_code == 0
    result = runner.invoke(
        organize,
        ["--required-field=session_id", "-f", "copy", str(tmp_path / "incoming.nwb")],
    )
    assert "occupied" in message(result)
    assert not (tmp_path / PRIOR).exists()
    assert not manifest_server.calls


@pytest.mark.parametrize(
    "case,options",
    [
        ("marker", []),
        ("directory", ["--allow-archive-lookup"]),
        ("renamed", [FORCE]),
        ("warning", ["--identity-check", "ambiguous", "inventory", "warn"]),
    ],
)
def test_lost_marker_prevents_fallback_to_parent(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    manifest_server: responses.RequestsMock,
    case: str,
    options: list[str],
) -> None:
    parent = tmp_path / "registered"
    child = parent / "study"
    assert initialize(child).exit_code == 0
    (parent / "dandiset.yaml").write_text(IDENTIFIED)
    (child / ".dandi/organize-id").unlink()
    if case == "directory":
        (child / ".dandi").rmdir()
    if case == "renamed":
        child = child.rename(parent / "renamed")
    cwd = child if case == "marker" else child / "inputs"
    cwd.mkdir(exist_ok=True)
    monkeypatch.chdir(cwd)

    source = tmp_path / "source.nwb"
    make_nwb_file(
        source,
        subject=Subject(subject_id="X_Y"),
        **dict[str, Any](simple1_nwb_metadata, session_id="2"),
    )
    args = ["--required-field=session_id", "-f", "copy", str(source)]
    runner = CliRunner()
    manifest_server.get(URL, json=[])
    result = runner.invoke(organize, [*options, *args])
    assert not manifest_server.calls
    assert result.exit_code == 1, message(result)
    assert str(child / ".dandi/organize-id") in message(result)
    assert "--dandiset-path" in message(result)
    assert not (parent / TARGET).exists() and not (child / TARGET).exists()

    # An explicit destination still gets its own inventory checks.
    result = runner.invoke(organize, ["-d", str(child), *args])
    assert result.exit_code == 1 and "[ambiguous inventory]" in message(result)
    assert not manifest_server.calls
    result = runner.invoke(organize, ["-d", str(parent), *args])
    assert result.exit_code == 0, message(result)
    assert (parent / TARGET).is_file() and not (child / TARGET).exists()
    assert len(manifest_server.calls) == 1


def test_ordinary_subdirectory_finds_registered_parent(
    tmp_path: Path, manifest_server: responses.RequestsMock
) -> None:
    (tmp_path / "dandiset.yaml").write_text(IDENTIFIED)
    inputs = tmp_path / "study" / "inputs"
    inputs.mkdir(parents=True)
    assert find_organize_root(inputs) == tmp_path
    assert not manifest.cache_dir().exists()
    assert not manifest_server.calls


def test_unreadable_inventory_cannot_redirect_to_parent(
    tmp_path: Path,
    manifest_server: responses.RequestsMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "dandiset.yaml").write_text(IDENTIFIED)
    child = tmp_path / "study"
    assert initialize(child).exit_code == 0
    (child / ".dandi/organize-id").unlink()
    inventory = next(manifest.cache_dir().glob("project-*.json"))
    original = Path.lstat

    def deny_inventory(path: Path) -> Any:
        if path == inventory:
            raise PermissionError(path)
        return original(path)

    monkeypatch.setattr(Path, "lstat", deny_inventory)
    with pytest.raises(OrganizeImpossibleError, match="--dandiset-path"):
        find_organize_root(child)
    assert not manifest_server.calls


@pytest.mark.parametrize("case", ["missing", "damaged", "other-marker"])
def test_lost_local_evidence_stops_placement(
    tmp_path: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
    case: str,
) -> None:
    root = tmp_path / "new"
    assert initialize(root).exit_code == 0
    inventory = next(manifest.cache_dir().glob("project-*.json"))
    if case == "missing":
        inventory.unlink()
    elif case == "damaged":
        inventory.write_bytes(b"broken")
    else:
        (root / ".dandi/organize-id").write_text("a" * 32)
    result = add(root, simple1_nwb_metadata)
    assert result.exit_code == 1 and "[ambiguous inventory]" in message(result)
    assert not (root / TARGET).exists()
    assert not manifest_server.calls
