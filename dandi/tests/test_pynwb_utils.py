from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
from types import SimpleNamespace
from typing import Any, NoReturn
from unittest.mock import Mock

import h5py
import numpy as np
from pynwb import NWBHDF5IO, NWBFile, TimeSeries, read_nwb
import pytest
from pytest_mock import MockerFixture

from .._zarr_utils import is_nwb_zarr
from ..misctypes import RemoteReadableAsset
from ..pynwb_utils import (
    _get_image_series,
    _get_pynwb_metadata,
    _rename_pose_estimation_original_videos,
    _sanitize_nwb_version,
    get_neurodata_types,
    get_nwb_extensions,
    get_nwb_hed_versions,
    get_nwb_version,
    get_object_id,
    nwb_has_external_links,
    rename_nwb_external_files,
)
from ..pynwb_utils import validate as pynwb_validate


def test_pynwb_io(simple1_nwb: Path) -> None:
    # To verify that our dependencies spec is sufficient to avoid
    # stepping into known pynwb/hdmf issues
    with NWBHDF5IO(simple1_nwb, "r", load_namespaces=True) as reader:
        nwbfile = reader.read()
    assert repr(nwbfile)
    assert str(nwbfile)


def test_sanitize_nwb_version() -> None:
    def _nocall(*args: Any) -> NoReturn:
        raise AssertionError(f"Should have not been called. Was called with {args}")

    def assert_regex(regex: str) -> Callable[[str], None]:
        def search(v: str) -> None:
            assert re.search(regex, v)

        return search

    assert _sanitize_nwb_version("1.0.0", log=_nocall) == "1.0.0"
    assert _sanitize_nwb_version("NWB-1.0.0", log=_nocall) == "1.0.0"
    assert _sanitize_nwb_version("NWB-2.0.0", log=_nocall) == "2.0.0"
    assert (
        _sanitize_nwb_version(
            "NWB-2.1.0",
            log=assert_regex("^nwb_version 'NWB-2.1.0' starts with NWB- prefix,"),
        )
        == "2.1.0"
    )
    assert (
        _sanitize_nwb_version(
            "NWB-2.1.0",
            filename="/bu",
            log=assert_regex(
                "^File /bu: nwb_version 'NWB-2.1.0' starts with NWB- prefix,"
            ),
        )
        == "2.1.0"
    )


@pytest.mark.ai_generated
def test_rename_pose_estimation_original_videos() -> None:
    pose = SimpleNamespace(
        neurodata_type="PoseEstimation",
        original_videos=[
            b"camera\\raw.mp4",
            "https://example.com/remote.mp4",
            "other.mp4",
        ],
    )
    unrelated = SimpleNamespace(
        neurodata_type="OtherContainer", original_videos=["camera/raw.mp4"]
    )
    nwb = SimpleNamespace(objects={"pose": pose, "unrelated": unrelated})

    _rename_pose_estimation_original_videos(
        nwb,
        {"camera/raw.mp4": "sub-01/session-01/source.mp4"},
    )

    assert pose.original_videos == [
        "sub-01/session-01/source.mp4",
        "https://example.com/remote.mp4",
        "other.mp4",
    ]
    assert unrelated.original_videos == ["camera/raw.mp4"]


@pytest.mark.ai_generated
def test_rename_pose_estimation_original_videos_ignores_missing_values() -> None:
    missing = SimpleNamespace(neurodata_type="PoseEstimation")
    scalar = SimpleNamespace(
        neurodata_type="PoseEstimation", original_videos="camera/raw.mp4"
    )
    scalar_bytes = SimpleNamespace(
        neurodata_type="PoseEstimation", original_videos=b"camera/raw.mp4"
    )
    nwb = SimpleNamespace(objects={"missing": missing, "scalar": scalar})

    _rename_pose_estimation_original_videos(nwb, {})
    nwb.objects["scalar_bytes"] = scalar_bytes
    _rename_pose_estimation_original_videos(
        nwb, {"camera/raw.mp4": "sub-01/source.mp4"}
    )

    assert scalar.original_videos == "camera/raw.mp4"
    assert scalar_bytes.original_videos == b"camera/raw.mp4"


@pytest.mark.ai_generated
def test_rename_pose_estimation_original_videos_persists_hdf5(
    tmp_path: Path,
) -> None:
    filepath = tmp_path / "pose-videos.h5"
    string_type = h5py.string_dtype(encoding="utf-8")
    with h5py.File(filepath, "w") as f:
        f.create_dataset(
            "original_videos",
            data=np.asarray(["camera/raw.mp4", "camera/other.mp4"], dtype=string_type),
        )

    with h5py.File(filepath, "r+") as f:
        pose = SimpleNamespace(
            neurodata_type="PoseEstimation",
            original_videos=f["original_videos"],
        )
        nwb = SimpleNamespace(objects={"pose": pose})
        _rename_pose_estimation_original_videos(
            nwb,
            {"camera/raw.mp4": "sub-01/session-01/a-much-longer-source-name.mp4"},
        )

    with h5py.File(filepath) as f:
        assert f["original_videos"].asstr()[...].tolist() == [
            "sub-01/session-01/a-much-longer-source-name.mp4",
            "camera/other.mp4",
        ]


@pytest.mark.ai_generated
def test_rename_nwb_external_files_updates_pose_references(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    image_series = SimpleNamespace(
        object_id="image-series-id", external_file=["camera/raw.mp4"]
    )
    pose = SimpleNamespace(
        neurodata_type="PoseEstimation", original_videos=["camera/raw.mp4"]
    )
    nwb = SimpleNamespace(
        children=[image_series], objects={"image-series": image_series, "pose": pose}
    )
    io = mocker.MagicMock()
    io.__enter__.return_value.read.return_value = nwb
    nwb_io = mocker.patch("dandi.pynwb_utils.NWBHDF5IO", return_value=io)
    metadata = [
        {
            "path": "original.nwb",
            "dandi_path": "sub-01/sub-01.nwb",
            "external_file_objects": [
                {
                    "id": "image-series-id",
                    "external_files": ["camera/raw.mp4"],
                    "external_files_renamed": ["sub-01/camera-renamed.mp4"],
                }
            ],
        }
    ]

    rename_nwb_external_files(metadata, str(tmp_path))

    assert image_series.external_file == ["sub-01/camera-renamed.mp4"]
    assert pose.original_videos == ["sub-01/camera-renamed.mp4"]
    nwb_io.assert_called_once()
    assert Path(nwb_io.call_args.args[0]) == tmp_path / "sub-01" / "sub-01.nwb"
    assert nwb_io.call_args.kwargs == {"mode": "r+", "load_namespaces": True}


@pytest.mark.ai_generated
def test_rename_nwb_external_files_nwb_zarr(nwb_zarr_with_media: Path) -> None:
    """The paths of external media files are updated in an NWB file stored as
    Zarr (v3)"""

    def external_file_objects() -> list[dict]:
        nwbfile = read_nwb(path=str(nwb_zarr_with_media))
        try:
            return _get_image_series(nwbfile)
        finally:
            nwbfile.read_io.close()

    objects = external_file_objects()
    for ob in objects:
        ob["external_files_renamed"] = [
            PurePosixPath("renamed", f.name) for f in ob["external_files"]
        ]
    metadata = [
        {
            "path": str(nwb_zarr_with_media),
            "dandi_path": nwb_zarr_with_media.name,
            "external_file_objects": objects,
        }
    ]

    rename_nwb_external_files(metadata, str(nwb_zarr_with_media.parent))

    assert {ob["name"]: ob["external_files"] for ob in external_file_objects()} == {
        "video": [PurePosixPath("renamed/video.mp4")],
        "image": [PurePosixPath("renamed/image.png")],
    }


def test_nwb_has_external_links(tmp_path):
    # Create the base data
    start_time = datetime(2017, 4, 3, 11, tzinfo=timezone.utc)
    create_date = datetime(2017, 4, 15, 12, tzinfo=timezone.utc)
    data = np.arange(1000).reshape((100, 10))
    timestamps = np.arange(100)
    filename1 = tmp_path / "external1_example.nwb"
    filename4 = tmp_path / "external_linkdataset_example.nwb"

    # Create the first file
    nwbfile1 = NWBFile(
        session_description="demonstrate external files",
        identifier="NWBE1",
        session_start_time=start_time,
        file_create_date=create_date,
    )
    test_ts1 = TimeSeries(
        name="test_timeseries1", data=data, unit="SIunit", timestamps=timestamps
    )
    nwbfile1.add_acquisition(test_ts1)
    # Write the first file
    with NWBHDF5IO(filename1, "w") as io:
        io.write(nwbfile1)

    nwbfile4 = NWBFile(
        session_description="demonstrate external files",
        identifier="NWBE4",
        session_start_time=start_time,
        file_create_date=create_date,
    )

    # Get the first timeseries
    with NWBHDF5IO(filename1, "r") as io1:
        nwbfile1 = io1.read()
        timeseries_1_data = nwbfile1.get_acquisition("test_timeseries1").data

        # Create a new timeseries that links to our data
        test_ts4 = TimeSeries(
            name="test_timeseries4",
            data=timeseries_1_data,  # <-------
            unit="SIunit",
            timestamps=timestamps,
        )
        nwbfile4.add_acquisition(test_ts4)

        with NWBHDF5IO(filename4, "w") as io4:
            io4.write(nwbfile4, link_data=True)

    assert not nwb_has_external_links(filename1)
    assert nwb_has_external_links(filename4)


@pytest.mark.ai_generated
def test_get_nwb_extensions(tmp_path: Path) -> None:
    """Test extraction of NWB extensions from HDF5 specifications group."""
    h5path = tmp_path / "test.nwb"
    with h5py.File(h5path, "w") as f:
        specs = f.create_group("specifications")
        # Core namespaces should be excluded
        specs.create_group("core/2.7.0")
        specs.create_group("hdmf-common/1.8.0")
        specs.create_group("hdmf-experimental/0.5.0")
        # Latest version is taken, compared as versions and not as strings
        specs.create_group("ndx-ecog/0.9.0")
        specs.create_group("ndx-ecog/0.10.0")
        specs.create_group("ndx-events/0.3.0")
        # Unparsable versions are compared as strings
        specs.create_group("ndx-odd/beta")
        specs.create_group("ndx-odd/alpha")
        # Namespace without versions is ignored
        specs.create_group("ndx-empty")

    assert get_nwb_extensions(h5path) == {
        "ndx-ecog": "0.10.0",
        "ndx-events": "0.3.0",
        "ndx-odd": "beta",
    }


@pytest.mark.ai_generated
def test_get_nwb_extensions_no_specs(tmp_path: Path) -> None:
    """No specifications group returns empty dict."""
    h5path = tmp_path / "test.nwb"
    with h5py.File(h5path, "w") as f:
        f.attrs["nwb_version"] = "2.7.0"

    assert get_nwb_extensions(h5path) == {}


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "hed_schema_version, expected",
    [
        ("8.4.0", ["8.4.0"]),
        ("8.4.0,score_2.1.0", ["8.4.0", "score_2.1.0"]),
        ('["8.4.0", "sc:score_2.1.0"]', ["8.4.0", "sc:score_2.1.0"]),
        ("", []),
    ],
)
def test_get_nwb_hed_versions(
    tmp_path: Path, hed_schema_version: str, expected: list[str]
) -> None:
    """HED schema versions are read from ndx-hed's HedLabMetaData."""
    h5path = tmp_path / "test.nwb"
    with h5py.File(h5path, "w") as f:
        general = f.create_group("general")
        # Other lab metadata is ignored
        other = general.create_group("other")
        other.attrs["namespace"] = "ndx-other"
        other.attrs["neurodata_type"] = "OtherLabMetaData"
        other.attrs["hed_schema_version"] = "1.0.0"
        hed = general.create_group("hed_schema")
        hed.attrs["namespace"] = "ndx-hed"
        hed.attrs["neurodata_type"] = "HedLabMetaData"
        hed.attrs["hed_schema_version"] = hed_schema_version

    assert get_nwb_hed_versions(h5path) == expected


@pytest.mark.ai_generated
def test_get_nwb_hed_versions_zarr(tmp_path: Path) -> None:
    """HED schema versions are read from an NWB file stored as Zarr."""
    path = tmp_path / "test.nwb.zarr"
    assert get_nwb_hed_versions(tmp_path) == []
    for group, attributes in [
        ("", {}),
        ("general", {}),
        (
            "general/hed_schema",
            {
                "namespace": "ndx-hed",
                "neurodata_type": "HedLabMetaData",
                "hed_schema_version": "8.4.0,score_2.1.0",
            },
        ),
    ]:
        (path / group).mkdir(parents=True, exist_ok=True)
        (path / group / "zarr.json").write_text(
            json.dumps(
                {"zarr_format": 3, "node_type": "group", "attributes": attributes}
            )
        )
    assert get_nwb_hed_versions(path) == ["8.4.0", "score_2.1.0"]


@pytest.mark.ai_generated
def test_get_nwb_hed_versions_none(tmp_path: Path) -> None:
    """Files without ndx-hed HedLabMetaData declare no HED versions."""
    h5path = tmp_path / "test.nwb"
    with h5py.File(h5path, "w") as f:
        f.attrs["nwb_version"] = "2.7.0"
    assert get_nwb_hed_versions(h5path) == []
    with h5py.File(h5path, "a") as f:
        f.create_group("general/devices")
    assert get_nwb_hed_versions(h5path) == []


@pytest.mark.ai_generated
def test_get_pynwb_metadata_remote_asset(simple2_nwb: Path) -> None:
    """A remote asset is read from the file object that it opens"""
    fp = simple2_nwb.open("rb")
    readable = Mock(spec=RemoteReadableAsset)
    readable.open.return_value = fp
    assert _get_pynwb_metadata(readable) == _get_pynwb_metadata(simple2_nwb)
    assert fp.closed


@pytest.mark.ai_generated
def test_nwb_zarr(simple2_nwb_zarr: Path) -> None:
    """NWB files stored as Zarr are read like those in HDF5"""
    assert is_nwb_zarr(simple2_nwb_zarr)
    assert get_nwb_version(simple2_nwb_zarr)
    assert re.fullmatch(r"[0-9a-f-]{36}", get_object_id(simple2_nwb_zarr))
    assert "Subject" in get_neurodata_types(simple2_nwb_zarr)
    assert get_nwb_extensions(simple2_nwb_zarr) == {}
    assert not nwb_has_external_links(simple2_nwb_zarr)
    assert _get_pynwb_metadata(simple2_nwb_zarr)["subject_id"] == "mouse001"
    assert pynwb_validate(simple2_nwb_zarr) == []


@pytest.mark.ai_generated
@pytest.mark.parametrize("remote", [False, True])
def test_nwb_zarr_v2_groups(
    monkeypatch: pytest.MonkeyPatch, http_served_dir: tuple[Path, str], remote: bool
) -> None:
    """The groups of an NWB file stored as Zarr v2 are read from their JSON
    metadata, without zarr-python, which rejects the arrays of those written
    by hdmf-zarr < 0.14: from each group where the Zarr is local, and from the
    consolidated metadata where it is remote"""
    monkeypatch.setitem(sys.modules, "zarr", None)
    path = http_served_dir[0] / "zarr" / "0000"
    link = {"source": "../other.nwb.zarr", "path": "/acquisition/ts"}
    consolidated: dict[str, Any] = {"acquisition/ts/data/.zarray": {}}
    for group, attributes in [
        ("", {"nwb_version": "2.7.0", "object_id": "id", "neurodata_type": "NWBFile"}),
        ("acquisition", {}),
        ("acquisition/ts", {"neurodata_type": "TimeSeries", "zarr_link": [link]}),
        ("specifications", {}),
        ("specifications/ndx-example", {}),
        ("specifications/ndx-example/0.1.0", {}),
        ("specifications/ndx-example/0.2.0", {}),
    ]:
        (path / group).mkdir(parents=True, exist_ok=True)
        (path / group / ".zgroup").write_text(json.dumps({"zarr_format": 2}))
        consolidated[(PurePosixPath(group) / ".zgroup").as_posix()] = {"zarr_format": 2}
        if attributes:
            (path / group / ".zattrs").write_text(json.dumps(attributes))
            consolidated[(PurePosixPath(group) / ".zattrs").as_posix()] = attributes
    # An array is no group
    (path / "acquisition" / "ts" / "data").mkdir()
    (path / "acquisition" / "ts" / "data" / ".zarray").write_text("{}")
    (path / ".zmetadata").write_text(
        json.dumps({"zarr_consolidated_format": 1, "metadata": consolidated})
    )
    nwb: str | Path = f"{http_served_dir[1]}/zarr/0000/" if remote else path
    assert get_nwb_version(nwb) == "2.7.0"
    assert get_object_id(nwb) == "id"
    assert get_neurodata_types(nwb) == ["TimeSeries"]
    assert get_nwb_extensions(nwb) == {"ndx-example": "0.2.0"}
    assert get_nwb_hed_versions(nwb) == []
    assert nwb_has_external_links(nwb)


@pytest.mark.ai_generated
def test_remote_nwb_zarr(
    simple2_nwb_zarr: Path, http_served_dir: tuple[Path, str]
) -> None:
    """An NWB file stored as Zarr is read from its URL as from its directory"""
    pytest.importorskip("fsspec")
    # As in the bucket of the archive, where the URL does not end in ".zarr"
    shutil.copytree(simple2_nwb_zarr, http_served_dir[0] / "zarr" / "0000")
    url = f"{http_served_dir[1]}/zarr/0000/"
    assert is_nwb_zarr(url)
    for reader in (
        get_nwb_version,
        get_object_id,
        get_neurodata_types,
        get_nwb_extensions,
        get_nwb_hed_versions,
        nwb_has_external_links,
        _get_pynwb_metadata,
    ):
        assert reader(url) == reader(simple2_nwb_zarr)
