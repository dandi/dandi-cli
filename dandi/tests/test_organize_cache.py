"""Metadata retained at the destination of an organize operation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
from typing import Any

from click.testing import CliRunner
import h5py
from pynwb.file import Subject
import pytest

from ..cli.cmd_organize import organize
from ..metadata import nwb
from ..misctypes import DUMMY_DANDI_ETAG
from ..pynwb_utils import make_nwb_file

pytestmark = pytest.mark.usefixtures("unavailable_manifest")


def _run(root: Path, mode: str, source: Path, *extra: str) -> None:
    result = CliRunner().invoke(
        organize,
        [
            "--dandiset-path",
            str(root),
            "-f",
            mode,
            "--required-field=session_id",
            "--identity-check",
            "ambiguous",
            "inventory",
            "warn",
            *extra,
            str(source),
        ],
    )
    assert result.exit_code == 0, (result.output, result.exception)


@pytest.fixture
def recording(tmp_path: Path, simple1_nwb_metadata: dict[str, Any]) -> Path:
    source = tmp_path / "source.nwb"
    make_nwb_file(
        source,
        subject=Subject(subject_id="A_B"),
        **dict[str, Any](simple1_nwb_metadata, session_id="day_1"),
    )
    return source


@pytest.mark.ai_generated
@pytest.mark.parametrize("mode", ["copy", "fresh-copy", "move", "hardlink"])
def test_organize_primes_original_metadata(
    mode: str,
    recording: Path,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = recording.parent / "organized"
    old = root / "sub-A+B" / "sub-A+B_ses-day+1.nwb"
    incoming = recording.parent / "new.nwb"
    make_nwb_file(
        incoming,
        subject=Subject(subject_id="A_B"),
        **dict[str, Any](simple1_nwb_metadata, session_id="day_2"),
    )
    if mode == "fresh-copy":
        # Like GNU cp without --preserve, use a new modification time.
        monkeypatch.setattr("dandi.organize.copy_file", shutil.copyfile)
        mode = "copy"
    original_init = h5py.File.__init__
    opened: list[str | Path] = []

    def trace(self: Any, name: Any, *args: Any, **kwargs: Any) -> None:
        path = name if isinstance(name, (str, Path)) else getattr(name, "name", None)
        if isinstance(path, (str, Path)) and Path(path).absolute() == old:
            opened.append(path)
        original_init(self, name, *args, **kwargs)

    monkeypatch.setattr(h5py.File, "__init__", trace)
    _run(root, mode, recording)
    _run(root, "copy", incoming)
    assert set(root.rglob("*.nwb")) == {old, old.with_name("sub-A+B_ses-day+2.nwb")}
    metadata = nwb.get_metadata(old)
    assert (metadata["subject_id"], metadata["session_id"]) == ("A_B", "day_1")
    assert "path" not in metadata
    assert not opened

    # A digest-specific call has a different cache key.
    assert nwb.get_metadata(old, digest=DUMMY_DANDI_ETAG)["subject_id"] == "A_B"
    assert opened
    with h5py.File(old, "r+") as f:
        f["general/subject/subject_id"][()] = "A-B"
    assert nwb.get_metadata(old)["subject_id"] == "A-B"


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "case",
    [
        "dry",
        "simulate",
        "ignore",
        "bids",
        "rewrite",
        "error",
        "changed",
        "changed-target",
    ],
)
def test_destination_cache_safeguards(
    case: str, recording: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = recording.parent / "organized"
    mode = case if case in ("dry", "simulate") else "copy"
    if case == "ignore":
        monkeypatch.setenv("DANDI_CACHE", "ignore")
    if case == "bids":
        root.mkdir()
        (root / "dataset_description.json").write_text(
            '{"BIDSVersion":"1.9.0","Name":"Example"}'
        )
    read = nwb.get_metadata
    destinations: list[Path] = []

    def observe(path: Path | str) -> dict[str, Any]:
        if Path(path).is_relative_to(root):
            destinations.append(Path(path))
            if case == "error":
                raise OSError("Cache unavailable")
            if case == "changed-target":
                # The destination changes just before priming its cache.
                with h5py.File(path, "r+") as f:
                    f["general/subject/subject_id"][()] = "A-B"
        metadata: dict[str, Any] = read(path)
        if case == "changed" and Path(path) == recording:
            with h5py.File(recording, "r+") as f:
                f["general/subject/subject_id"][()] = "A-B"
        return metadata

    monkeypatch.setattr(nwb, "get_metadata", observe)
    extra = ["--update-external-file-paths"] if case == "rewrite" else []
    _run(root, mode, recording, *extra)
    assert len(destinations) == int(case in ("error", "changed-target"))
    if case in ("error", "changed", "changed-target"):
        (old,) = root.rglob("*.nwb")
        assert read(old)["subject_id"] == ("A_B" if case == "error" else "A-B")


def _export_row(path: Path) -> dict[str, Any]:
    return dict(
        path=str(path),
        nwb_version="2.0.0",
        subject_id="A_B",
        session_id="day_1",
        external_file_objects=[],
    )


@pytest.mark.ai_generated
def test_supplied_metadata_does_not_prime_cache(recording: Path) -> None:
    root = recording.parent / "organized"
    supplied = recording.with_suffix(".json")
    row = _export_row(recording)
    row["session_description"] = "Only in the export"
    supplied.write_text(json.dumps(row))
    _run(root, "copy", supplied)
    (target,) = root.rglob("*.nwb")
    actual = nwb.get_metadata(target)
    assert actual["subject_id"] == "A_B"
    assert actual["session_description"] != row["session_description"]


@pytest.mark.ai_generated
@pytest.mark.parametrize("archive", [False, True])
def test_changed_file_after_export(
    recording: Path,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    archive: bool,
) -> None:
    root = recording.parent / "organized"
    (root / "sub-A+B").mkdir(parents=True)
    (root / "dandiset.yaml").write_text("identifier: DANDI:000001\n")
    old = recording.rename(root / "sub-A+B/sub-A+B_ses-day+1.nwb")
    assert nwb.get_metadata(old)["subject_id"] == "A_B"
    make_nwb_file(
        recording,
        subject=Subject(subject_id="A_B"),
        **dict[str, Any](simple1_nwb_metadata, session_id="day_2"),
    )
    supplied = recording.with_suffix(".json")
    rows = [_export_row(old), dict(_export_row(recording), session_id="day_2")]
    supplied.write_text("".join(json.dumps(row) + "\n" for row in rows))
    with h5py.File(old, "r+") as f:
        f["general/subject/subject_id"][()] = "A-B"
    before = old.read_bytes()
    monkeypatch.setattr(
        "requests.get", lambda *a, **kw: pytest.fail("Stale export reached archive")
    )
    flag = ["--archive-lookup"] if archive else []
    result = CliRunner().invoke(
        organize, ["-f", "move", "-d", str(root), *flag, str(supplied)]
    )
    assert result.exit_code == 1
    assert "subject_id" in result.output + str(result.exception)
    assert "regenerate" in (result.output + str(result.exception)).lower()
    assert old.read_bytes() == before
    assert recording.is_file()
    assert list(root.rglob("*.nwb")) == [old]


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "field,value",
    [
        ("subject_id", "A-B"),
        ("session_id", "day-1"),
        ("session_id", None),
        ("tissue_sample_id", "sample-1"),
        ("slice_id", "slice-1"),
        ("cell_id", "cell-1"),
        ("unreadable", None),
    ],
)
def test_unverified_incoming_export(
    recording: Path, field: str, value: str | None
) -> None:
    root = recording.parent / "organized"
    supplied = recording.with_suffix(".json")
    row = _export_row(recording)
    if field == "unreadable":
        recording.write_bytes(b"not an NWB file")
    else:
        row[field] = value
    supplied.write_text(json.dumps(row))
    result = CliRunner().invoke(
        organize, ["-f", "copy", "-d", str(root), str(supplied)]
    )
    message = result.output + str(result.exception)
    assert result.exit_code == 1, message
    assert "regenerate" in message.lower()
    assert recording.name in message
    if field != "unreadable":
        assert field in message
    assert not root.exists()


def _locked_link(recording: Path, key: str) -> Path:
    target = recording.parent / ".git/annex/objects/aa/bb" / key / key
    target.parent.mkdir(parents=True)
    recording.rename(target)
    try:
        recording.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"Cannot create an annex link: {exc}")
    return target


@pytest.mark.ai_generated
@pytest.mark.parametrize("algorithm", ["sha256", "sha512"])
def test_dropped_annex_ids(
    recording: Path, algorithm: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest = hashlib.new(algorithm, recording.read_bytes()).hexdigest()
    key = f"{algorithm.upper()}E-s{recording.stat().st_size}--{digest}.nwb"
    target = _locked_link(recording, key)
    # A digest-specific, non-BIDS read can also supply the original IDs.
    nwb.get_metadata(recording, digest=DUMMY_DANDI_ETAG)
    assert nwb.get_cached_annex_ids(recording) == {}
    target.unlink()
    expected = {"subject_id": "A_B", "session_id": "day_1"}
    assert nwb.get_cached_annex_ids(recording) == expected

    # Do not pass cached IDs off as a readable source for a new recording.
    with pytest.raises(FileNotFoundError):
        nwb.get_metadata(recording)

    alias = recording.with_name("different.nwb")
    alias.symlink_to(target)
    assert nwb.get_cached_annex_ids(alias) == {}
    recording.unlink()
    recording.symlink_to(target.parent.parent / (key + ".new") / (key + ".new"))
    assert nwb.get_cached_annex_ids(recording) == {}
    recording.unlink()
    recording.symlink_to(target)
    marker = recording.parent / "dataset_description.json"
    marker.write_text('{"BIDSVersion":"1.9.0","Name":"Example"}')
    assert nwb.get_cached_annex_ids(recording) == {}
    marker.unlink()
    monkeypatch.setenv("DANDI_CACHE", "ignore")
    assert nwb.get_cached_annex_ids(recording) == {}


@pytest.mark.ai_generated
@pytest.mark.parametrize("backend", ["WORM", "SHA256E", "SHA256"])
def test_unverified_annex_object_is_not_promoted(recording: Path, backend: str) -> None:
    # Valid file and size but a non-content key or an incorrect digest.
    key = f"{backend}-s{recording.stat().st_size}--{'a' * 64}"
    target = _locked_link(recording, key)
    assert nwb.get_metadata(recording)["subject_id"] == "A_B"
    target.unlink()
    assert nwb.get_cached_annex_ids(recording) == {}


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "subject,session,accepted",
    [("A_B", "day_2", True), ("A-B", "day_2", False), ("A_B", "day-1", False)],
)
def test_organize_dropped_annex(
    recording: Path,
    subject: str,
    session: str,
    accepted: bool,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = recording.parent
    folder = root / "sub-A+B"
    folder.mkdir()
    digest = hashlib.sha256(recording.read_bytes()).hexdigest()
    key = f"SHA256-s{recording.stat().st_size}--{digest}"
    target = _locked_link(recording, key)
    path = recording.rename(folder / "sub-A+B_ses-day+1.nwb")
    nwb.get_metadata(path)
    target.unlink()
    new = root / "new.nwb"
    make_nwb_file(
        new,
        subject=Subject(subject_id=subject),
        **dict[str, Any](simple1_nwb_metadata, session_id=session, identifier="next"),
    )
    monkeypatch.setattr(
        "requests.get", lambda *a, **kw: pytest.fail("Unexpected request")
    )
    result = CliRunner().invoke(
        organize,
        [
            "-d",
            str(root),
            "-f",
            "copy",
            "--required-field=session_id",
            "--identity-check",
            "ambiguous",
            "inventory",
            "warn",
            str(new),
        ],
    )
    assert (result.exit_code == 0) is accepted, (result.output, result.exception)
    assert path.is_symlink()
    assert len(list(folder.glob("*.nwb"))) == (2 if accepted else 1)


@pytest.mark.ai_generated
@pytest.mark.parametrize("exported_time", [None, "1990-01-01T00:00:00+00:00"])
def test_export_derives_session_from_current_time(
    tmp_path: Path, simple1_nwb_metadata: dict[str, Any], exported_time: str | None
) -> None:
    root = tmp_path / "organized"
    source = tmp_path / "source.nwb"
    metadata = simple1_nwb_metadata.copy()
    metadata.pop("session_id", None)
    make_nwb_file(source, subject=Subject(subject_id="A_B"), **metadata)
    row = _export_row(source)
    row.pop("session_id")
    if exported_time:
        row["session_start_time"] = exported_time
    supplied = source.with_suffix(".json")
    supplied.write_text(json.dumps(row))
    _run(root, "copy", supplied)
    assert (root / "sub-A+B/sub-A+B_ses-20170415T120000.nwb").is_file()


@pytest.mark.ai_generated
@pytest.mark.parametrize("session", [None, "day_1", "other"])
def test_incremental_session_uses_verified_ids_with_partial_draft(
    recording: Path,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    session: str | None,
) -> None:
    root = recording.parent
    (root / "dandiset.yaml").write_text("identifier: DANDI:000001\n")
    (root / "sub-A+B").mkdir()
    rel = "sub-A+B/sub-A+B.nwb"
    digest = hashlib.sha256(recording.read_bytes()).hexdigest()
    key = f"SHA256-s{recording.stat().st_size}--{digest}"
    target = _locked_link(recording, key)
    prior = recording.rename(root / rel)
    nwb.get_metadata(prior)
    target.unlink()
    data = dict(
        path=rel,
        digest={"dandi:sha2-256": digest},
        wasAttributedTo=[dict(schemaKey="Participant", identifier="A_B")],
        wasGeneratedBy=[dict(schemaKey="Session", identifier=session)]
        if session
        else [],
    )
    monkeypatch.setattr("dandi.organize.draft_recordings", lambda *_: [(rel, data)])
    source = root / "new.nwb"
    make_nwb_file(
        source,
        subject=Subject(subject_id="A_B"),
        **dict[str, Any](simple1_nwb_metadata, session_id="day_2"),
    )
    result = CliRunner().invoke(
        organize, ["-d", str(root), "-f", "copy", "--archive-lookup", str(source)]
    )
    destination = prior.parent / "sub-A+B_ses-day+2.nwb"
    assert prior.is_symlink()
    if session == "other":
        message = result.output + str(result.exception)
        assert result.exit_code == 1 and not destination.exists()
        assert "Conflicting session IDs" in message
        assert "day_1" in message and "other" in message and str(prior) in message
    else:
        assert result.exit_code == 0, (result.output, result.exception)
        assert destination.read_bytes() == source.read_bytes()
