"""Path coverage is independent of the IDs available for visible recordings."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock

from click.testing import CliRunner, Result
from pynwb.file import Subject
import pytest
import requests

from ..cli.cmd_organize import organize
from ..pynwb_utils import make_nwb_file
from ..support.git_inventory import GitInventory

pytestmark = pytest.mark.usefixtures("unavailable_manifest")


IDENTIFIED = "identifier: DANDI:000001\n"
WARN = ["--identity-check", "ambiguous", "inventory", "warn"]


def add(
    root: Path,
    metadata: dict[str, Any],
    *options: str,
    subject: str = "X_Y",
    session: str = "2",
    mode: str = "copy",
) -> Result:
    source = root.parent / "incoming.nwb"
    make_nwb_file(
        source,
        subject=Subject(subject_id=subject),
        **dict[str, Any](metadata, session_id=session),
    )
    return CliRunner().invoke(
        organize,
        [
            "-d",
            str(root),
            "-f",
            mode,
            "--required-field=session_id",
            *options,
            str(source),
        ],
    )


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "case",
    [
        "absent",
        "empty",
        "identified",
        "stub",
        "partial",
        "zero",
        "old",
        "missing-index",
    ],
)
def test_inventory_before_writes(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    root = tmp_path / "dataset"
    if case != "absent":
        root.mkdir()
    fresh = case in {"absent", "empty"}
    if case == "partial":
        (root / "sub-other").mkdir()
    elif case == "missing-index":
        (root / ".git").mkdir()
    elif not fresh:
        md = "{}\n" if case == "stub" else IDENTIFIED
        if case == "zero":
            md += "assetsSummary: {numberOfFiles: 0}\n"
        (root / "dandiset.yaml").write_text(md)
    if case == "old":
        (root / ".dandi").mkdir()
        (root / ".dandi/assets.json").write_text("[]")
        (root / ".dandi/assets-state.json").write_text('{"timestamp":"2020-01-01"}')
    monkeypatch.setattr(
        "requests.get", lambda *a, **kw: pytest.fail("Unexpected request")
    )
    if not fresh:
        monkeypatch.setattr(
            "dandi.organize.detect_link_type",
            lambda *a: pytest.fail("Probed destination before rejecting inventory"),
        )
    result = add(root, simple1_nwb_metadata, mode="auto")
    if fresh:
        assert result.exit_code == 0, (result.output, result.exception)
        assert (root / "sub-X+Y/sub-X+Y_ses-2.nwb").is_file()
    else:
        message = result.output + str(result.exception)
        assert result.exit_code == 1 and "[ambiguous inventory]" in message
        assert "--allow-archive-lookup" in message
        assert "sub-x+y" in message.lower()
        assert not list(root.rglob("*.nwb"))
        assert (tmp_path / "incoming.nwb").is_file()


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "field", ["session_id", "tissue_sample_id", "slice_id", "cell_id"]
)
def test_secondary_id_needs_a_complete_inventory(tmp_path: Path, field: str) -> None:
    from ..organize import _check_inventory, get_existing_labels
    from ..support.identity import IdentityChecks, IdentityError

    (tmp_path / "dandiset.yaml").write_text(IDENTIFIED)
    checks = IdentityChecks((), None)
    _check_inventory(
        tmp_path,
        [{"subject_id": "X", field: "D_1"}],
        get_existing_labels(tmp_path),
        checks,
    )
    with pytest.raises(IdentityError) as exc:
        checks.finish()
    assert exc.value.context == "ambiguous" and exc.value.finding == "inventory"


@pytest.mark.ai_generated
def test_plain_inventory_is_independent(
    tmp_path: Path, simple1_nwb_metadata: dict[str, Any]
) -> None:
    root = tmp_path / "dataset"
    root.mkdir()
    (root / "dandiset.yaml").write_text(IDENTIFIED)
    result = add(
        root,
        simple1_nwb_metadata,
        "--identity-check",
        "plain",
        "inventory",
        "error",
        subject="X",
    )
    assert result.exit_code == 1 and "[plain inventory]" in result.output + str(
        result.exception
    )
    assert not list(root.rglob("*.nwb"))
    assert add(root, simple1_nwb_metadata, subject="X").exit_code == 0


@pytest.mark.ai_generated
@pytest.mark.parametrize("earlier", [None, "X-Y", "X_Y"])
def test_inventory_warning_still_checks_ids(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    earlier: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = tmp_path / "dataset"
    folder = root / "sub-X+Y"
    folder.mkdir(parents=True)
    prior = folder / "sub-X+Y_ses-1.nwb"
    if earlier:
        make_nwb_file(
            prior, subject=Subject(subject_id=earlier), **simple1_nwb_metadata
        )
    else:
        prior.touch()
    result = add(root, simple1_nwb_metadata)
    message = result.output + str(result.exception)
    assert result.exit_code == 1 and "[ambiguous inventory]" in message
    assert list(folder.iterdir()) == [prior]
    result = add(root, simple1_nwb_metadata, *WARN)
    assert "[ambiguous inventory]" in caplog.text
    if earlier == "X_Y":
        assert result.exit_code == 0, (result.output, result.exception)
    else:
        problem = "conflict" if earlier else "unverified"
        assert result.exit_code == 1
        assert f"[ambiguous {problem}]" in result.output + str(result.exception)
        assert list(folder.iterdir()) == [prior]


@pytest.mark.ai_generated
@pytest.mark.parametrize("registered", [True, False])
def test_known_local_snapshot_suffices_offline(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    registered: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "dataset"
    root.mkdir()
    (root / "dandiset.yaml").write_text(IDENTIFIED if registered else "{}")
    monkeypatch.setattr(
        "dandi.organize.git_inventory", lambda root: GitInventory(set(), True)
    )
    monkeypatch.setattr(
        "requests.get", lambda *a, **kw: pytest.fail("Unexpected request")
    )
    if registered:
        (root / ".dandi").mkdir()
        (root / ".dandi/assets-state.json").write_text('{"timestamp":"2020-01-01"}')
    result = add(root, simple1_nwb_metadata)
    assert result.exit_code == 0, (result.output, result.exception)
    assert (root / "sub-X+Y/sub-X+Y_ses-2.nwb").is_file()


@pytest.mark.ai_generated
@pytest.mark.parametrize("failure", ["timeout", "truncated", "empty", "conflict"])
def test_archive_inventory(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    failure: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = tmp_path / "dataset"
    root.mkdir()
    (root / "dandiset.yaml").write_text(IDENTIFIED)
    relative = "sub-X+Y/sub-X+Y_ses-1.nwb"
    md = dict(
        path=relative, wasAttributedTo=[dict(schemaKey="Participant", identifier="X-Y")]
    )
    rows = [dict(path=relative, metadata=md)] if failure == "conflict" else []
    response = Mock(status_code=200)
    response.json.return_value = dict(
        next=None, count=int(failure != "empty"), results=rows
    )
    get = Mock(return_value=response)
    if failure == "timeout":
        get.side_effect = requests.Timeout()
    monkeypatch.setattr(requests, "get", get)
    result = add(root, simple1_nwb_metadata, "--archive-lookup")
    get.assert_called_once()
    if failure == "empty":
        assert result.exit_code == 0
        return
    assert not list(root.rglob("*.nwb"))
    message = result.output + str(result.exception)
    assert result.exit_code == 1
    category = "conflict" if failure == "conflict" else "inventory"
    assert f"[archive {category}]" in message
    result = add(
        root,
        simple1_nwb_metadata,
        "--archive-lookup",
        "--identity-check",
        "archive",
        "inventory",
        "warn",
    )
    assert result.exit_code == int(failure == "conflict")
    if failure != "conflict":
        assert "[archive inventory]" in caplog.text


@pytest.mark.ai_generated
def test_partial_listing_keeps_known_conflicts(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from ..support.organize import DraftInventoryError

    root = tmp_path / "dataset"
    root.mkdir()
    (root / "dandiset.yaml").write_text(IDENTIFIED)
    relative = "sub-X+Y/sub-X+Y_ses-1.nwb"

    def interrupted(identifier: str, label: str) -> Iterator[tuple[str, dict]]:
        yield relative, dict(
            path=relative,
            wasAttributedTo=[dict(schemaKey="Participant", identifier="X-Y")],
        )
        raise DraftInventoryError("Timeout on page 2")

    monkeypatch.setattr("dandi.organize.draft_recordings", interrupted)
    result = add(
        root,
        simple1_nwb_metadata,
        "--archive-lookup",
        "--identity-check",
        "archive",
        "inventory",
        "warn",
    )
    assert result.exit_code == 1
    assert "[archive inventory]" in caplog.text
    assert "[archive conflict]" in result.output + str(result.exception)
    assert not list(root.rglob("*.nwb"))


@pytest.mark.ai_generated
@pytest.mark.parametrize("visible", [False, True])
def test_missing_tracked_path_stays_reserved(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    visible: bool,
) -> None:
    root = tmp_path / "dataset"
    folder = root / "sub-X+Y"
    folder.mkdir(parents=True)
    (root / "dandiset.yaml").write_text(IDENTIFIED)
    relative = "sub-X+Y/sub-X+Y_ses-2.nwb"
    monkeypatch.setattr(
        "dandi.organize.git_inventory", lambda root: GitInventory({relative}, True)
    )
    monkeypatch.setattr(
        "requests.get", lambda *a, **kw: pytest.fail("Unexpected request")
    )
    if visible:
        make_nwb_file(
            folder / "sub-X+Y_ses-1.nwb",
            subject=Subject(subject_id="X-Y"),
            **simple1_nwb_metadata,
        )
        result = add(root, simple1_nwb_metadata, "--archive-lookup")
        message = result.output + str(result.exception)
        assert "[ambiguous inventory]" in message
        assert "[ambiguous conflict]" in message
        assert "[ambiguous unverified]" in message
    else:
        result = add(
            root,
            simple1_nwb_metadata,
            *WARN,
            "--identity-check",
            "ambiguous",
            "unverified",
            "warn",
        )
        assert "already tracked by Git" in result.output + str(result.exception)
    assert result.exit_code == 1
    assert not (root / relative).exists()
