from __future__ import annotations

import logging
import os
import os.path as op
from pathlib import Path
import shutil
from typing import Any, NoReturn

from click.testing import CliRunner
import dandischema.utils
from pynwb import NWBHDF5IO
from pynwb.file import Subject
import pytest
import ruamel.yaml

from .xfail import mark_xfail_windows_python313_posixsubprocess
from ..cli.cmd_organize import organize
from ..consts import dandiset_metadata_file
from ..exceptions import OrganizeImpossibleError
from ..files import dandi_file
from ..organize import (
    MAX_METADATA_ERRORS_SHOWN,
    CopyMode,
    FileOperationMode,
    _legacy_sanitize_label,
    _sanitize_label,
    _sanitize_value,
    create_dataset_yml_template,
    create_unique_filenames_from_metadata,
    detect_link_type,
    format_metadata_load_failures,
    get_existing_labels,
    get_obj_id,
    populate_dataset_yml,
    validate_organized_path,
    validate_organized_path_metadata,
)
from ..pynwb_utils import _get_image_series, copy_nwb_file, get_object_id, make_nwb_file
from ..utils import find_files, list_paths, on_windows, yaml_load
from ..validate._types import ORIGIN_VALIDATION_DANDI_LAYOUT, Severity

dandischema_sanitize_label = getattr(dandischema.utils, "sanitize_label", None)


def test_sanitize_value() -> None:
    # . is not sanitized in extension but elsewhere
    assert _sanitize_value("_.ext", "extension") == "+.ext"
    assert _sanitize_value("_.ext", "unrelated") == "++ext"
    assert _sanitize_value("A;B", "unrelated") == "A+B"
    # no spaces or tabs please
    assert _sanitize_value("A B\t C", "unrelated") == "A+B++C"
    assert _sanitize_value("A;B,C", "unrelated") == "A+B+C"
    assert _sanitize_value("A\\/B", "unrelated") == "A++B"
    assert _sanitize_value("A\"'B", "unrelated") == "A++B"
    # BIDS labels: only ASCII letters, digits and +, replaced one to one
    assert _sanitize_value("fly-226", "subject_id") == "fly+226"
    assert _sanitize_value("a+b", "subject_id") == "a+b"
    assert _sanitize_value("-0.4V", "subject_id") == "+0+4V"
    assert _sanitize_value("µm", "subject_id") == "+m"


@pytest.mark.ai_generated
@pytest.mark.skipif(
    dandischema_sanitize_label is None,
    reason="dandischema does not provide sanitize_label",
)
def test_sanitize_label_matches_dandischema() -> None:
    assert dandischema_sanitize_label is not None
    values = [
        "".join(map(chr, range(32, 127))),
        "nac (2)",
        "Fig6_5xBi_0,83MHz_08",
        "µm",
    ]
    for v in values:
        assert _sanitize_label(v) == dandischema_sanitize_label(v)


@pytest.mark.ai_generated
def test_legacy_sanitize_label() -> None:
    # as dandi-cli used to sanitize labels
    assert _legacy_sanitize_label("fly_226") == "fly-226"
    assert _legacy_sanitize_label("A B\t C") == "A-B--C"
    assert _legacy_sanitize_label("5XFAD+_M1") == "5XFAD+-M1"


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "records,problem",
    [
        # distinct subjects (as in DANDI:001702) must not share a folder
        (
            [{"subject_id": "5XFAD+_M1"}, {"subject_id": "5XFAD-_M1"}],
            "subject_id: '5XFAD+_M1', '5XFAD-_M1' would all get label '5XFAD++M1'",
        ),
        # BIDS forbids labels differing only in case
        (
            [{"subject_id": "S1"}, {"subject_id": "s1"}],
            "subject_id: labels 'S1', 's1' differ only in case",
        ),
        (
            [
                {"subject_id": "1", "session_id": "a b"},
                {"subject_id": "1", "session_id": "a_b"},
            ],
            "session_id (subject 1): 'a b', 'a_b' would all get label 'a+b'",
        ),
    ],
)
def test_label_collisions(records: list[dict], problem: str) -> None:
    metadata = [dict(path=f"{i}.nwb", **r) for i, r in enumerate(records)]
    with pytest.raises(OrganizeImpossibleError) as excinfo:
        create_unique_filenames_from_metadata(metadata)
    assert problem in str(excinfo.value)


@pytest.mark.ai_generated
def test_label_collisions_per_subject() -> None:
    # the same session label for different subjects is fine
    metadata = [
        dict(path="1.nwb", subject_id="1", session_id="a b"),
        dict(path="2.nwb", subject_id="2", session_id="a_b"),
    ]
    metadata_ = create_unique_filenames_from_metadata(
        metadata, required_fields=["session_id"]
    )
    assert [m["dandi_path"] for m in metadata_] == [
        op.join("sub-1", "sub-1_ses-a+b.nwb"),
        op.join("sub-2", "sub-2_ses-a+b.nwb"),
    ]


@pytest.mark.ai_generated
def test_existing_labels_reused(tmp_path: Path) -> None:
    metadata = [
        # legacy labels of the same values are already in the Dandiset
        dict(path="1.nwb", subject_id="fly_226", session_id="day 1"),
        dict(path="2.nwb", subject_id="5XFAD+_M1", session_id="1"),
        dict(path="3.nwb", subject_id="5XFAD-_M1", session_id="1"),
        # by a version which did not replace ","
        dict(path="4.nwb", subject_id="Fig6_0,83MHz", session_id="1"),
        # new subject
        dict(path="5.nwb", subject_id="fly_227", session_id="day 1"),
    ]
    for row, subject in zip(
        metadata, ("fly-226", "5XFAD+-M1", "5XFAD--M1", "Fig6-0,83MHz")
    ):
        folder = tmp_path / f"sub-{subject}"
        folder.mkdir()
        recording = folder / f"sub-{subject}_ses-day-1.nwb"
        recording.touch()
        row["path"] = str(recording)
    existing = get_existing_labels(tmp_path)
    paths = [
        m["dandi_path"]
        for m in create_unique_filenames_from_metadata(
            metadata, existing_labels=existing
        )
    ]
    assert paths == [
        op.join("sub-fly-226", "sub-fly-226_ses-day-1.nwb"),
        op.join("sub-5XFAD+-M1", "sub-5XFAD+-M1_ses-1.nwb"),
        op.join("sub-5XFAD--M1", "sub-5XFAD--M1_ses-1.nwb"),
        op.join("sub-Fig6-0,83MHz", "sub-Fig6-0,83MHz_ses-1.nwb"),
        op.join("sub-fly+227", "sub-fly+227_ses-day+1.nwb"),
    ]
    # without them, BIDS labels are used
    metadata_ = create_unique_filenames_from_metadata(
        metadata[:1], required_fields=["session_id"]
    )
    assert [m["dandi_path"] for m in metadata_] == [
        op.join("sub-fly+226", "sub-fly+226_ses-day+1.nwb")
    ]


@pytest.mark.ai_generated
def test_get_existing_labels(tmp_path: Path) -> None:
    assert get_existing_labels(tmp_path / "missing") == {}
    (tmp_path / "sub-fly-226").mkdir()
    (tmp_path / "sub-fly-226" / "sub-fly-226_ses-day-1_tis-a-b_ecephys.nwb").touch()
    (tmp_path / "sub-fly-226" / "notes.txt").touch()
    (tmp_path / "sub-empty").mkdir()
    (tmp_path / "derivatives").mkdir()
    paths = {tmp_path / "sub-fly-226" / "sub-fly-226_ses-day-1_tis-a-b_ecephys.nwb"}
    assert get_existing_labels(tmp_path) == {
        ("sub", None): {"fly-226": paths, "empty": set()},
        ("ses", "fly-226"): {"day-1": paths},
        ("tis", "fly-226"): {"a-b": paths},
    }


@pytest.mark.ai_generated
def test_existing_dotted_labels(tmp_path: Path) -> None:
    folder = tmp_path / "sub-M.1"
    folder.mkdir()
    recording = folder / "sub-M.1_ses-day.2_tis-sample.3.nwb"
    recording.touch()
    assert get_existing_labels(tmp_path) == {
        ("sub", None): {"M.1": {recording}},
        ("ses", "M.1"): {"day.2": {recording}},
        ("tis", "M.1"): {"sample.3": {recording}},
    }


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "existing, incoming",
    [
        ("S1", "s1"),
        ("s1", "S1"),
        ("A-B", "A+B"),
        ("A+B", "A-B"),
        ("A+B", "A+B"),
        ("5XFAD+-M1", "5XFAD-_M1"),
    ],
)
def test_incremental_subject_collision(
    tmp_path: Path, existing: str, incoming: str
) -> None:
    folder = tmp_path / f"sub-{existing}"
    folder.mkdir()
    recording = folder / f"sub-{existing}_ses-1.nwb"
    recording.touch()
    with pytest.raises(OrganizeImpossibleError, match="subject_id"):
        create_unique_filenames_from_metadata(
            [dict(path="new.nwb", subject_id=incoming, session_id="2")],
            existing_labels=get_existing_labels(tmp_path),
        )
    assert list(folder.iterdir()) == [recording]


@pytest.mark.ai_generated
def test_incremental_session_scope(tmp_path: Path) -> None:
    folder = tmp_path / "sub-X"
    folder.mkdir()
    (folder / "sub-X_ses-Day1.nwb").touch()
    labels = get_existing_labels(tmp_path)
    for subject in ("X", "Y"):
        metadata = [dict(path="new.nwb", subject_id=subject, session_id="day1")]
        if subject == "X":
            with pytest.raises(OrganizeImpossibleError, match="session_id"):
                create_unique_filenames_from_metadata(
                    metadata,
                    existing_labels=labels,
                    lookup=lambda path: {"subject_id": "X"},
                )
        else:
            create_unique_filenames_from_metadata(metadata, existing_labels=labels)


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "field, entity",
    [
        ("session_id", "ses"),
        ("tissue_sample_id", "tis"),
        ("slice_id", "slice"),
        ("cell_id", "cell"),
    ],
)
@pytest.mark.parametrize(
    "label, original", [("D-1", "D_1"), ("D+1", "D_1"), ("D,1", "D,1"), ("D 1", "D 1")]
)
def test_reuse_label_within_subject(
    tmp_path: Path, field: str, entity: str, label: str, original: str
) -> None:
    folder = tmp_path / "sub-X"
    folder.mkdir()
    stem = f"sub-X_{entity}-{label}"
    first = folder / f"{stem}_behavior.nwb"
    second = folder / f"{stem}_ecephys.nwb"
    first.touch()
    second.touch()
    labels = get_existing_labels(tmp_path)
    incoming = {"path": "new.nwb", "subject_id": "X", field: original}
    prior = {path: {"subject_id": "X", field: original} for path in (first, second)}

    result = create_unique_filenames_from_metadata(
        [incoming],
        required_fields=[field],
        existing_labels=labels,
        lookup=prior.__getitem__,
    )
    assert result[0]["dandi_filename"] == f"{stem}.nwb"

    # Even one missing or conflicting ID rules out reuse.
    for evidence in ({}, {field: "D-1"}):
        prior[second] = {"subject_id": "X", **evidence}
        problem = "Conflicting" if evidence else "Cannot verify"
        with pytest.raises(OrganizeImpossibleError, match=f"{problem} {field}") as exc:
            create_unique_filenames_from_metadata(
                [incoming], existing_labels=labels, lookup=prior.__getitem__
            )
        assert str(second) in str(exc.value)


@pytest.mark.ai_generated
@pytest.mark.parametrize("label", ["A-B", "A+B"])
def test_repeated_recordings_need_complete_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    folder = tmp_path / f"sub-{label}"
    folder.mkdir()
    rows = []
    for session in ("1", "2", "3"):
        path = folder / f"sub-{label}_ses-{session}.nwb"
        if session != "3":
            path.touch()
        rows.append(dict(path=str(path), subject_id="A_B", session_id=session))

    def unexpected_open(*args: Any, **kwargs: Any) -> NoReturn:
        pytest.fail("Label checks must not open recordings")

    monkeypatch.setattr(Path, "open", unexpected_open)
    monkeypatch.setattr("builtins.open", unexpected_open)
    labels = get_existing_labels(tmp_path)
    with pytest.raises(OrganizeImpossibleError, match="Cannot verify"):
        create_unique_filenames_from_metadata(rows[1:], existing_labels=labels)
    result = create_unique_filenames_from_metadata(rows, existing_labels=labels)
    assert [Path(r["dandi_path"]).parent.name for r in result] == [f"sub-{label}"] * 3
    rows[0]["subject_id"] = "A-B"
    with pytest.raises(OrganizeImpossibleError, match="subject_id"):
        create_unique_filenames_from_metadata(rows, existing_labels=labels)


def test_populate_dataset_yml(tmp_path: Path) -> None:
    # should work even on an empty file
    path = tmp_path / "blah.yaml"

    def c() -> Any:  # shortcut
        with open(path) as f:
            return yaml_load(f, typ="safe")

    path.write_text("")
    populate_dataset_yml(str(path), [])  # doesn't crash

    path.write_text("id: test1  # comment")  # no ID assumptions, or querying
    populate_dataset_yml(str(path), [])  # doesn't crash
    # even comments should be preserved and no changes if no relevant metadata
    assert path.read_text().strip() == "id: test1  # comment"

    metadata = [
        # context for all the ids are dataset level ATM, so even when no
        # subject_id, counts would be just of unique values
        {"age": 1, "cell_id": "1", "tissue_sample_id": 1, "sex": "M"},
        {"age": 2, "cell_id": "2", "tissue_sample_id": 1, "sex": "F"},
    ]

    # even though we use ruamel for manipulation, we should assure it is readable
    # by regular yaml
    populate_dataset_yml(str(path), metadata)
    assert c() == {
        "id": "test1",
        "number_of_cells": 2,
        "number_of_tissue_samples": 1,
        "sex": ["F", "M"],
        "age": {"maximum": 2, "minimum": 1, "units": "TODO"},
    }

    # and if we set units and redo -- years should stay unchanged, while other fields change
    m = yaml_load(path.read_text())
    m["age"]["units"] = "years"
    with open(path, "w") as fp:
        ruamel.yaml.YAML().dump(m, fp)

    populate_dataset_yml(str(path), metadata[:1])
    assert c() == {
        "id": "test1",
        "number_of_cells": 1,
        "number_of_tissue_samples": 1,
        "sex": ["M"],
        "age": {"maximum": 1, "minimum": 1, "units": "years"},
    }

    # TODO: species
    # TODO: experiment_description
    # TODO: related_publications

    # Let's play with a templated version
    create_dataset_yml_template(path)
    c1 = c()
    assert str(c1).count("REQUIRED") > 10  # plenty of those
    populate_dataset_yml(str(path), [])
    assert c1 == c()  # no changes

    populate_dataset_yml(str(path), metadata)
    # too big, check one
    assert c()["number_of_cells"] == 2


# do not test 'move' - would need  a dedicated handling since it would
# really move data away and break testing of other modes
no_move_modes: list[FileOperationMode | str] = list(FileOperationMode)
no_move_modes.remove(FileOperationMode.MOVE)
if not on_windows:
    # github workflows start whining about cross-drives links
    no_move_modes.append("symlink-relative")


@mark_xfail_windows_python313_posixsubprocess
@pytest.mark.integration
@pytest.mark.parametrize("mode", no_move_modes)
@pytest.mark.parametrize("jobs", (1, -1))
def test_organize_nwb_test_data(
    nwb_test_data: Path, tmp_path: Path, mode: FileOperationMode | str, jobs: int
) -> None:
    outdir = tmp_path / "organized"

    relative = False
    if mode == "symlink-relative":
        # Force relative paths, as if e.g. user did provide
        relative = True
        mode = FileOperationMode.SYMLINK
        # all paths will be relative to the curdir, which should cause
        # organize also organize using relative paths in case of 'symlink'
        # mode
        cwd = os.getcwd()
        nwb_test_data = Path(op.relpath(nwb_test_data, cwd))
        outdir = Path(op.relpath(outdir, cwd))

    assert isinstance(mode, FileOperationMode)

    src = tmp_path / "src"
    src.touch()
    dest = tmp_path / "dest"
    try:
        dest.symlink_to(src)
    except OSError:
        symlinks_work = False
    else:
        symlinks_work = True
    dest.unlink(missing_ok=True)
    try:
        os.link(src, dest)
    except OSError:
        hardlinks_work = False
    else:
        hardlinks_work = True

    if (
        mode in (FileOperationMode.SIMULATE, FileOperationMode.SYMLINK)
        and not symlinks_work
    ):
        pytest.skip("Symlinks not supported")
    elif mode is FileOperationMode.HARDLINK and not hardlinks_work:
        pytest.skip("Hard links not supported")

    input_files = nwb_test_data / "v2.0.1"

    cmd = [
        "-d",
        str(outdir),
        "--files-mode",
        str(mode),
        str(input_files),
        "--jobs",
        str(jobs),
    ]
    r = CliRunner().invoke(organize, cmd)

    # with @map_to_click_exceptions we loose original str of message somehow
    # although it is shown to the user - checked. TODO - figure it out
    # assert "not containing all" in str(r.exc_info[1])
    assert r.exit_code != 0, "Must have aborted since many files lack subject_id"
    assert not any(outdir.glob("*")), "no files should have been populated"

    r = CliRunner().invoke(organize, cmd + ["--invalid", "warn"])
    assert r.exit_code == 0
    # this beast doesn't capture our logs ATM so cannot check anything there.
    # At the end we endup only with a single file (we no longer produce dandiset.yaml)
    produced_paths = sorted(find_files(".*", paths=outdir))
    produced_nwb_paths = sorted(find_files(r"\.nwb\Z", paths=outdir))
    produced_relpaths = [op.relpath(p, outdir) for p in produced_paths]
    if mode is FileOperationMode.DRY:
        assert produced_relpaths == []
    else:
        assert produced_relpaths == [
            op.join("sub-RAT123", "sub-RAT123.nwb"),
        ]
        # and that all files are accessible (so in case of symlinking - no broken
        # symlinks)
        assert all(map(op.exists, produced_paths))

    if mode is FileOperationMode.SIMULATE:
        assert all((op.isabs(p) != relative) for p in produced_paths)
    elif mode is FileOperationMode.SYMLINK or (
        mode is FileOperationMode.AUTO and symlinks_work
    ):
        assert all(op.islink(p) for p in produced_nwb_paths)
    else:
        assert not any(op.islink(p) for p in produced_paths)


@mark_xfail_windows_python313_posixsubprocess
def test_ambiguous(
    simple2_nwb: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="dandi")
    copy2 = copy_nwb_file(simple2_nwb, tmp_path)
    outdir = tmp_path / "organized"
    args = [
        "--files-mode",
        "copy",
        "-d",
        str(outdir),
        str(simple2_nwb),  # original file
        copy2,  # exact copy but different object_id
        str(simple2_nwb.parent),  # robust to multiple paths to the same file?
    ]
    r = CliRunner().invoke(organize, args)
    assert r.exit_code == 0
    assert any(
        r[:2] == ("dandi", 30)
        and r[2].startswith("1 file path specified more than once")
        for r in caplog.record_tuples
    )
    assert ("dandi", 20, "Loading metadata from 2 files") in caplog.record_tuples
    assert list_paths(outdir) == sorted(
        [
            outdir
            / "sub-mouse001"
            / f"sub-mouse001_obj-{get_obj_id(get_object_id(f))}.nwb"
            for f in [simple2_nwb, Path(copy2)]
        ]
    )


def test_ambiguous_probe1() -> None:
    base = dict(subject_id="1", session="2", extension="nwb")
    # fake filenames should be ok since we never should get to reading them for object_id
    metadata = [
        dict(path="1.nwb", probe_ids=[1, 2], **base),
        dict(path="2.nwb", probe_ids=[1], modalities=["mod"], **base),
        dict(path="3.nwb", probe_ids=[2], modalities=["mod"], **base),
    ]
    # we should get a copy
    metadata_ = create_unique_filenames_from_metadata(metadata)
    assert metadata_ != metadata
    assert [m["dandi_path"] for m in metadata_] == [
        op.join("sub-1", "sub-1.nwb"),
        op.join("sub-1", "sub-1_probe-1_mod.nwb"),
        op.join("sub-1", "sub-1_probe-2_mod.nwb"),
    ]
    # if modalities is present but different -- no probe for _mod2
    metadata[0]["modalities"] = ["mod2"]
    metadata_ = create_unique_filenames_from_metadata(metadata)
    assert [m["dandi_path"] for m in metadata_] == [
        op.join("sub-1", "sub-1_mod2.nwb"),
        op.join("sub-1", "sub-1_probe-1_mod.nwb"),
        op.join("sub-1", "sub-1_probe-2_mod.nwb"),
    ]

    # but if modalities is same -- we would get probes listed
    metadata[0]["modalities"] = ["mod"]
    metadata_ = create_unique_filenames_from_metadata(metadata)
    assert [m["dandi_path"] for m in metadata_] == [
        op.join("sub-1", "sub-1_probe-1+2_mod.nwb"),
        op.join("sub-1", "sub-1_probe-1_mod.nwb"),
        op.join("sub-1", "sub-1_probe-2_mod.nwb"),
    ]


def test_ambiguous_desc() -> None:
    base = dict(subject_id="1", session="2", modalities=["mod"], extension="nwb")
    # fake filenames should be ok since we never should get to reading them for object_id
    metadata = [
        dict(path="1.nwb", **base),
        dict(path="2.nwb", description="ms5", **base),
    ]
    metadata_ = create_unique_filenames_from_metadata(metadata)
    assert metadata_ != metadata
    assert [m["dandi_path"] for m in metadata_] == [
        op.join("sub-1", "sub-1_mod.nwb"),
        op.join("sub-1", "sub-1_desc-ms5_mod.nwb"),
    ]


@pytest.mark.parametrize(
    "sym_success,hard_success,result",
    [
        (True, True, "symlink"),
        (True, False, "symlink"),
        (False, True, "hardlink"),
        (False, False, "copy"),
    ],
)
def test_detect_link_type(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sym_success: bool,
    hard_success: bool,
    result: str,
) -> None:
    def succeed_link(src: Any, dest: Any) -> None:
        pass

    def error_link(src: Any, dest: Any) -> NoReturn:
        raise OSError("Operation failed")

    monkeypatch.setattr(os, "symlink", succeed_link if sym_success else error_link)
    monkeypatch.setattr(os, "link", succeed_link if hard_success else error_link)
    p = tmp_path / "file"
    p.touch()
    assert detect_link_type(p, tmp_path) == result


@mark_xfail_windows_python313_posixsubprocess
@pytest.mark.parametrize("mode", [FileOperationMode.COPY, FileOperationMode.MOVE])
@pytest.mark.parametrize("video_mode", list(CopyMode))
def test_video_organize(
    video_mode: CopyMode, mode: FileOperationMode, nwbfiles_video_unique: Path
) -> None:
    dandi_organize_path = nwbfiles_video_unique.parent / "dandi_organized"
    cmd = [
        "--files-mode",
        str(mode),
        "--update-external-file-paths",
        "--media-files-mode",
        str(video_mode),
        "-d",
        str(dandi_organize_path),
        str(nwbfiles_video_unique),
    ]
    video_files_list = list((nwbfiles_video_unique.parent / "video_files").iterdir())
    video_files_organized = []
    r = CliRunner().invoke(organize, cmd)
    assert r.exit_code == 0
    for nwbfile_name in dandi_organize_path.glob("**/*.nwb"):
        vid_folder = nwbfile_name.with_suffix("")
        assert vid_folder.exists()
        with NWBHDF5IO(str(nwbfile_name), "r", load_namespaces=True) as io:
            nwbfile = io.read()
            # get iamgeseries objects as dict(id=object_id, external_files=[])
            ext_file_objects = _get_image_series(nwbfile)
            for ext_file_ob in ext_file_objects:
                for no, name in enumerate(ext_file_ob["external_files"]):
                    video_files_organized.append(name)
                    # Regression: external_file paths are DANDI/S3 keys,
                    # must use forward slashes even on Windows.
                    # See https://github.com/catalystneuro/nwb-video-widgets/issues/33
                    assert "\\" not in str(name)
                    # check if external_file arguments are correctly named according to convention:
                    filename = Path(
                        f"{vid_folder.name}/{ext_file_ob['id']}_external_file_{no}"
                    )
                    assert str(filename) == str(Path(name).with_suffix(""))
                    # check if the files exist( both in case of move/copy):
                    assert (vid_folder.parent / name).exists()
    # check all video files are organized:
    assert len(video_files_list) == len(video_files_organized)


@mark_xfail_windows_python313_posixsubprocess
@pytest.mark.parametrize("video_mode,rc", [(CopyMode.COPY, 0), (CopyMode.MOVE, 1)])
def test_video_organize_common(
    video_mode: CopyMode, rc: int, nwbfiles_video_common: Path
) -> None:
    dandi_organize_path = nwbfiles_video_common.parent / "dandi_organized"
    cmd = [
        "--files-mode",
        "move",
        "--update-external-file-paths",
        "--media-files-mode",
        str(video_mode),
        "-d",
        str(dandi_organize_path),
        str(nwbfiles_video_common),
    ]
    r = CliRunner().invoke(organize, cmd)
    assert r.exit_code == rc


@pytest.mark.ai_generated
@mark_xfail_windows_python313_posixsubprocess
@pytest.mark.parametrize("mode", [FileOperationMode.COPY, FileOperationMode.MOVE])
@pytest.mark.parametrize("image_mode", list(CopyMode))
def test_image_organize(
    image_mode: CopyMode, mode: FileOperationMode, nwbfiles_image_unique: Path
) -> None:
    dandi_organize_path = nwbfiles_image_unique.parent / "dandi_organized"
    cmd = [
        "--files-mode",
        str(mode),
        "--update-external-file-paths",
        "--media-files-mode",
        str(image_mode),
        "-d",
        str(dandi_organize_path),
        str(nwbfiles_image_unique),
    ]
    image_files_list = list((nwbfiles_image_unique.parent / "image_files").iterdir())
    image_files_organized = []
    r = CliRunner().invoke(organize, cmd)
    assert r.exit_code == 0
    for nwbfile_name in dandi_organize_path.glob("**/*.nwb"):
        image_folder = nwbfile_name.with_suffix("")
        assert image_folder.exists()
        with NWBHDF5IO(str(nwbfile_name), "r", load_namespaces=True) as io:
            nwbfile = io.read()
            # get ExternalImage objects as dict(id=object_id, external_files=[])
            ext_file_objects = _get_image_series(nwbfile)
            for ext_file_ob in ext_file_objects:
                assert ext_file_ob["field"] == "data"
                for no, name in enumerate(ext_file_ob["external_files"]):
                    image_files_organized.append(name)
                    # Regression: the rewritten paths are DANDI/S3 keys,
                    # must use forward slashes even on Windows.
                    assert "\\" not in str(name)
                    # check if the paths are correctly named according to convention:
                    filename = Path(
                        f"{image_folder.name}/{ext_file_ob['id']}_external_file_{no}"
                    )
                    assert str(filename) == str(Path(name).with_suffix(""))
                    # check if the files exist( both in case of move/copy):
                    assert (image_folder.parent / name).exists()
    # check all image files are organized:
    assert len(image_files_list) == len(image_files_organized)


@pytest.mark.ai_generated
@mark_xfail_windows_python313_posixsubprocess
@pytest.mark.parametrize("video_files", [".avi", ".AVI"], indirect=True)
def test_video_organize_uppercase_extension(nwbfiles_video_unique: Path) -> None:
    # A camera-written ".AVI" must be organized like its lowercase counterpart instead of
    # being silently skipped, and the organized copy gets a lowercased extension.
    dandi_organize_path = nwbfiles_video_unique.parent / "dandi_organized"
    cmd = [
        "--files-mode",
        str(FileOperationMode.COPY),
        "--update-external-file-paths",
        "--media-files-mode",
        str(CopyMode.SYMLINK),
        "-d",
        str(dandi_organize_path),
        str(nwbfiles_video_unique),
    ]
    video_files_list = list((nwbfiles_video_unique.parent / "video_files").iterdir())
    video_files_organized = []
    r = CliRunner().invoke(organize, cmd)
    assert r.exit_code == 0
    for nwbfile_name in dandi_organize_path.glob("**/*.nwb"):
        vid_folder = nwbfile_name.with_suffix("")
        assert vid_folder.exists()
        with NWBHDF5IO(str(nwbfile_name), "r", load_namespaces=True) as io:
            ext_file_objects = _get_image_series(io.read())
            for ext_file_ob in ext_file_objects:
                for no, name in enumerate(ext_file_ob["external_files"]):
                    video_files_organized.append(name)
                    filename = Path(
                        f"{vid_folder.name}/{ext_file_ob['id']}_external_file_{no}"
                    )
                    assert str(filename) == str(Path(name).with_suffix(""))
                    assert Path(name).suffix == ".avi"
                    assert (vid_folder.parent / name).exists()
    assert len(video_files_list) == len(video_files_organized)


@pytest.mark.ai_generated
@mark_xfail_windows_python313_posixsubprocess
@pytest.mark.parametrize("image_mode,rc", [(CopyMode.COPY, 0), (CopyMode.MOVE, 1)])
def test_image_organize_common(
    image_mode: CopyMode, rc: int, nwbfiles_image_common: Path
) -> None:
    dandi_organize_path = nwbfiles_image_common.parent / "dandi_organized"
    cmd = [
        "--files-mode",
        "move",
        "--update-external-file-paths",
        "--media-files-mode",
        str(image_mode),
        "-d",
        str(dandi_organize_path),
        str(nwbfiles_image_common),
    ]
    r = CliRunner().invoke(organize, cmd)
    assert r.exit_code == rc


@pytest.mark.parametrize(
    "path,error_ids",
    [
        ("XCaMPgf/XCaMPgf_ANM471996_cell01.dat", []),
        ("sub-RAT123/sub-RAT123.nwb", []),
        ("sub-RAT123/sub-RAT123_desc-label.nwb", []),  # _desc- is supported now
        (
            "sub-RAT123/sub-RAT123_notsupported-irrelevant.nwb",
            ["DANDI.NON_DANDI_FILENAME"],
        ),
        ("sub-RAT123/sub-RAT124.nwb", ["DANDI.METADATA_MISMATCH_SUBJECT"]),
        ("sub-RAT124.nwb", ["DANDI.NON_DANDI_FOLDERNAME"]),
        ("foo/sub-RAT124.nwb", ["DANDI.NON_DANDI_FOLDERNAME"]),
        ("foo/sub-RAT123/sub-RAT124.nwb", ["DANDI.NON_DANDI_FOLDERNAME"]),
        ("sub-RAT123/foo/sub-RAT124.nwb", ["DANDI.NON_DANDI_FOLDERNAME"]),
        (
            "XCaMPgf/XCaMPgf_ANM471996_cell01.nwb",
            ["DANDI.NON_DANDI_FILENAME", "DANDI.NON_DANDI_FOLDERNAME"],
        ),
        ("sub-RAT123/XCaMPgf_ANM471996_cell01.nwb", ["DANDI.NON_DANDI_FILENAME"]),
        # BIDS labels, as produced by dandi organize now
        ("sub-fly+226/sub-fly+226_ses-day+1_probe-1+2_ecephys.nwb", []),
        # labels from older versions of dandi organize are valid, but not BIDS
        ("sub-fly-226/sub-fly-226_ses-day-1_ecephys.nwb", ["DANDI.NON_BIDS_LABEL"]),
        ("sub-Mouse 2054/sub-Mouse 2054.nwb", ["DANDI.NON_BIDS_LABEL"]),
    ],
)
def test_validate_organized_path(path: str, error_ids: list[str]) -> None:
    errors = validate_organized_path(path, Path("dummy"), Path("dummyset"))
    assert [e.id for e in errors] == error_ids


@pytest.mark.ai_generated
def test_validate_organized_path_non_bids_label() -> None:
    (error,) = validate_organized_path(
        "sub-fly-226/sub-fly-226_ses-1_desc-a+b.nwb", Path("dummy"), Path("dummyset")
    )
    assert error.severity is Severity.HINT
    assert error.message is not None
    assert "Not BIDS labels: sub-fly-226." in error.message


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "path,metadata,error_ids",
    [
        # labels matching metadata, as made by this and older versions
        (
            "sub-fly+226/sub-fly+226_ses-1.nwb",
            {"subject_id": "fly_226", "session_id": "1"},
            [],
        ),
        (
            "sub-fly-226/sub-fly-226_ses-1.nwb",
            {"subject_id": "fly_226", "session_id": "1"},
            [],
        ),
        ("sub-Mouse 2054/sub-Mouse 2054.nwb", {"subject_id": "Mouse 2054"}, []),
        # a label is not compared if absent from the name or the metadata
        ("sub-1/sub-1.nwb", {"subject_id": "1", "session_id": "x"}, []),
        ("sub-1/sub-1_ses-x.nwb", {"subject_id": "1"}, []),
        ("sub-1/sub-1.json", {"subject_id": "2"}, []),
        # mismatches, as in DANDI:001869 and DANDI:001677
        (
            "sub-fly-226/sub-fly-226_ses-1.nwb",
            {"subject_id": "fly_0", "session_id": "1"},
            ["DANDI.METADATA_MISMATCH_SUBJECT_ID"],
        ),
        (
            "sub-R2302/sub-R2302_ses-2.nwb",
            {"subject_id": "R23-02", "session_id": "1"},
            [
                "DANDI.METADATA_MISMATCH_SUBJECT_ID",
                "DANDI.METADATA_MISMATCH_SESSION_ID",
            ],
        ),
        # labels must not differ in case either
        (
            "sub-l691/sub-l691.nwb",
            {"subject_id": "L691"},
            ["DANDI.METADATA_MISMATCH_SUBJECT_ID"],
        ),
    ],
)
def test_validate_organized_path_metadata(
    path: str, metadata: dict, error_ids: list[str]
) -> None:
    errors = validate_organized_path_metadata(
        path, metadata, Path("dummy"), Path("dummyset")
    )
    assert [e.id for e in errors] == error_ids
    assert all(e.severity is Severity.WARNING for e in errors)


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "path,error_ids",
    [
        ("sub-mouse001/sub-mouse001_ses-session+id1.nwb", []),
        ("sub-mouse001/sub-mouse001_ses-session-id1.nwb", ["DANDI.NON_BIDS_LABEL"]),
        ("sub-mouse002/sub-mouse002.nwb", ["DANDI.METADATA_MISMATCH_SUBJECT_ID"]),
        (
            "sub-mouse001/sub-mouse001_ses-other.nwb",
            ["DANDI.METADATA_MISMATCH_SESSION_ID"],
        ),
    ],
)
def test_nwb_asset_layout_validation(
    simple2_nwb: Path, tmp_path: Path, path: str, error_ids: list[str]
) -> None:
    # simple2_nwb has subject_id "mouse001" and session_id "session_id1"
    (tmp_path / dandiset_metadata_file).write_text("{}\n")
    target = tmp_path / path
    target.parent.mkdir()
    shutil.copy(simple2_nwb, target)
    errors = dandi_file(target, tmp_path).get_validation_errors()
    assert [
        e.id for e in errors if e.origin == ORIGIN_VALIDATION_DANDI_LAYOUT
    ] == error_ids


@pytest.mark.ai_generated
@mark_xfail_windows_python313_posixsubprocess
@pytest.mark.parametrize(
    "existing, expected_session",
    [(None, "session+id1"), ("session_id1", "session-id1"), ("session-id1", None)],
)
def test_organize_required_field(
    simple1_nwb_metadata: dict[str, Any],
    simple2_nwb: Path,
    tmp_path: Path,
    existing: str | None,
    expected_session: str | None,
) -> None:
    (tmp_path / dandiset_metadata_file).write_text("{}\n")
    folder = tmp_path / "sub-mouse001"
    legacy = folder / "sub-mouse001_ses-session-id1_behavior.nwb"
    if existing:
        folder.mkdir()
        make_nwb_file(
            legacy,
            subject=Subject(subject_id="mouse001"),
            **dict[str, Any](
                simple1_nwb_metadata, identifier="previous", session_id=existing
            ),
        )
    r = CliRunner().invoke(
        organize,
        [
            "-f",
            "copy",
            "--dandiset-path",
            str(tmp_path),
            "--required-field=session_id",
            "--identity-check",
            "ambiguous",
            "inventory",
            "warn",
            str(simple2_nwb),
        ],
    )
    if expected_session is None:
        assert r.exit_code != 0
        assert "Conflicting session_id" in r.output + str(r.exception)
        assert list(folder.iterdir()) == [legacy]
        return
    assert r.exit_code == 0, (r.output, r.exception)
    expected = [
        tmp_path / dandiset_metadata_file,
        folder / f"sub-mouse001_ses-{expected_session}.nwb",
    ]
    if existing:
        expected.append(legacy)
    assert list_paths(tmp_path) == expected


@pytest.mark.ai_generated
@mark_xfail_windows_python313_posixsubprocess
@pytest.mark.parametrize("session", ["day.1", "day_1"])
def test_organize_dotted_session(
    simple1_nwb_metadata: dict[str, Any], tmp_path: Path, session: str
) -> None:
    root = tmp_path / "dataset"
    folder = root / "sub-X"
    folder.mkdir(parents=True)
    (root / dandiset_metadata_file).write_text("{}\n")
    old = folder / "sub-X_ses-day.1_behavior.nwb"
    incoming = tmp_path / "incoming.nwb"
    for path, value in [(old, "day.1"), (incoming, session)]:
        make_nwb_file(
            path,
            subject=Subject(subject_id="X"),
            **dict[str, Any](
                simple1_nwb_metadata, identifier=path.stem, session_id=value
            ),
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
            str(incoming),
        ],
    )
    if session == "day.1":
        assert result.exit_code == 0, (result.output, result.exception)
        assert set(folder.iterdir()) == {old, folder / "sub-X_ses-day.1.nwb"}
    else:
        assert result.exit_code != 0
        assert "Conflicting session_id" in result.output + str(result.exception)
        assert list(folder.iterdir()) == [old]


@pytest.mark.ai_generated
def test_format_metadata_load_failures() -> None:
    metadata_excs = [
        ({"path": "/data/ok.nwb"}, None),
        (
            {"path": "/data/bad.nwb"},
            (ValueError, "Date is missing timezone information", None),
        ),
    ]
    msg = format_metadata_load_failures(metadata_excs, 2)
    assert "Failed to load metadata for 1 out of 2 files:" in msg
    # the path and the actual reason are spelled out, not just the class name
    assert "/data/bad.nwb: ValueError: Date is missing timezone information" in msg
    # and the user is told where to look and what to run
    assert "log file" in msg
    assert "dandi --log-level DEBUG organize" in msg
    # files that loaded fine are not mentioned
    assert "/data/ok.nwb" not in msg


@pytest.mark.ai_generated
def test_format_metadata_load_failures_truncates() -> None:
    metadata_excs: list[tuple[dict, Any]] = [
        ({"path": f"/data/{i}.nwb"}, (ValueError, f"boom {i}", None))
        for i in range(MAX_METADATA_ERRORS_SHOWN + 3)
    ]
    msg = format_metadata_load_failures(metadata_excs, len(metadata_excs))
    assert msg.count("boom ") == MAX_METADATA_ERRORS_SHOWN
    assert "... and 3 more, see the log file" in msg


@pytest.mark.ai_generated
@mark_xfail_windows_python313_posixsubprocess
def test_organize_reports_metadata_exception_reason(
    simple2_nwb: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Regression test for https://github.com/dandi/dandi-cli/issues/1640 :
    # the warning used to only say which exception *types* occurred and that
    # details were available "at DEBUG level", without saying how to get them.
    caplog.set_level(logging.INFO, logger="dandi")

    def boom(path: Any, **kwargs: Any) -> NoReturn:
        raise ValueError("Date is missing timezone information")

    monkeypatch.setattr("dandi.metadata.nwb.get_metadata", boom)
    r = CliRunner().invoke(
        organize,
        [
            "--files-mode",
            "dry",
            "--invalid",
            "warn",
            "-d",
            str(tmp_path / "organized"),
            str(simple2_nwb),
        ],
    )
    assert r.exit_code == 0
    warnings = [rec[2] for rec in caplog.record_tuples if rec[1] == logging.WARNING]
    matching = [w for w in warnings if "Date is missing timezone information" in w]
    assert matching, f"reason not reported in warnings: {warnings}"
    assert str(simple2_nwb) in matching[0]
    assert "dandi --log-level DEBUG organize" in matching[0]


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "field,entity",
    [
        ("session_id", "ses"),
        ("tissue_sample_id", "tis"),
        ("slice_id", "slice"),
        ("cell_id", "cell"),
    ],
)
@pytest.mark.parametrize("subject,label", [("A", "A"), ("A_B", "A-B")])
def test_secondary_label_checks_original_subject(
    tmp_path: Path, field: str, entity: str, subject: str, label: str
) -> None:
    folder = tmp_path / f"sub-{label}"
    folder.mkdir()
    prior = folder / f"sub-{label}_{entity}-D-1.nwb"
    prior.touch()
    incoming = {"path": "new.nwb", "subject_id": subject, field: "D_1"}
    calls = []

    def lookup(path: Path) -> dict:
        calls.append(path)
        return {"subject_id": earlier, field: "D_1"}

    for earlier in (subject, "other"):
        calls.clear()
        labels = get_existing_labels(tmp_path)
        if earlier == subject:
            create_unique_filenames_from_metadata(
                [incoming], existing_labels=labels, lookup=lookup
            )
        else:
            with pytest.raises(OrganizeImpossibleError, match="subject_id"):
                create_unique_filenames_from_metadata(
                    [incoming], existing_labels=labels, lookup=lookup
                )
        assert calls == [prior]
