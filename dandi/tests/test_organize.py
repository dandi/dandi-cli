from __future__ import annotations

import logging
import os
import os.path as op
from pathlib import Path
import shutil
from typing import Any, NoReturn

from click.testing import CliRunner
import pynwb
from pynwb import NWBHDF5IO
import pytest
from pytest_mock import MockerFixture
import ruamel.yaml

from .xfail import mark_xfail_windows_python313_posixsubprocess
from ..cli.cmd_organize import organize
from ..consts import dandiset_metadata_file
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
from ..organize import organize as organize_paths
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


@pytest.mark.ai_generated
def test_detect_link_type_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """For a directory, links are tested with a file in it, and symlinks only
    if wanted"""
    tested: list[tuple[str, str]] = []
    monkeypatch.setattr(os, "symlink", lambda src, dest: tested.append(("sym", src)))
    monkeypatch.setattr(os, "link", lambda src, dest: tested.append(("hard", src)))
    srcdir = tmp_path / "src.nwb.zarr"
    (srcdir / "sub").mkdir(parents=True)
    (srcdir / "sub" / "file").touch()
    file = op.join(srcdir, "sub", "file")
    assert detect_link_type(srcdir, tmp_path) == "symlink"
    assert detect_link_type(srcdir, tmp_path, symlinks=False) == "hardlink"
    assert tested == [("sym", file), ("hard", file)]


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
        ("sub-RAT123/sub-RAT123.nwb.zarr", []),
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
def test_create_unique_filenames_from_metadata_nwb_zarr() -> None:
    """NWB files stored as Zarr keep their extension, with paths given as
    `Path`s too"""
    metadata = [
        {"path": Path("a", "x.nwb.zarr"), "subject_id": "1", "object_id": "a"},
        {"path": Path("b", "y.nwb"), "subject_id": "2", "object_id": "b"},
    ]
    assert [
        m["dandi_path"] for m in create_unique_filenames_from_metadata(metadata)
    ] == [
        op.join("sub-1", "sub-1.nwb.zarr"),
        op.join("sub-2", "sub-2.nwb"),
    ]


@pytest.mark.ai_generated
def test_find_nwb_paths(tmp_path: Path) -> None:
    """NWB files stored as Zarr are found, but not looked into, and a
    directory named like an NWB file is not one"""
    for p in ["a.nwb.zarr/inner.nwb", "sub/b.nwb", "d.txt"]:
        (tmp_path / p).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / p).touch()
    expected = [str(tmp_path / "a.nwb.zarr"), str(tmp_path / "sub" / "b.nwb")]
    assert sorted(find_nwb_paths(str(tmp_path))) == expected
    assert sorted(find_nwb_paths([tmp_path])) == expected
    (tmp_path / "sub" / "c.nwb").mkdir()
    assert sorted(find_nwb_paths(tmp_path)) == expected
    if os.name != "nt":
        # A symbolic link to a directory is ignored
        (tmp_path / "sub" / "e.nwb.zarr").symlink_to(tmp_path / "a.nwb.zarr")
        assert sorted(find_nwb_paths(tmp_path)) == expected


@pytest.mark.ai_generated
@mark_xfail_windows_python313_posixsubprocess
@pytest.mark.parametrize("mode", ["copy", "move", "hardlink", "auto", "symlink"])
def test_organize_nwb_zarr(simple2_nwb_zarr: Path, tmp_path: Path, mode: str) -> None:
    """NWB files stored as Zarr are organized like those in HDF5, but not as
    symlinks"""
    source = tmp_path / "source" / "simple2.nwb.zarr"
    shutil.copytree(simple2_nwb_zarr, source)
    dandiset = tmp_path / "dandiset"
    dandiset.mkdir()
    (dandiset / dandiset_metadata_file).write_text("{}\n")
    files_mode = FileOperationMode(mode)
    if files_mode is FileOperationMode.SYMLINK:
        with pytest.raises(ValueError, match="cannot be organized as symlinks"):
            organize_paths([str(source)], str(dandiset), files_mode=files_mode)
        return
    organize_paths([str(source)], str(dandiset), files_mode=files_mode)
    organized = dandiset / "sub-mouse001" / "sub-mouse001.nwb.zarr"
    assert organized.is_dir() and not organized.is_symlink()
    assert source.exists() is (files_mode is not FileOperationMode.MOVE)
    assert get_object_id(organized) == get_object_id(simple2_nwb_zarr)


@pytest.mark.ai_generated
@mark_xfail_windows_python313_posixsubprocess
def test_organize_nwb_zarr_external_files(
    nwb_zarr_with_media: Path, tmp_path: Path
) -> None:
    """The paths of external media files are updated in an NWB file stored as
    Zarr, as in one stored as HDF5, and have to be"""
    dandiset = tmp_path / "dandiset"
    dandiset.mkdir()
    (dandiset / dandiset_metadata_file).write_text("{}\n")
    with pytest.raises(ValueError, match="--update-external-file-paths option not"):
        organize_paths(
            [str(nwb_zarr_with_media)],
            str(dandiset),
            files_mode=FileOperationMode.COPY,
        )
    organize_paths(
        [str(nwb_zarr_with_media)],
        str(dandiset),
        files_mode=FileOperationMode.COPY,
        update_external_file_paths=True,
        media_files_mode=CopyMode.COPY,
    )
    (organized,) = (dandiset / "sub-mouse001").glob("*.nwb.zarr")
    media_folder = organized.name.removesuffix(".nwb.zarr")
    nwbfile = pynwb.read_nwb(path=str(organized))
    try:
        objects = _get_image_series(nwbfile)
    finally:
        nwbfile.read_io.close()
    assert sorted(ob["name"] for ob in objects) == ["image", "video"]
    for ob in objects:
        (name,) = ob["external_files"]
        assert name.parent.name == media_folder
        assert name.stem == f"{ob['id']}_external_file_0"
        assert (organized.parent / name).is_file()


@pytest.mark.ai_generated
def test_organize_nwb_zarr_v2_external_files(
    mocker: MockerFixture, nwb_zarr_with_media: Path, tmp_path: Path
) -> None:
    """--update-external-file-paths refuses NWB files stored as Zarr v2, which
    hdmf-zarr only reads, before organizing anything"""
    # hdmf-zarr >= 0.14 cannot write Zarr v2
    mocker.patch("dandi.files.zarr.get_zarr_format_version", return_value="2")
    dandiset = tmp_path / "dandiset"
    dandiset.mkdir()
    (dandiset / dandiset_metadata_file).write_text("{}\n")
    with pytest.raises(NotImplementedError, match="Zarr v2"):
        organize_paths(
            [str(nwb_zarr_with_media)],
            str(dandiset),
            files_mode=FileOperationMode.COPY,
            update_external_file_paths=True,
            media_files_mode=CopyMode.COPY,
        )
    assert [p.name for p in dandiset.iterdir()] == [dandiset_metadata_file]
