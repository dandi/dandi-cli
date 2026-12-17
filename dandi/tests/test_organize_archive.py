"""Organization with partial destinations and an opt-in public draft inventory."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import Mock

from click.testing import CliRunner, Result
from pynwb.file import Subject
import pytest
import requests
from yarl import URL

from ..cli.cmd_organize import organize
from ..consts import dandiset_metadata_file
from ..exceptions import OrganizeImpossibleError
from ..metadata.util import extract_wasDerivedFrom
from ..pynwb_utils import make_nwb_file
from ..support.organize import draft_identity, draft_recordings

pytestmark = pytest.mark.usefixtures("unavailable_manifest")


API = "https://api.dandiarchive.org/api/dandisets/000001/versions/draft/assets/"


def _asset(path: str, subject: str = "A_B", session: str = "1") -> dict:
    return dict(
        path=path,
        metadata=dict(
            path=path,
            wasAttributedTo=[dict(schemaKey="Participant", identifier=subject)],
            wasGeneratedBy=[dict(schemaKey="Session", identifier=session)],
            digest={"dandi:sha2-256": "a" * 64},
        ),
    )


def _response(*rows: dict, more: str | None = None, count: int | None = None) -> Mock:
    response = Mock(status_code=200)
    response.json.return_value = dict(
        count=count if count is not None else len(rows), next=more, results=list(rows)
    )
    return response


@pytest.fixture
def draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    root = tmp_path / "dataset"
    root.mkdir()
    (root / dandiset_metadata_file).write_text("identifier: DANDI:000001\n")
    get = Mock(return_value=_response())
    monkeypatch.setattr(requests, "get", get)
    return get


def _add(
    root: Path,
    metadata: dict[str, Any],
    subject: str = "A_B",
    sessions: tuple[str, ...] = ("2",),
    archive: bool = True,
) -> Result:
    args = ["-J", "1", "-f", "copy", "-d", str(root), "--required-field=session_id"]
    if archive:
        args.append("--archive-lookup")
    for i, session in enumerate(sessions):
        new = root.parent / f"input{i}.nwb"
        make_nwb_file(
            new,
            subject=Subject(subject_id=subject),
            **dict[str, Any](metadata, session_id=session, identifier=str(i)),
        )
        args.append(str(new))
    return CliRunner().invoke(organize, args)


@pytest.mark.ai_generated
@pytest.mark.parametrize("folder", ["sub-A+B", "sub-A-B", "sub-A,B", "sub-A B"])
@pytest.mark.parametrize("conflict", [False, True])
def test_missing_subject_folder(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    draft: Mock,
    folder: str,
    conflict: bool,
) -> None:
    root = tmp_path / "dataset"
    draft.return_value = _response(
        _asset(f"{folder}/{folder}_ses-1.nwb", "A-B" if conflict else "A_B"),
        _asset(f"{folder}/{folder}_ses-0.nwb"),
    )
    result = _add(root, simple1_nwb_metadata)
    assert draft.call_count == 1
    assert caplog.text.count("missing recordings") == 1
    assert "Dandiset 000001" in caplog.text
    assert "up-to-date checkout" in caplog.text
    assert "Git-annex content can remain dropped" in caplog.text
    if conflict:
        assert result.exit_code == 1
        assert "subject_id" in result.output + str(result.exception)
        assert not list(root.glob("sub-*"))
    else:
        assert result.exit_code == 0, (result.output, result.exception)
        assert list(root.rglob("*.nwb")) == [root / folder / f"{folder}_ses-2.nwb"]


@pytest.mark.ai_generated
@pytest.mark.parametrize("conflict", [True, False])
def test_omitted_recording_in_readable_folder(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    draft: Mock,
    conflict: bool,
) -> None:
    root = tmp_path / "dataset"
    old = root / "sub-A+B/sub-A+B_ses-1.nwb"
    old.parent.mkdir()
    make_nwb_file(
        old,
        subject=Subject(subject_id="A_B"),
        **dict[str, Any](simple1_nwb_metadata, session_id="1"),
    )
    prior = old.read_bytes()
    draft.return_value = _response(
        _asset(old.relative_to(root).as_posix()),
        _asset("sub-A+B/sub-A+B_ses-4.nwb", "A-B" if conflict else "A_B"),
    )
    result = _add(root, simple1_nwb_metadata, sessions=("2", "3"))
    assert result.exit_code == int(conflict), (result.output, result.exception)
    assert draft.call_count == 1
    assert old.read_bytes() == prior
    assert len(list(root.rglob("*.nwb"))) == (1 if conflict else 3)


@pytest.mark.ai_generated
@pytest.mark.parametrize("case", ["unrelated", "target", "unknown", "alias", "case"])
def test_draft_scope(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    draft: Mock,
    case: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = tmp_path / "dataset"
    row = _asset("sub-A+B/sub-A+B_ses-1.nwb")
    if case == "target":
        row = _asset("sub-A+B/sub-A+B_ses-2.nwb")
    elif case == "unrelated":
        row = _asset("sub-AnotherB/sub-AnotherB_ses-2.nwb", "AnotherB")
    elif case == "unknown":
        row["metadata"]["wasAttributedTo"] = []
    elif case == "alias":
        (root / "sub-A-B").mkdir()
    elif case == "case":
        row = _asset("sub-a+b/sub-a+b_ses-1.nwb", "a_b")
    draft.return_value = _response(row)
    result = _add(root, simple1_nwb_metadata)
    if case == "unrelated":
        assert result.exit_code == 0, (result.output, result.exception)
        assert "missing recordings" not in caplog.text
    else:
        assert result.exit_code == 1
        assert not list(root.rglob("*.nwb"))
        problem = "differ only in case" if case == "case" else "draft"
        assert problem in result.output + str(result.exception)


@pytest.mark.ai_generated
@pytest.mark.parametrize("case", ["match", "late-conflict", "bad-digest", "bad-shape"])
def test_paged_dropped_links(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    draft: Mock,
    caplog: pytest.LogCaptureFixture,
    case: str,
) -> None:
    root = tmp_path / "dataset"
    (root / "sub-A-B").mkdir()
    key = "SHA256E-s10--" + "a" * 64 + ".nwb"
    rows = []
    for i in range(5):
        rel = f"sub-A-B/sub-A-B_ses-{i}.nwb"
        (root / rel).symlink_to(root / ".git/annex/objects/XX/YY" / key / key)
        rows.append(_asset(rel, "A-B" if i == 4 and case == "late-conflict" else "A_B"))
    if case == "bad-digest":
        rows[-1]["metadata"]["digest"]["dandi:sha2-256"] = "b" * 64
    elif case == "bad-shape":
        rows[-1]["metadata"]["digest"] = ["invalid"]
    next_url = str(
        URL(API).with_query(
            dict(
                glob="sub-a*b/*.nwb",
                page=2,
                metadata="true",
                order="path",
                page_size=1000,
            )
        )
    )
    last = _response(*rows[3:])
    last.json.return_value["count"] = None
    draft.side_effect = [_response(*rows[:3], more=next_url, count=5), last]
    result = _add(root, simple1_nwb_metadata, sessions=("5",))
    assert result.exit_code == int(case != "match"), (result.output, result.exception)
    if case != "match":
        assert "subject_id" in result.output + str(result.exception)
    assert "missing recordings" not in caplog.text
    assert draft.call_count == 2
    assert draft.call_args.kwargs["params"]["page"] == "2"
    assert len(list(root.rglob("*.nwb"))) == 5 + int(case == "match")
    assert all((root / r["path"]).is_symlink() for r in rows)


@pytest.mark.ai_generated
def test_weekly_addition_batches_prior_sessions(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    draft: Mock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = tmp_path / "dataset"
    (root / "sub-A+B").mkdir()
    rows = []
    for week in range(1, 53):
        digest = f"{week:064x}"
        key = f"SHA256E-s10--{digest}.nwb"
        path = f"sub-A+B/sub-A+B_ses-{week}.nwb"
        (root / path).symlink_to(root / ".git/annex/objects/XX/YY" / key / key)
        row = _asset(path, session=str(week))
        row["metadata"]["digest"]["dandi:sha2-256"] = digest
        rows.append(row)
    draft.return_value = _response(*rows)
    result = _add(root, simple1_nwb_metadata, sessions=("53",))
    assert result.exit_code == 0, (result.output, result.exception)
    assert (root / "sub-A+B/sub-A+B_ses-53.nwb").is_file()
    draft.assert_called_once()
    assert "missing recordings" not in caplog.text


@pytest.mark.ai_generated
def test_draft_session_under_plain_subject(
    tmp_path: Path, simple1_nwb_metadata: dict[str, Any], draft: Mock
) -> None:
    root = tmp_path / "dataset"
    draft.return_value = _response(
        _asset("sub-X/sub-X_ses-day-1_ecephys.nwb", "X", "day-1")
    )
    result = _add(root, simple1_nwb_metadata, subject="X", sessions=("day_1",))
    assert draft.call_args.kwargs["params"]["glob"] == "sub-x/*.nwb"
    assert result.exit_code == 1
    assert "session_id" in result.output + str(result.exception)
    assert not list(root.rglob("*.nwb"))


@pytest.mark.ai_generated
def test_draft_sample_ids() -> None:
    fields = dict(tissue_sample_id="A_B", slice_id="1_2", cell_id="cell-a")
    samples = extract_wasDerivedFrom(fields)
    assert samples
    chain = [sample.model_dump(mode="json") for sample in samples]
    assert draft_identity(dict(wasDerivedFrom=chain)) == fields
    assert draft_identity(dict(wasDerivedFrom=chain + chain)) == {}


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "case", ["redirect", "duplicate", "wrong-next", "truncated", "no-id", "malformed"]
)
def test_unverifiable_draft(
    tmp_path: Path, simple1_nwb_metadata: dict[str, Any], draft: Mock, case: str
) -> None:
    root = tmp_path / "dataset"
    row = _asset("sub-A+B/sub-A+B_ses-1.nwb")
    if case == "redirect":
        draft.return_value.status_code = 302
    elif case == "duplicate":
        draft.return_value = _response(row, row)
    elif case == "wrong-next":
        draft.return_value = _response(row, more="https://example.org/", count=2)
    elif case == "truncated":
        draft.return_value = _response(row, count=2)
    elif case == "no-id":
        (root / dandiset_metadata_file).write_text("{}\n")
    elif case == "malformed":
        row["metadata"]["path"] += ".different"
        draft.return_value = _response(row)
    result = _add(root, simple1_nwb_metadata)
    assert result.exit_code == 1
    assert draft.call_count == int(case != "no-id")
    assert not list(root.rglob("*.nwb"))
    assert ("dandiset.yaml" if case == "no-id" else "draft") in result.output + str(
        result.exception
    )


@pytest.mark.ai_generated
def test_avoid_unbounded_glob(draft: Mock) -> None:
    with pytest.raises(OrganizeImpossibleError, match="narrow"):
        list(draft_recordings("000001", "+++"))
    draft.assert_not_called()


@pytest.mark.ai_generated
@pytest.mark.parametrize("participant", ["X", "Y"])
def test_dropped_link_session_requires_participant(
    tmp_path: Path, simple1_nwb_metadata: dict[str, Any], draft: Mock, participant: str
) -> None:
    root = tmp_path / "dataset"
    (root / "sub-X").mkdir()
    key = "SHA256-s10--" + "a" * 64
    rel = "sub-X/sub-X_ses-day-1_ecephys.nwb"
    (root / rel).symlink_to(root / ".git/annex/objects/XX/YY" / key / key)
    draft.return_value = _response(_asset(rel, participant, "day_1"))
    result = _add(root, simple1_nwb_metadata, subject="X", sessions=("day_1",))
    assert result.exit_code == int(participant != "X"), (
        result.output,
        result.exception,
    )
    assert (root / "sub-X/sub-X_ses-day-1.nwb").exists() == (participant == "X")
    if participant != "X":
        assert "Conflicting subject_id" in result.output + str(result.exception)


@pytest.mark.ai_generated
def test_draft_path_alone_cannot_identify_a_readable_counterpart(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    draft: Mock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = tmp_path / "dataset"
    rel = "sub-A+B/sub-A+B_ses-1.nwb"
    (root / rel).parent.mkdir()
    make_nwb_file(
        root / rel,
        subject=Subject(subject_id="A_B"),
        **dict[str, Any](simple1_nwb_metadata, session_id="1"),
    )
    draft.return_value = _response(
        dict(path=rel),
        dict(path="sub-AnotherB/sub-AnotherB_ses-1.nwb", metadata="invalid"),
    )
    result = _add(root, simple1_nwb_metadata)
    message = result.output + str(result.exception)
    assert result.exit_code == 1 and "[archive unverified]" in message
    assert rel in message and "sub-AnotherB" not in message
    assert draft.call_count == 1
    assert "missing recordings" not in caplog.text


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "extra",
    [
        "identifier: OTHER:000001",
        "identifier: DANDI:000001\nversion: 0.240101.1234",
        "identifier: DANDI:000001\nid: DANDI:000002/draft",
        "identifier: [bad",
    ],
)
def test_invalid_destination_before_request(
    tmp_path: Path, simple1_nwb_metadata: dict[str, Any], draft: Mock, extra: str
) -> None:
    root = tmp_path / "dataset"
    (root / dandiset_metadata_file).write_text(extra)
    result = _add(root, simple1_nwb_metadata)
    assert result.exit_code == 1
    assert "dandiset.yaml" in result.output + str(result.exception)
    draft.assert_not_called()
    assert not list(root.rglob("*.nwb"))


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "bad",
    [
        {"wasAttributedTo": [None]},
        {"wasGeneratedBy": 1},
        {"wasDerivedFrom": [{"schemaKey": "BioSample", "sampleType": "cell"}]},
    ],
)
def test_malformed_draft_identity(bad: dict) -> None:
    with pytest.raises(OrganizeImpossibleError, match="public draft metadata"):
        draft_identity(bad)
