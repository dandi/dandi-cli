"""Independent responses to conflicting IDs and insufficient evidence."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from click.testing import CliRunner
from pynwb.file import Subject
import pytest

from ..cli.cmd_organize import organize
from ..organize import create_unique_filenames_from_metadata, get_existing_labels
from ..pynwb_utils import make_nwb_file
from ..support.identity import IdentityError

pytestmark = pytest.mark.usefixtures("unavailable_manifest")


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "conflict,unverified",
    [("error", "error"), ("warn", "error"), ("error", "warn"), ("warn", "warn")],
)
def test_independent_identity_checks(
    tmp_path: Path, conflict: str, unverified: str, caplog: pytest.LogCaptureFixture
) -> None:
    folder = tmp_path / "sub-M+1"
    folder.mkdir()
    unavailable = folder / "first.nwb"
    different = folder / "second.nwb"
    unavailable.touch()
    different.touch()
    rows = {unavailable: {}, different: {"subject_id": "M-1"}}

    def plan() -> list[dict]:
        return create_unique_filenames_from_metadata(
            [dict(path="new.nwb", subject_id="M_1", session_id="2")],
            existing_labels=get_existing_labels(tmp_path),
            lookup=rows.__getitem__,
            identity_checks=(
                ("ambiguous", "conflict", conflict),
                ("ambiguous", "unverified", unverified),
            ),
        )

    if conflict == unverified == "warn":
        assert plan()[0]["dandi_filename"] == "sub-M+1.nwb"
    else:
        with pytest.raises(IdentityError) as exc:
            plan()
        assert exc.value.context == "ambiguous"
        assert exc.value.field == "subject_id"
        if conflict == "error":
            assert exc.value.finding == "conflict"
            assert exc.value.path == different
            assert "'M-1'" in str(exc.value) and "'M_1'" in str(exc.value)
        else:
            assert exc.value.finding == "unverified"
            assert exc.value.path == unavailable
            assert "Restore" in str(exc.value)
    assert (str(unavailable) in caplog.text) == (unverified == "warn")
    assert (str(different) in caplog.text) == (conflict == "warn")


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "draft_id,prior_id,context",
    [
        ("M-1", "M_1", "archive"),
        ("M_1", "M-1", "ambiguous"),
    ],
)
def test_one_matching_source_cannot_hide_a_conflict(
    tmp_path: Path, draft_id: str, prior_id: str, context: str
) -> None:
    folder = tmp_path / "sub-M+1"
    folder.mkdir()
    earlier = folder / "earlier.nwb"
    earlier.touch()
    with pytest.raises(IdentityError) as exc:
        create_unique_filenames_from_metadata(
            [dict(path="new.nwb", subject_id="M_1", session_id="2")],
            existing_labels=get_existing_labels(tmp_path),
            lookup=lambda path: {"subject_id": prior_id},
            draft_ids={earlier: {"subject_id": draft_id}},
            identity_checks=(("plain", "conflict", "warn"),),
        )
    assert exc.value.finding == "conflict"
    assert exc.value.context == context
    assert str(earlier) in str(exc.value)


@pytest.mark.ai_generated
def test_warning_does_not_enable_lookup_or_disable_other_checks(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = tmp_path / "dataset"
    folder = root / "sub-M+1"
    folder.mkdir(parents=True)
    (root / "dandiset.yaml").write_text("identifier: DANDI:000001\n")
    path = folder / "prior.nwb"
    path.touch()
    incoming = tmp_path / "new.nwb"
    make_nwb_file(incoming, subject=Subject(subject_id="M_1"), **simple1_nwb_metadata)
    monkeypatch.setattr(
        "requests.get", lambda *a, **kw: pytest.fail("Unexpected request")
    )
    args = [
        "-f",
        "copy",
        "-d",
        str(root),
        "--identity-check",
        "ambiguous",
        "unverified",
        "warn",
    ]
    result = CliRunner().invoke(organize, [*args, str(incoming)])
    assert result.exit_code == 1
    assert "[ambiguous inventory]" in result.output + str(result.exception)
    args += ["--identity-check", "ambiguous", "inventory", "warn"]
    result = CliRunner().invoke(organize, [*args, str(incoming)])
    assert result.exit_code == 0, (result.exception, result.output)
    assert "[ambiguous unverified]" in caplog.text
    assert "not checked" in caplog.text
    assert str(path) in caplog.text
    make_nwb_file(path, subject=Subject(subject_id="M-1"), **simple1_nwb_metadata)
    result = CliRunner().invoke(organize, [*args, str(incoming)])
    assert result.exit_code == 1
    assert "[ambiguous conflict]" in result.output + str(result.exception)


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "earlier,finding",
    [
        ("X", None),
        ("Y", "conflict"),
        (None, "unverified"),
        (["X", "Y"], "unverified"),
        (" ", "unverified"),
    ],
)
def test_plain_subject_scope(tmp_path: Path, earlier: Any, finding: str | None) -> None:
    for folder in ("sub-X", "sub-other"):
        (tmp_path / folder).mkdir()
    first = tmp_path / "sub-X/sub-X_ses-1.nwb"
    other = tmp_path / "sub-X/sub-X_ses-2.nwb"
    unrelated = tmp_path / "sub-other/ignore.nwb"
    for path in (first, other, unrelated):
        path.touch()
    calls = []

    def lookup(path: Path) -> dict:
        calls.append(path)
        return {"subject_id": "X" if path == first else earlier}

    def plan() -> list[dict]:
        return create_unique_filenames_from_metadata(
            [dict(path=f"{n}.nwb", subject_id="X", session_id=str(n)) for n in (3, 4)],
            existing_labels=get_existing_labels(tmp_path),
            lookup=lookup,
        )

    if finding:
        with pytest.raises(IdentityError) as exc:
            plan()
        assert exc.value.finding == finding
        assert exc.value.path == other
        assert exc.value.context == "plain"
    else:
        assert [row["subject_id"] for row in plan()] == ["X", "X"]
    assert calls == [first, other]


@pytest.mark.ai_generated
@pytest.mark.parametrize("label,subject", [("X", "X"), ("X-Y", "X_Y")])
def test_filename_cannot_put_recording_in_another_folder(
    tmp_path: Path, label: str, subject: str
) -> None:
    other = tmp_path / "sub-other"
    other.mkdir()
    path = other / f"sub-{label}_ses-1.nwb"
    path.touch()
    labels = get_existing_labels(tmp_path)
    assert labels["sub", None] == {"other": {path}}
    assert labels["ses", "other"] == {"1": {path}}
    (row,) = create_unique_filenames_from_metadata(
        [dict(path="new.nwb", subject_id=subject, session_id="2")],
        existing_labels=labels,
        lookup=lambda p: pytest.fail(f"Unrelated recording {p}"),
    )
    assert row["subject_id"] == subject.replace("_", "+")
