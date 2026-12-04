from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
import os.path as op
from pathlib import Path
import shutil
from typing import Any, NoReturn

from click.testing import CliRunner, Result
from pynwb import NWBHDF5IO, NWBFile
from pynwb.file import Subject
from pynwb.image import ImageSeries
import pytest
import ruamel.yaml

from .xfail import mark_xfail_windows_python313_posixsubprocess
from ..cli.cmd_organize import organize
from ..consts import dandiset_metadata_file
from ..files import ZarrAsset, find_dandi_files
from ..organize import (
    MAX_METADATA_ERRORS_SHOWN,
    CopyMode,
    FileOperationMode,
    _sanitize_value,
    create_dataset_yml_template,
    create_unique_filenames_from_metadata,
    detect_link_type,
    find_nwb_paths,
    format_metadata_load_failures,
    get_obj_id,
)
from ..organize import organize as organize_
from ..organize import populate_dataset_yml, validate_organized_path
from ..pynwb_utils import _get_image_series, copy_nwb_file, get_object_id
from ..utils import find_files, list_paths, on_windows, yaml_load


def test_sanitize_value() -> None:
    # . is not sanitized in extension but elsewhere
    assert _sanitize_value("_.ext", "extension") == "-.ext"
    assert _sanitize_value("_.ext", "unrelated") == "--ext"
    assert _sanitize_value("A;B", "unrelated") == "A-B"
    # no spaces or tabs please
    assert _sanitize_value("A B\t C", "unrelated") == "A-B--C"
    assert _sanitize_value("A;B,C", "unrelated") == "A-B-C"
    assert _sanitize_value("A\\/B", "unrelated") == "A--B"
    assert _sanitize_value("A\"'B", "unrelated") == "A--B"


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


@pytest.mark.ai_generated
def test_create_unique_filenames_from_metadata_paths() -> None:
    """The extension of NWB files and NWB files stored as Zarr is kept, whether
    their paths are str or Path"""
    base: dict[str, Any] = dict(subject_id="1", session_id="2")
    metadata: list[dict[str, Any]] = [
        dict(path=Path("a", "1.nwb"), **base),
        dict(path="b/2.nwb.zarr", subject_id="2", session_id="3"),
        dict(path=Path("c", "3.nwb.zarr"), subject_id="3", session_id="4"),
    ]
    assert [
        m["dandi_path"] for m in create_unique_filenames_from_metadata(metadata)
    ] == [
        op.join("sub-1", "sub-1_ses-2.nwb"),
        op.join("sub-2", "sub-2_ses-3.nwb.zarr"),
        op.join("sub-3", "sub-3_ses-4.nwb.zarr"),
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
    ],
)
def test_validate_organized_path(path: str, error_ids: list[str]) -> None:
    errors = validate_organized_path(path, Path("dummy"), Path("dummyset"))
    assert [e.id for e in errors] == error_ids


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "path,error_ids",
    [
        ("sub-RAT123/sub-RAT123_desc-label.nwb.zarr", []),
        ("sub-RAT123/sub-RAT124.nwb.zarr", ["DANDI.METADATA_MISMATCH_SUBJECT"]),
        ("foo/sub-RAT123.nwb.zarr", ["DANDI.NON_DANDI_FOLDERNAME"]),
        ("sub-RAT123/XCaMPgf_ANM471996.nwb.zarr", ["DANDI.NON_DANDI_FILENAME"]),
        # Not NWB
        ("sub-RAT123/sub-RAT123.zarr", []),
    ],
)
def test_validate_organized_path_nwb_zarr(path: str, error_ids: list[str]) -> None:
    errors = validate_organized_path(path, Path("dummy"), Path("dummyset"))
    assert [e.id for e in errors] == error_ids


@mark_xfail_windows_python313_posixsubprocess
def test_organize_required_field(simple2_nwb: Path, tmp_path: Path) -> None:
    (tmp_path / dandiset_metadata_file).write_text("{}\n")
    r = CliRunner().invoke(
        organize,
        [
            "-f",
            "copy",
            "--dandiset-path",
            str(tmp_path),
            "--required-field=session_id",
            str(simple2_nwb),
        ],
    )
    assert r.exit_code == 0
    assert list_paths(tmp_path) == [
        tmp_path / dandiset_metadata_file,
        tmp_path / "sub-mouse001" / "sub-mouse001_ses-session-id1.nwb",
    ]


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
def test_find_nwb_paths(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    for d in ("a.nwb.zarr/acquisition", "sub/b.nwb.zarr", "sub/c.nwb"):
        (tmp_path / d).mkdir(parents=True)
    for f in (
        "a.nwb.zarr/zarr.json",
        # Not looked for within an NWB file stored as Zarr
        "a.nwb.zarr/acquisition/inner.nwb",
        "sub/b.nwb.zarr/zarr.json",
        "sub/c.nwb/zarr.json",
        "sub/c.nwb/inner.nwb",
        "sub/d.nwb",
        # A file is not an NWB file stored as Zarr
        "sub/e.nwb.zarr",
        "sub/f.txt",
    ):
        (tmp_path / f).write_text("")
    assert sorted(find_nwb_paths([tmp_path])) == [
        str(tmp_path / "a.nwb.zarr"),
        str(tmp_path / "sub" / "b.nwb.zarr"),
        str(tmp_path / "sub" / "d.nwb"),
    ]
    assert "c.nwb: ignoring directory named like an NWB file" in caplog.text
    # Given directly
    assert find_nwb_paths(
        [tmp_path / "a.nwb.zarr", f"{tmp_path / 'sub' / 'b.nwb.zarr'}/"]
    ) == [str(tmp_path / "a.nwb.zarr"), str(tmp_path / "sub" / "b.nwb.zarr")]
    caplog.clear()
    assert find_nwb_paths([tmp_path / "sub" / "c.nwb"]) == []
    assert "c.nwb: ignoring directory named like an NWB file" in caplog.text
    # A single path, as find_files() takes, which organize() was given
    for single in (tmp_path / "sub", str(tmp_path / "sub")):
        assert sorted(find_nwb_paths(single)) == [
            str(tmp_path / "sub" / "b.nwb.zarr"),
            str(tmp_path / "sub" / "d.nwb"),
        ]
    # Symbolic links to directories are ignored, as by `dandi upload`
    try:
        (tmp_path / "sub" / "g.nwb.zarr").symlink_to(tmp_path / "a.nwb.zarr")
    except OSError:
        pytest.skip("Symlinks not supported")
    caplog.clear()
    assert str(tmp_path / "sub" / "g.nwb.zarr") not in find_nwb_paths([tmp_path])
    assert "Ignoring unsupported symbolic link to directory" in caplog.text


def _organize_nwb_zarr(nwb_zarr: Path, tmp_path: Path, mode: str) -> Result:
    """Organize a copy of ``nwb_zarr`` into a new Dandiset at
    :file:`tmp_path/dandiset`, with ``--files-mode mode``"""
    source = tmp_path / "source" / nwb_zarr.name
    shutil.copytree(nwb_zarr, source)
    dandiset_path = tmp_path / "dandiset"
    dandiset_path.mkdir()
    (dandiset_path / dandiset_metadata_file).write_text("{}\n")
    return CliRunner().invoke(
        organize,
        ["-f", mode, "--dandiset-path", str(dandiset_path), str(source.parent)],
    )


@pytest.mark.ai_generated
@mark_xfail_windows_python313_posixsubprocess
@pytest.mark.parametrize("mode", ["copy", "move", "hardlink", "auto"])
def test_organize_nwb_zarr(simple2_nwb_zarr: Path, tmp_path: Path, mode: str) -> None:
    """An NWB file stored as Zarr is organized into a directory, which is not
    a symlink (even in auto mode), so that it is uploaded"""
    if mode == "hardlink":
        (tmp_path / "link-test").touch()
        try:
            os.link(tmp_path / "link-test", tmp_path / "link-test2")
        except OSError:
            pytest.skip("Hard links not supported")
    r = _organize_nwb_zarr(simple2_nwb_zarr, tmp_path, mode)
    assert r.exit_code == 0, r.output
    dandiset_path = tmp_path / "dandiset"
    organized = dandiset_path / "sub-mouse001" / "sub-mouse001.nwb.zarr"
    source = tmp_path / "source" / simple2_nwb_zarr.name
    assert organized.is_dir()
    assert not organized.is_symlink()
    assert source.exists() is (mode != "move")
    # zarr.json for Zarr v3, .zgroup for v2
    root_meta = "zarr.json" if (organized / "zarr.json").exists() else ".zgroup"
    if mode == "hardlink":
        assert os.path.samefile(organized / root_meta, source / root_meta)
    elif mode == "copy":
        assert not os.path.samefile(organized / root_meta, source / root_meta)
    assert get_object_id(organized) == get_object_id(simple2_nwb_zarr)
    (asset,) = find_dandi_files(dandiset_path, dandiset_path=dandiset_path)
    assert isinstance(asset, ZarrAsset) and asset.is_nwb
    assert asset.path == "sub-mouse001/sub-mouse001.nwb.zarr"


@pytest.mark.ai_generated
@mark_xfail_windows_python313_posixsubprocess
def test_organize_nwb_zarr_relative_paths(
    simple2_nwb_zarr: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In auto mode, an NWB file stored as Zarr given by a relative path is not
    symlinked either"""
    monkeypatch.chdir(tmp_path)
    r = _organize_nwb_zarr(simple2_nwb_zarr, Path(), "auto")
    assert r.exit_code == 0, r.output
    organized = tmp_path / "dandiset" / "sub-mouse001" / "sub-mouse001.nwb.zarr"
    assert organized.is_dir()
    assert not organized.is_symlink()


@pytest.mark.ai_generated
@mark_xfail_windows_python313_posixsubprocess
def test_organize_nwb_zarr_symlink(simple2_nwb_zarr: Path, tmp_path: Path) -> None:
    """NWB files stored as Zarr are not symlinked, which upload would ignore"""
    r = _organize_nwb_zarr(simple2_nwb_zarr, tmp_path, "symlink")
    assert r.exit_code != 0
    assert "cannot be organized as symlinks" in r.output
    assert not (tmp_path / "dandiset" / "sub-mouse001").exists()


@pytest.mark.ai_generated
def test_organize_nwb_zarr_external_files(tmp_path: Path) -> None:
    """Organizing NWB files stored as Zarr which refer to external media files
    is refused before anything is done"""
    hdmf_zarr = pytest.importorskip("hdmf_zarr", minversion="0.14")
    nwbfile = NWBFile(
        session_description="d",
        identifier="id",
        session_start_time=datetime(2020, 1, 1, tzinfo=timezone.utc),
        subject=Subject(subject_id="mouse001", species="Mus musculus", sex="M"),
    )
    nwbfile.add_acquisition(
        ImageSeries(
            name="video",
            external_file=["video.mp4"],
            starting_frame=[0],
            format="external",
            timestamps=[0.0, 1.0],
        )
    )
    nwb_zarr = tmp_path / "source" / "video.nwb.zarr"
    with hdmf_zarr.NWBZarrIO(str(nwb_zarr), mode="w") as io:
        io.write(nwbfile)
    dandiset_path = tmp_path / "dandiset"
    for update_external_file_paths in (False, True):
        with pytest.raises(NotImplementedError, match="external media files"):
            organize_(
                [str(nwb_zarr)],
                dandiset_path=str(dandiset_path),
                files_mode=FileOperationMode.COPY,
                update_external_file_paths=update_external_file_paths,
            )
        assert not dandiset_path.exists()
