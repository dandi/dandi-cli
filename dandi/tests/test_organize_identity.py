"""Subject identity across separate invocations of dandi organize."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import Mock

from click.testing import CliRunner, Result
import h5py
from pynwb.file import Subject
import pytest
import requests

from ..cli.cmd_organize import organize
from ..consts import dandiset_metadata_file
from ..metadata.nwb import get_metadata
from ..pynwb_utils import make_nwb_file

pytestmark = pytest.mark.usefixtures("unavailable_manifest")


def _organize(root: Path, *paths: Path) -> Result:
    return CliRunner().invoke(
        organize,
        [
            "-f",
            "copy",
            "--dandiset-path",
            str(root),
            "--required-field=session_id",
            "--identity-check",
            "ambiguous",
            "inventory",
            "warn",
            *map(str, paths),
        ],
    )


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "label, previous, incoming, same_subject",
    [
        ("A-B", "A_B", "A-B", False),
        ("A-B", "A-B", "A_B", False),
        ("A-B", "A_B", "A_B", True),
        ("A+B", "A_B", "A_B", True),
        ("A+B", "A_B", "A+B", False),
    ],
)
def test_incremental_subject_identity(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    previous: str,
    incoming: str,
    same_subject: bool,
) -> None:
    root = tmp_path / "dataset"
    folder = root / f"sub-{label}"
    folder.mkdir(parents=True)
    (root / dandiset_metadata_file).write_text("{}\n")
    old = folder / f"sub-{label}_ses-1.nwb"
    new = tmp_path / "incoming.nwb"
    for path, subject, session in [(old, previous, "1"), (new, incoming, "2")]:
        make_nwb_file(
            path,
            subject=Subject(subject_id=subject),
            **dict[str, Any](
                simple1_nwb_metadata, session_id=session, identifier=session
            ),
        )

    # Establish the expected identity decision with both records available.
    batch = tmp_path / "batch"
    batch.mkdir()
    (batch / dandiset_metadata_file).write_text("{}\n")
    together = _organize(batch, old, new)
    if same_subject:
        assert together.exit_code == 0, together.output
        assert len(list(batch.glob("sub-A+B/*.nwb"))) == 2
    else:
        assert together.exit_code != 0
        assert "subject_id" in together.output + str(together.exception)
        assert not list(batch.rglob("*.nwb"))

    # Prime the real metadata cache at the organized path.
    assert get_metadata(old)["subject_id"] == previous
    original_init = h5py.File.__init__

    def guard_old_file(self: Any, name: Any, *args: Any, **kwargs: Any) -> None:
        if isinstance(name, (str, Path)) and Path(name).absolute() == old:
            pytest.fail("Reopened the previously organized NWB file")
        original_init(self, name, *args, **kwargs)

    monkeypatch.setattr(h5py.File, "__init__", guard_old_file)
    assert get_metadata(old)["subject_id"] == previous
    result = _organize(root, new)
    files = set(root.rglob("*.nwb"))
    if same_subject:
        assert result.exit_code == 0, (result.output, result.exception)
        assert files == {old, folder / f"sub-{label}_ses-2.nwb"}
    else:
        assert files == {old}, f"Different subjects were grouped under sub-{label}"
        assert result.exit_code != 0
        assert "subject_id" in result.output + str(result.exception)


@pytest.mark.ai_generated
@pytest.mark.parametrize("label", ["A-B", "A+B", "A,B", "A B"])
def test_unavailable_recording_requires_identity_evidence(
    tmp_path: Path, simple1_nwb_metadata: dict[str, Any], label: str
) -> None:
    root = tmp_path / "dataset"
    folder = root / f"sub-{label}"
    folder.mkdir(parents=True)
    (root / dandiset_metadata_file).write_text("{}\n")
    old = folder / f"sub-{label}_ses-1.nwb"
    # A partial checkout exposes the path but has no local content or cache entry.
    try:
        old.symlink_to(tmp_path / "unavailable.nwb")
    except OSError as exc:
        pytest.skip(f"Cannot create a symlink on this system: {exc}")
    new = tmp_path / "incoming.nwb"
    make_nwb_file(
        new,
        subject=Subject(subject_id="A_B"),
        **dict[str, Any](simple1_nwb_metadata, session_id="2"),
    )
    result = _organize(root, new)
    assert set(root.rglob("*.nwb")) == {old}, "Ambiguous assignment was written"
    assert old.is_symlink()
    assert result.exit_code != 0
    assert "subject_id" in result.output + str(result.exception)


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "case", ["match", "digest", "mixed", "offline", "disabled", "local", "plain"]
)
def test_organize_lookup(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = tmp_path / "dataset"
    label = "AB" if case == "plain" else "A-B"
    subject = "AB" if case == "plain" else "A_B"
    folder = root / f"sub-{label}"
    folder.mkdir(parents=True)
    (root / dandiset_metadata_file).write_text("identifier: DANDI:000001\n")
    old = folder / f"sub-{label}_ses-1.nwb"
    new = tmp_path / "incoming.nwb"
    digest = "a" * 64
    key = f"SHA256E-s123--{digest}.nwb"
    if case == "local":
        make_nwb_file(
            old,
            subject=Subject(subject_id=subject),
            **dict[str, Any](simple1_nwb_metadata, session_id="1", identifier="1"),
        )
    else:
        old.symlink_to(root / ".git/annex/objects/XX/YY" / key / key)
    make_nwb_file(
        new,
        subject=Subject(subject_id=subject),
        **dict[str, Any](simple1_nwb_metadata, session_id="2", identifier="2"),
    )
    calls = []

    def get(url: str, **kwargs: Any) -> Any:
        calls.append((url, kwargs["params"]))
        if case == "offline":
            raise requests.Timeout()
        relative = old.relative_to(root).as_posix()
        participants = [dict(schemaKey="Participant", identifier=subject)]
        if case == "mixed":
            participants.append(dict(schemaKey="Participant", identifier="A-B"))
        md = dict(
            path=relative,
            wasAttributedTo=participants,
            digest={"dandi:sha2-256": "b" * 64 if case == "digest" else digest},
        )
        response = Mock(status_code=200)
        response.json.return_value = dict(
            next=None, count=1, results=[dict(path=relative, metadata=md)]
        )
        return response

    monkeypatch.setattr(requests, "get", get)
    args = [] if case == "disabled" else ["--archive-lookup"]
    result = CliRunner().invoke(
        organize,
        [
            *args,
            "-f",
            "copy",
            "--dandiset-path",
            str(root),
            "--required-field=session_id",
            str(new),
        ],
    )
    assert "missing recordings" not in caplog.text
    if case == "disabled":
        assert not calls
    else:
        assert calls == [
            (
                "https://api.dandiarchive.org/api/dandisets/000001/versions/draft/assets/",
                {
                    "glob": "sub-ab/*.nwb" if case == "plain" else "sub-a*b/*.nwb",
                    "metadata": "true",
                    "page_size": "1000",
                    "order": "path",
                },
            )
        ]
    if case in {"match", "local", "plain"}:
        assert result.exit_code == 0, (result.output, result.exception)
        assert set(root.rglob("*.nwb")) == {old, folder / f"sub-{label}_ses-2.nwb"}
    else:
        assert result.exit_code != 0
        message = result.output + str(result.exception)
        assert ("public draft" if case == "offline" else "subject_id") in message
        assert set(root.rglob("*.nwb")) == {old}


@pytest.mark.ai_generated
@pytest.mark.parametrize("subject,label", [("X", "X"), ("X_Y", "X+Y"), ("X_Y", "X-Y")])
@pytest.mark.parametrize(
    "case", ["distinct", "same", "unavailable", "alias", "occupied", "dry"]
)
def test_incremental_session_default(
    tmp_path: Path,
    simple1_nwb_metadata: dict[str, Any],
    subject: str,
    label: str,
    case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "dataset"
    folder = root / f"sub-{label}"
    folder.mkdir(parents=True)
    (root / dandiset_metadata_file).write_text("{}\n")
    earlier = folder / f"sub-{label}.nwb"
    incoming = tmp_path / "incoming.nwb"
    destination = folder / f"sub-{label}_ses-day+2.nwb"
    prior_id = {"same": "day_2", "unavailable": None, "alias": "day-2"}.get(
        case, "first"
    )
    pairs = [(earlier, prior_id), (incoming, "day_2")]
    if case == "occupied":
        pairs.append((destination, "day_2"))
    for path, session in pairs:
        make_nwb_file(
            path,
            subject=Subject(subject_id=subject),
            **dict[str, Any](
                simple1_nwb_metadata, session_id=session, identifier=path.name
            ),
        )
    before = {path: path.read_bytes() for path, _ in pairs}
    reads = []

    def counted(path: Path) -> dict:
        reads.append(Path(path))
        return get_metadata(path)

    monkeypatch.setattr("dandi.metadata.nwb.get_metadata", counted)
    mode = "dry" if case == "dry" else "copy"
    result = CliRunner().invoke(
        organize,
        [
            "-f",
            mode,
            "-d",
            str(root),
            "--identity-check",
            "ambiguous",
            "inventory",
            "warn",
            str(incoming),
        ],
    )
    assert reads.count(earlier) == 1
    assert {path: path.read_bytes() for path, _ in pairs} == before
    if case in {"distinct", "dry"}:
        assert result.exit_code == 0, (result.exception, result.output)
        if case == "dry":
            assert destination.name in result.output
            assert not destination.exists()
        else:
            assert destination.read_bytes() == before[incoming]
    else:
        assert result.exit_code == 1, result.output
        assert "occupied" in result.output + str(result.exception)
        assert set(folder.iterdir()) == set(before) - {incoming}
