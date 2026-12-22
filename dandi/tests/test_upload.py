from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
from shutil import copyfile, rmtree
from time import monotonic, sleep
from typing import Any
from unittest.mock import Mock
from urllib.parse import urlparse

import anys
import numpy as np
import pynwb
import pytest
from pytest_mock import MockerFixture
import requests
import responses
import zarr

from dandi.tests.test_bids_validator_deno.test_validator import mock_bids_validate

from .fixtures import SampleDandiset, bulk_delete_supported, sweep_embargo
from .test_helpers import assert_dirtrees_eq, make_zarr_pending
from .. import dandiapi
from ..consts import (
    DOWNLOAD_SUFFIX,
    ZARR_MIME_TYPE,
    EmbargoStatus,
    SyncMode,
    dandiset_metadata_file,
)
from ..dandiapi import (
    AssetType,
    RemoteBlobAsset,
    RemoteDandiset,
    RemoteZarrAsset,
    RESTFullAPIClient,
)
from ..dandiset import Dandiset
from ..download import download
from ..exceptions import BulkDeleteUnsupportedError, NotFoundError, UploadError
from ..files import LocalFileAsset
from ..files import zarr as zarr_files
from ..files.zarr import ZarrAsset, _is_published_zarr
from ..pynwb_utils import make_nwb_file
from ..upload import UploadExisting, UploadValidation, _ensure_bidsignore_entry
from ..utils import list_paths, yaml_dump


def test_upload_download(
    new_dandiset: SampleDandiset, organized_nwb_dir: Path, tmp_path: Path
) -> None:
    d = new_dandiset.dandiset
    dspath = new_dandiset.dspath
    (nwb_file,) = (
        p for p in list_paths(organized_nwb_dir) if p.name != dandiset_metadata_file
    )
    assert nwb_file.suffix == ".nwb"
    parent, name = nwb_file.relative_to(organized_nwb_dir).parts
    (dspath / parent).mkdir()
    copyfile(nwb_file, dspath / parent / name)
    new_dandiset.upload()
    # The uploaded asset's metadata is derived from a ``BareAsset``, but it must
    # be uploaded and stored with a ``schemaKey`` of `"Asset"`
    (asset,) = d.get_assets()
    assert asset.get_raw_metadata()["schemaKey"] == "Asset"
    download(d.version_api_url, tmp_path)
    assert list_paths(tmp_path) == [
        tmp_path / d.identifier / dandiset_metadata_file,
        tmp_path / d.identifier / parent / name,
    ]


def test_upload_dandiset_metadata(new_dandiset: SampleDandiset) -> None:
    # For now let's "manually" populate dandiset.yaml in that downloaded location
    # which is missing due to https://github.com/dandi/dandi-api/issues/63
    d = new_dandiset.dandiset
    dspath = new_dandiset.dspath
    ds_orig = Dandiset(dspath)
    ds_metadata = ds_orig.metadata
    assert ds_metadata is not None
    ds_metadata["description"] = "very long"
    ds_metadata["name"] = "shorty"
    (dspath / dandiset_metadata_file).write_text(yaml_dump(ds_metadata))
    new_dandiset.upload(
        paths=[dspath / dandiset_metadata_file], upload_dandiset_metadata=True
    )
    d.refresh()
    assert d.version.name == "shorty"


def test_upload_extant_existing(
    mocker: MockerFixture, text_dandiset: SampleDandiset
) -> None:
    iter_upload_spy = mocker.spy(LocalFileAsset, "iter_upload")
    with pytest.raises(FileExistsError):
        text_dandiset.upload(existing=UploadExisting.ERROR)
    iter_upload_spy.assert_not_called()


def test_upload_extant_skip(
    mocker: MockerFixture, text_dandiset: SampleDandiset
) -> None:
    iter_upload_spy = mocker.spy(LocalFileAsset, "iter_upload")
    text_dandiset.upload(existing=UploadExisting.SKIP)
    iter_upload_spy.assert_not_called()


@pytest.mark.parametrize("existing", [UploadExisting.OVERWRITE, UploadExisting.REFRESH])
def test_upload_extant_eq_overwrite(
    existing: UploadExisting, mocker: MockerFixture, text_dandiset: SampleDandiset
) -> None:
    iter_upload_spy = mocker.spy(LocalFileAsset, "iter_upload")
    text_dandiset.upload(existing=existing)
    iter_upload_spy.assert_not_called()


@pytest.mark.parametrize("existing", [UploadExisting.OVERWRITE, UploadExisting.REFRESH])
def test_upload_extant_neq_overwrite(
    existing: UploadExisting,
    mocker: MockerFixture,
    text_dandiset: SampleDandiset,
    tmp_path: Path,
) -> None:
    (text_dandiset.dspath / "file.txt").write_text("This is different text.\n")
    iter_upload_spy = mocker.spy(LocalFileAsset, "iter_upload")
    text_dandiset.upload(existing=existing)
    iter_upload_spy.assert_called()
    download(text_dandiset.dandiset.version_api_url, tmp_path)
    assert (
        tmp_path / text_dandiset.dandiset_id / "file.txt"
    ).read_text() == "This is different text.\n"


def test_upload_extant_old_refresh(
    mocker: MockerFixture, text_dandiset: SampleDandiset
) -> None:
    (text_dandiset.dspath / "file.txt").write_text("This is different text.\n")
    os.utime(text_dandiset.dspath / "file.txt", times=(0, 0))
    iter_upload_spy = mocker.spy(LocalFileAsset, "iter_upload")
    text_dandiset.upload(existing=UploadExisting.REFRESH)
    iter_upload_spy.assert_not_called()


def test_upload_extant_force(
    mocker: MockerFixture, text_dandiset: SampleDandiset
) -> None:
    iter_upload_spy = mocker.spy(LocalFileAsset, "iter_upload")
    text_dandiset.upload(existing=UploadExisting.FORCE)
    iter_upload_spy.assert_called()


@pytest.mark.parametrize(
    "contents",
    [
        pytest.param(
            b"",
            marks=pytest.mark.xfail(
                reason="https://github.com/dandi/dandi-api/issues/168"
            ),
        ),
        b"x",
    ],
)
def test_upload_download_small_file(
    contents: bytes, new_dandiset: SampleDandiset, tmp_path: Path
) -> None:
    d = new_dandiset.dandiset
    dandiset_id = d.identifier
    dspath = new_dandiset.dspath
    (dspath / "file.txt").write_bytes(contents)
    new_dandiset.upload(allow_any_path=True)
    download(d.version_api_url, tmp_path)
    assert list_paths(tmp_path) == [
        tmp_path / dandiset_id / dandiset_metadata_file,
        tmp_path / dandiset_id / "file.txt",
    ]
    assert (tmp_path / dandiset_id / "file.txt").read_bytes() == contents


@sweep_embargo
@pytest.mark.parametrize("confirm", [True, False])
def test_upload_sync(
    confirm: bool, mocker: MockerFixture, text_dandiset: SampleDandiset, embargo: bool
) -> None:
    (text_dandiset.dspath / "file.txt").unlink()
    confirm_mock = mocker.patch("click.confirm", return_value=confirm)
    text_dandiset.upload(sync=True)
    confirm_mock.assert_called_with("Delete 1 asset on server?")
    if confirm:
        with pytest.raises(NotFoundError):
            text_dandiset.dandiset.get_asset_by_path("file.txt")
    else:
        text_dandiset.dandiset.get_asset_by_path("file.txt")


def test_upload_sync_folder(
    mocker: MockerFixture, text_dandiset: SampleDandiset
) -> None:
    (text_dandiset.dspath / "file.txt").unlink()
    (text_dandiset.dspath / "subdir2" / "banana.txt").unlink()
    confirm_mock = mocker.patch("click.confirm", return_value=True)
    text_dandiset.upload(paths=[text_dandiset.dspath / "subdir2"], sync=True)
    confirm_mock.assert_called_with("Delete 1 asset on server?")
    text_dandiset.dandiset.get_asset_by_path("file.txt")
    with pytest.raises(NotFoundError):
        text_dandiset.dandiset.get_asset_by_path("subdir2/banana.txt")


@pytest.mark.ai_generated
def test_upload_sync_do(mocker: MockerFixture, text_dandiset: SampleDandiset) -> None:
    (text_dandiset.dspath / "file.txt").unlink()
    confirm_mock = mocker.patch("click.confirm")
    text_dandiset.upload(sync=SyncMode.DO)
    confirm_mock.assert_not_called()
    with pytest.raises(NotFoundError):
        text_dandiset.dandiset.get_asset_by_path("file.txt")


@pytest.mark.ai_generated
def test_upload_sync_multiple_batches(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
    text_dandiset: SampleDandiset,
) -> None:
    monkeypatch.setattr(dandiapi, "BULK_DELETE_BATCH_SIZE", 2)
    for p in ["file.txt", "subdir1/apple.txt", "subdir2/banana.txt"]:
        (text_dandiset.dspath / p).unlink()
    supported = bulk_delete_supported(text_dandiset.dandiset)
    post_spy = mocker.spy(RESTFullAPIClient, "post")
    delete_spy = mocker.spy(RESTFullAPIClient, "delete")
    with caplog.at_level(logging.INFO, logger="dandi"):
        text_dandiset.upload(sync=SyncMode.DO)
    bulk_delete_calls = [
        c for c in post_spy.call_args_list if c.args[1].endswith("/bulk-delete/")
    ]
    if supported:
        # One bulk deletion request per batch
        assert len(bulk_delete_calls) == 2
        assert delete_spy.call_count == 0
    else:
        # The bulk deletion endpoint is only tried for the first batch, after
        # which the assets are deleted one at a time
        assert len(bulk_delete_calls) == 1
        assert delete_spy.call_count == 3
    assert [a.path for a in text_dandiset.dandiset.get_assets()] == [
        "subdir2/coconut.txt"
    ]
    assert "Deleted 3 assets on server" in caplog.messages


@pytest.mark.ai_generated
def test_upload_sync_asset_deleted_concurrently(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
    text_dandiset: SampleDandiset,
) -> None:
    (text_dandiset.dspath / "file.txt").unlink()
    (text_dandiset.dspath / "subdir2" / "banana.txt").unlink()
    gone = text_dandiset.dandiset.get_asset_by_path("file.txt")

    def confirm(_msg: str) -> bool:
        # Confirmation is requested after the assets to delete have been
        # determined, so delete one of them in the meantime
        gone.delete()
        return True

    mocker.patch("click.confirm", side_effect=confirm)
    with caplog.at_level(logging.INFO, logger="dandi"):
        text_dandiset.upload(sync=True)
    assert sorted(a.path for a in text_dandiset.dandiset.get_assets()) == [
        "subdir1/apple.txt",
        "subdir2/coconut.txt",
    ]
    assert "Deleted 1 asset on server" in caplog.messages
    assert "Skipped 1 asset already absent from server" in caplog.messages
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.ai_generated
def test_upload_sync_fallback(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
    text_dandiset: SampleDandiset,
) -> None:
    """`upload --sync` deletes assets one at a time on a server without bulk
    deletion, skipping those already absent"""
    monkeypatch.setattr(dandiapi, "BULK_DELETE_BATCH_SIZE", 2)
    # Simulate a server that does not support bulk deletion
    bulk_delete = mocker.patch.object(
        RemoteDandiset,
        "_bulk_delete_assets",
        side_effect=BulkDeleteUnsupportedError("no bulk deletion"),
    )
    for p in ["file.txt", "subdir1/apple.txt", "subdir2/banana.txt"]:
        (text_dandiset.dspath / p).unlink()
    dandiset = text_dandiset.dandiset
    gone = dandiset.get_asset_by_path("subdir1/apple.txt")

    def confirm(_msg: str) -> bool:
        # Confirmation is requested after the assets to delete have been
        # determined, so delete one of them in the meantime
        dandiset.client.delete(f"{dandiset.version_api_path}assets/{gone.identifier}/")
        return True

    mocker.patch("click.confirm", side_effect=confirm)
    delete_spy = mocker.spy(RESTFullAPIClient, "delete")
    with caplog.at_level(logging.INFO, logger="dandi"):
        text_dandiset.upload(sync=True)
    # The bulk deletion endpoint is only tried for the first batch, after which
    # all assets are deleted one at a time (the spy also records the deletion
    # in `confirm()`)
    assert bulk_delete.call_count == 1
    assert delete_spy.call_count == 4
    assert [a.path for a in dandiset.get_assets()] == ["subdir2/coconut.txt"]
    assert "Deleted 2 assets on server" in caplog.messages
    assert "Skipped 1 asset already absent from server" in caplog.messages
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.ai_generated
def test_upload_bids_invalid(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
    bids_dandiset_invalid: SampleDandiset,
    tmp_path: Path,
) -> None:
    iter_upload_spy = mocker.spy(LocalFileAsset, "iter_upload")
    validation_log = tmp_path / "upload_validation.jsonl"
    with pytest.raises(UploadError):
        bids_dandiset_invalid.upload(
            existing=UploadExisting.FORCE,
            validation_log_path=validation_log,
        )
    # Only the .bidsignore that upload itself creates, and which is valid on its
    # own, may get uploaded (if it comes before the first invalid asset)
    assert {call.args[0].path for call in iter_upload_spy.call_args_list} <= {
        ".bidsignore"
    }
    assert (
        f"Use `dandi validate --load {validation_log}` to review the saved results."
        in caplog.text
    )
    # Does validation ignoring work?
    bids_dandiset_invalid.upload(
        existing=UploadExisting.FORCE, validation=UploadValidation.IGNORE
    )
    iter_upload_spy.assert_called()
    # Check existence of assets:
    dandiset = bids_dandiset_invalid.dandiset
    dandiset.get_asset_by_path("dataset_description.json")


def test_upload_bids_validation_ignore(
    mocker: MockerFixture, bids_dandiset: SampleDandiset
) -> None:
    iter_upload_spy = mocker.spy(LocalFileAsset, "iter_upload")
    bids_dandiset.upload(
        existing=UploadExisting.FORCE, validation=UploadValidation.IGNORE
    )
    # Check whether upload was run
    iter_upload_spy.assert_called()
    # Check existence of assets:
    dandiset = bids_dandiset.dandiset
    # file we created?
    dandiset.get_asset_by_path("CHANGES")
    # BIDS descriptor file?
    dandiset.get_asset_by_path("dataset_description.json")
    # actual data file?
    dandiset.get_asset_by_path("sub-Sub1/anat/sub-Sub1_T1w.nii.gz")
    # .bidsignore file?
    dandiset.get_asset_by_path(".bidsignore")


def test_upload_bids_metadata(
    bids_dandiset: SampleDandiset, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Test the uploading of metadata of a dataset at
        https://github.com/bids-standard/bids-examples
    """
    from dandi.files import bids

    monkeypatch.setattr(bids, "bids_validate", mock_bids_validate)

    bids_dandiset.upload(existing=UploadExisting.FORCE)
    dandiset = bids_dandiset.dandiset
    # Automatically check all files, heuristic should remain very BIDS-stable
    for asset in dandiset.get_assets(order="path"):
        apath = asset.path
        if "sub-" in apath:
            metadata = dandiset.get_asset_by_path(apath).get_metadata()
            # Hard-coded check for the subject identifier set in the fixture:
            assert metadata.wasAttributedTo is not None
            assert metadata.wasAttributedTo[0].identifier == "Sub1"


def test_upload_bids(
    mocker: MockerFixture,
    bids_dandiset: SampleDandiset,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Test the uploading of a dataset at
        https://github.com/bids-standard/bids-examples
    """
    from dandi.files import bids

    monkeypatch.setattr(bids, "bids_validate", mock_bids_validate)

    iter_upload_spy = mocker.spy(LocalFileAsset, "iter_upload")
    bids_dandiset.upload(existing=UploadExisting.FORCE)
    # Check whether upload was run
    iter_upload_spy.assert_called()
    # Check existence of assets:
    dandiset = bids_dandiset.dandiset
    # file we created?
    dandiset.get_asset_by_path("README")
    # BIDS descriptor file?
    dandiset.get_asset_by_path("dataset_description.json")
    # actual data file?
    dandiset.get_asset_by_path("sub-Sub1/anat/sub-Sub1_T1w.nii.gz")
    # .bidsignore file should be uploaded automatically
    dandiset.get_asset_by_path(".bidsignore")


def test_upload_bids_non_nwb_file(bids_dandiset: SampleDandiset) -> None:
    bids_dandiset.upload([bids_dandiset.dspath / "README"])
    assert [asset.path for asset in bids_dandiset.dandiset.get_assets()] == ["README"]


@pytest.mark.ai_generated
def test_upload_warns_for_unrecognized_paths(
    caplog: pytest.LogCaptureFixture,
    new_dandiset: SampleDandiset,
    simple2_nwb: Path,
) -> None:
    subject_dir = new_dandiset.dspath / "sub-01"
    subject_dir.mkdir()
    copyfile(simple2_nwb, subject_dir / "sub-01.nwb")
    (new_dandiset.dspath / "sidecar.json").write_text("{}")
    (new_dandiset.dspath / "notes").mkdir()
    (new_dandiset.dspath / "notes" / "readme.txt").write_text("notes")

    with caplog.at_level("WARNING", logger="dandi"):
        new_dandiset.upload()

    (record,) = [
        r for r in caplog.records if "not recognized as DANDI assets" in r.message
    ]
    assert isinstance(record.args, tuple)
    assert record.args[-1] == "notes, sidecar.json"


@pytest.mark.ai_generated
def test_upload_partial_does_not_warn_for_unrequested_paths(
    caplog: pytest.LogCaptureFixture,
    new_dandiset: SampleDandiset,
    simple2_nwb: Path,
) -> None:
    subject_dir = new_dandiset.dspath / "sub-01"
    subject_dir.mkdir()
    nwb_path = subject_dir / "sub-01.nwb"
    copyfile(simple2_nwb, nwb_path)
    (new_dandiset.dspath / "sidecar.json").write_text("{}")

    with caplog.at_level("WARNING", logger="dandi"):
        new_dandiset.upload(paths=[nwb_path])

    assert "not recognized as DANDI assets" not in caplog.text


@pytest.mark.ai_generated
def test_upload_allow_any_path_suppresses_omission_warning(
    caplog: pytest.LogCaptureFixture, text_dandiset: SampleDandiset
) -> None:
    with caplog.at_level("WARNING", logger="dandi"):
        text_dandiset.upload()

    assert "not recognized as DANDI assets" not in caplog.text


@pytest.mark.ai_generated
def test_upload_omission_warning_survives_upload_error(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
    new_dandiset: SampleDandiset,
    simple2_nwb: Path,
) -> None:
    subject_dir = new_dandiset.dspath / "sub-01"
    subject_dir.mkdir()
    copyfile(simple2_nwb, subject_dir / "sub-01.nwb")
    (new_dandiset.dspath / "sidecar.json").write_text("{}")
    mocker.patch.object(
        LocalFileAsset, "iter_upload", side_effect=UploadError("upload failed")
    )

    with (
        caplog.at_level("WARNING", logger="dandi"),
        pytest.raises(UploadError, match="upload failed"),
    ):
        new_dandiset.upload()

    (record,) = [
        r for r in caplog.records if "not recognized as DANDI assets" in r.message
    ]
    assert isinstance(record.args, tuple)
    assert record.args[-1] == "sidecar.json"


@sweep_embargo
def test_upload_sync_zarr(
    mocker: MockerFixture, zarr_dandiset: SampleDandiset, embargo: bool
) -> None:
    assert zarr_dandiset.dandiset.embargo_status == (
        EmbargoStatus.EMBARGOED if embargo else EmbargoStatus.OPEN
    )
    rmtree(zarr_dandiset.dspath / "sample.zarr")
    zarr.save(zarr_dandiset.dspath / "identity.zarr", np.eye(5))
    confirm_mock = mocker.patch("click.confirm", return_value=True)
    zarr_dandiset.upload(sync=True)
    confirm_mock.assert_called_with("Delete 1 asset on server?")
    zarr_dandiset.dandiset.get_asset_by_path("identity.zarr")
    with pytest.raises(NotFoundError):
        zarr_dandiset.dandiset.get_asset_by_path("sample.zarr")


def test_upload_invalid_metadata(
    new_dandiset: SampleDandiset, simple1_nwb_metadata: dict[str, Any]
) -> None:
    make_nwb_file(
        new_dandiset.dspath / "broken.nwb",
        subject=pynwb.file.Subject(
            subject_id="mouse001",
            age="XLII anni",
            sex="yes",
            species="unicorn",
        ),
        **simple1_nwb_metadata,
    )
    with pytest.raises(UploadError):
        new_dandiset.upload()
    with pytest.raises(NotFoundError):
        new_dandiset.dandiset.get_asset_by_path("broken.nwb")


def test_upload_zarr(new_dandiset: SampleDandiset) -> None:
    zarr.save(
        new_dandiset.dspath / "sample.zarr", np.arange(1000), np.arange(1000, 0, -1)
    )
    new_dandiset.upload()
    (asset,) = new_dandiset.dandiset.get_assets()
    assert isinstance(asset, RemoteZarrAsset)
    assert asset.asset_type is AssetType.ZARR
    assert asset.path == "sample.zarr"
    # Test that uploading again without any changes works:
    new_dandiset.upload()


# identical to above, but different scenaior/fixture and path. TODO: avoid duplication
def test_upload_bids_zarr(
    bids_zarr_dandiset: SampleDandiset, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Test the uploading of a dataset based on one of the datasets at
        https://github.com/bids-standard/bids-examples
    """
    from dandi.files import bids

    monkeypatch.setattr(bids, "bids_validate", mock_bids_validate)

    bids_zarr_dandiset.upload()
    assets = list(bids_zarr_dandiset.dandiset.get_assets())
    assert len(assets) > 10  # it is a bigish dataset
    (asset,) = (a for a in assets if a.path.endswith(".zarr"))
    assert isinstance(asset, RemoteZarrAsset)
    assert asset.asset_type is AssetType.ZARR
    assert asset.path.endswith(".zarr")
    # Test that uploading again without any changes works:
    bids_zarr_dandiset.upload()


def _wait_for_zarr_ingestion(
    sample_dandiset: SampleDandiset, path: str = "sample.zarr"
) -> None:
    """
    Wait for the server to ingest the Zarr asset at ``path``, which ``dandi
    upload`` does not do when ingestion is deferred (see the settings in
    ``dandiarchive-docker/docker-compose.yml``).
    """
    asset = sample_dandiset.dandiset.get_asset_by_path(path)
    assert isinstance(asset, RemoteZarrAsset)
    deadline = monotonic() + 180
    while (
        status := sample_dandiset.client.get(f"/zarr/{asset.zarr}/")["status"]
    ) != "Complete":
        assert monotonic() < deadline, f"Zarr {asset.zarr} still {status!r}"
        sleep(2)


def _replace_zarr_and_check(
    tmp_path: Path, zarr_dandiset: SampleDandiset, zarr_id: str
) -> None:
    rmtree(zarr_dandiset.dspath / "sample.zarr")
    zarr.save(zarr_dandiset.dspath / "sample.zarr", np.eye(5))
    zarr_dandiset.upload()
    asset = zarr_dandiset.dandiset.get_asset_by_path("sample.zarr")
    assert isinstance(asset, RemoteZarrAsset)
    assert asset.zarr == zarr_id
    _wait_for_zarr_ingestion(zarr_dandiset)
    download(zarr_dandiset.dandiset.version_api_url, tmp_path)
    assert_dirtrees_eq(
        zarr_dandiset.dspath / "sample.zarr",
        tmp_path / zarr_dandiset.dandiset_id / "sample.zarr",
    )


def test_upload_different_zarr(tmp_path: Path, zarr_dandiset: SampleDandiset) -> None:
    asset = zarr_dandiset.dandiset.get_asset_by_path("sample.zarr")
    assert isinstance(asset, RemoteZarrAsset)
    _replace_zarr_and_check(tmp_path, zarr_dandiset, asset.zarr)


def test_upload_loose_zarr(tmp_path: Path, zarr_dandiset: SampleDandiset) -> None:
    asset = zarr_dandiset.dandiset.get_asset_by_path("sample.zarr")
    assert isinstance(asset, RemoteZarrAsset)
    zarr_id = asset.zarr
    asset.delete()
    _replace_zarr_and_check(tmp_path, zarr_dandiset, zarr_id)


def test_upload_different_zarr_entry_conflicts(
    tmp_path: Path, new_dandiset: SampleDandiset
) -> None:
    zf = new_dandiset.dspath / "sample.zarr"
    zf.mkdir()
    (zf / "unchanged.txt").write_text("This is will not change.\n")
    (zf / "changed-contents.txt").write_text("This is text version #1.\n")
    (zf / "changed-size.txt").write_text("This is a test.\n")
    (zf / "changed-type").mkdir()
    (zf / "changed-type" / "file.txt").write_text("This is test text.\n")
    new_dandiset.upload(validation=UploadValidation.SKIP)
    rmtree(zf)
    zf.mkdir()
    (zf / "unchanged.txt").write_text("This is will not change.\n")
    (zf / "changed-contents.txt").write_text("This is text version #2.\n")
    (zf / "changed-size.txt").write_text("This is a test of the upload code.\n")
    (zf / "changed-type").write_text("This is now a file.\n")
    new_dandiset.upload(validation=UploadValidation.SKIP)
    _wait_for_zarr_ingestion(new_dandiset)
    download(new_dandiset.dandiset.version_api_url, tmp_path)
    assert_dirtrees_eq(zf, tmp_path / new_dandiset.dandiset_id / "sample.zarr")


def test_upload_different_zarr_file_to_parent_dir(
    tmp_path: Path, new_dandiset: SampleDandiset
) -> None:
    zf = new_dandiset.dspath / "sample.zarr"
    zf.mkdir()
    (zf / "foo").write_text("This is a file.\n")
    new_dandiset.upload(validation=UploadValidation.SKIP)
    rmtree(zf)
    zf.mkdir()
    (zf / "foo").mkdir()
    (zf / "foo" / "bar").write_text("This is under what used to be a file.\n")
    new_dandiset.upload(validation=UploadValidation.SKIP)
    _wait_for_zarr_ingestion(new_dandiset)
    download(new_dandiset.dandiset.version_api_url, tmp_path)
    assert_dirtrees_eq(zf, tmp_path / new_dandiset.dandiset_id / "sample.zarr")


def test_upload_nonzarr_to_zarr_path(
    tmp_path: Path, zarr_dandiset: SampleDandiset
) -> None:
    rmtree(zarr_dandiset.dspath / "sample.zarr")
    (zarr_dandiset.dspath / "sample.zarr").write_text("This is not a Zarr.\n")
    zarr_dandiset.upload(allow_any_path=True)
    (asset,) = zarr_dandiset.dandiset.get_assets()
    assert isinstance(asset, RemoteBlobAsset)
    assert asset.asset_type is AssetType.BLOB
    assert asset.path == "sample.zarr"
    assert asset.get_raw_metadata()["encodingFormat"] == "application/octet-stream"
    download(zarr_dandiset.dandiset.version_api_url, tmp_path)
    assert (
        tmp_path / zarr_dandiset.dandiset_id / "sample.zarr"
    ).read_text() == "This is not a Zarr.\n"


def test_upload_zarr_to_nonzarr_path(
    new_dandiset: SampleDandiset, tmp_path: Path
) -> None:
    d = new_dandiset.dandiset
    dspath = new_dandiset.dspath
    (dspath / "sample.zarr").write_text("This is not a Zarr.\n")
    new_dandiset.upload(allow_any_path=True)

    (asset,) = d.get_assets()
    assert isinstance(asset, RemoteBlobAsset)
    assert asset.asset_type is AssetType.BLOB
    assert asset.path == "sample.zarr"
    assert asset.get_raw_metadata()["encodingFormat"] == "application/octet-stream"

    (dspath / "sample.zarr").unlink()
    zarr.save(dspath / "sample.zarr", np.arange(1000), np.arange(1000, 0, -1))
    new_dandiset.upload(allow_any_path=True)

    (asset,) = d.get_assets()
    assert isinstance(asset, RemoteZarrAsset)
    assert asset.asset_type is AssetType.ZARR
    assert asset.path == "sample.zarr"
    assert asset.get_raw_metadata()["encodingFormat"] == ZARR_MIME_TYPE

    download(d.version_api_url, tmp_path)
    assert_dirtrees_eq(dspath / "sample.zarr", tmp_path / d.identifier / "sample.zarr")


def test_upload_zarr_with_empty_dir(new_dandiset: SampleDandiset) -> None:
    zarr.save(
        new_dandiset.dspath / "sample.zarr", np.arange(1000), np.arange(1000, 0, -1)
    )
    (new_dandiset.dspath / "sample.zarr" / "empty").mkdir()
    new_dandiset.upload()
    (asset,) = new_dandiset.dandiset.get_assets()
    assert isinstance(asset, RemoteZarrAsset)
    assert asset.asset_type is AssetType.ZARR
    assert asset.path == "sample.zarr"
    with pytest.raises(NotFoundError):
        asset.get_entry_by_path("empty")


def test_zarr_upload_403_retry(
    new_dandiset: SampleDandiset, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that 403 errors during Zarr upload trigger retry with new URLs"""
    # Create test Zarr
    zarr_path = new_dandiset.dspath / "test.zarr"
    zarr.save(zarr_path, np.arange(100), np.arange(100, 0, -1))

    # Track upload attempts per URL
    upload_attempts: defaultdict[str, int] = defaultdict(int)
    original_put = RESTFullAPIClient.put

    def mock_put(self, url, **kwargs):
        # Track attempts for each URL
        urlpath = urlparse(url).path
        upload_attempts[urlpath] += 1

        # Simulate 403 error on first attempt for some files
        # Use a deterministic pattern - fail paths containing "arr_1"
        if upload_attempts[urlpath] == 1 and "arr_1" in url:
            # Create a mock 403 response
            resp = Mock(spec=requests.Response)
            resp.status_code = 403
            resp.text = "Forbidden"
            error = requests.HTTPError("403 Forbidden", response=resp)
            error.response = resp
            raise error
        # Otherwise, call the original method
        return original_put(self, url, **kwargs)

    # Apply the mock
    monkeypatch.setattr(RESTFullAPIClient, "put", mock_put)

    # Upload the Zarr
    new_dandiset.upload()

    # Verify the upload succeeded
    (asset,) = new_dandiset.dandiset.get_assets()
    assert isinstance(asset, RemoteZarrAsset)
    assert asset.asset_type is AssetType.ZARR
    assert asset.path == "test.zarr"

    # Verify that some URLs were retried (those with arr_1)
    retry_urls = [url for url, count in upload_attempts.items() if count > 1]
    assert len(retry_urls) > 0, "Expected at least one URL to be retried"

    # Verify all retried URLs contained "arr_1" (our trigger pattern)
    for url in retry_urls:
        assert "arr_1" in url, f"URL {url} was retried but shouldn't have been"

    # Verify non-arr_1 URLs were not retried
    single_attempt_urls = [url for url, count in upload_attempts.items() if count == 1]
    for url in single_attempt_urls:
        assert "arr_1" not in url, f"URL {url} should have been retried but wasn't"


def _fake_zarr_entry_uploads(
    monkeypatch: pytest.MonkeyPatch,
    fake: Callable[[str], tuple[int, bytes] | None],
) -> None:
    """
    Make uploads of Zarr entries to storage get the status code and content
    ``fake`` returns for their URL, unless it returns `None`.  The responses
    are faked by `requests.Session.request`, below the retry logic of
    `RESTFullAPIClient.request()`.
    """
    original_request = requests.Session.request

    def mock_request(
        self: requests.Session, method: str, url: str, *args: Any, **kwargs: Any
    ) -> requests.Response:
        if (
            method == "PUT"
            and "dandi-dandisets" in url
            and (faked := fake(url)) is not None
        ):
            resp = requests.Response()
            resp.status_code, resp._content = faked
            resp.url = url
            return resp
        return original_request(self, method, url, *args, **kwargs)

    monkeypatch.setattr(requests.Session, "request", mock_request)


@pytest.mark.ai_generated
def test_zarr_upload_400_timeout_retry(
    mocker: MockerFixture,
    new_dandiset: SampleDandiset,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A 400 RequestTimeout response to uploading a Zarr entry is retried by
    `RESTFullAPIClient.request()` (https://github.com/dandi/dandi-cli/issues/1662)
    """
    zarr.save(new_dandiset.dspath / "test.zarr", np.arange(100), np.arange(100, 0, -1))

    # Attempts to upload each Zarr entry, by the path of its URL
    put_attempts: defaultdict[str, int] = defaultdict(int)

    def fake(url: str) -> tuple[int, bytes] | None:
        # Respond to the first attempt to upload each entry of arr_0 with a
        # timeout
        urlpath = urlparse(url).path
        put_attempts[urlpath] += 1
        if "arr_0" in urlpath and put_attempts[urlpath] == 1:
            return (
                400,
                b'<?xml version="1.0" encoding="UTF-8"?>\n'
                b"<Error><Code>RequestTimeout</Code>"
                b"<Message>Your socket connection to the server"
                b" was not read from or written to within the timeout period."
                b" Idle connections will be closed.</Message>"
                b"<RequestId>1111111111111111</RequestId>"
                b"<HostId>AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA</HostId>"
                b"</Error>",
            )
        return None

    _fake_zarr_entry_uploads(monkeypatch, fake)
    events = _spy_zarr_iter_upload(mocker)

    new_dandiset.upload()

    (asset,) = new_dandiset.dandiset.get_assets()
    assert isinstance(asset, RemoteZarrAsset)
    assert asset.asset_type is AssetType.ZARR
    assert asset.path == "test.zarr"

    arr_0_paths = [p for p in put_attempts if "arr_0" in p]
    assert arr_0_paths, "Expected to find arr_0 files"
    for p in put_attempts:
        expected = 2 if p in arr_0_paths else 1
        assert (
            put_attempts[p] == expected
        ), f"Expected {expected} attempt(s) to upload {p}, got {put_attempts[p]}"
    # The second attempts were the retries, not uploads in a second pass after
    # the Zarr's checksum did not match, as would happen if the timed-out
    # entries had not been retried
    assert not any(e["status"] == "Checksum mismatch" for e in events)
    # Nor did the server defer ingesting the Zarr for upload URLs left unused
    # (dandi-archive#3018), as it would if they had not been retried
    assert events[-1] == {"status": "done", "asset": anys.AnyInstance(RemoteZarrAsset)}


@pytest.mark.ai_generated
def test_upload_zarr_lost_entry(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
    new_dandiset: SampleDandiset,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    An entry which the client believes it uploaded, but which is missing
    remotely, is detected and uploaded again.
    """
    zarr_path = new_dandiset.dspath / "test.zarr"
    zarr.save(zarr_path, np.arange(100), np.arange(100, 0, -1))
    lost: list[str] = []

    def fake(url: str) -> tuple[int, bytes] | None:
        # Report success for the first upload of an entry of arr_0 without
        # uploading it
        if "arr_0" in (urlpath := urlparse(url).path) and not lost:
            lost.append(urlpath)
            return (200, b"")
        return None

    _fake_zarr_entry_uploads(monkeypatch, fake)
    events = _spy_zarr_iter_upload(mocker)

    new_dandiset.upload()

    assert lost
    assert [e["status"] for e in events].count("Checksum mismatch") == 1
    asset = new_dandiset.dandiset.get_asset_by_path("test.zarr")
    assert isinstance(asset, RemoteZarrAsset)
    zarr_info = new_dandiset.client.get(f"/zarr/{asset.zarr}/")
    if "ingestion_deferred_until" in zarr_info:
        assert "remote file listing" in caplog.text
    # Once the lost entry is uploaded again, none of the Zarr's upload URLs can
    # change it, so the server does not defer ingesting it
    assert events[-1] == {"status": "done", "asset": anys.AnyInstance(RemoteZarrAsset)}
    assert zarr_info["status"] == "Complete"
    download(new_dandiset.dandiset.version_api_url, tmp_path)
    assert_dirtrees_eq(zarr_path, tmp_path / new_dandiset.dandiset_id / "test.zarr")


@pytest.mark.ai_generated
@pytest.mark.parametrize("deferred", [False, True], ids=["ingested", "deferred"])
def test_upload_zarr_unresolvable_checksum_mismatch(
    mocker: MockerFixture, new_dandiset: SampleDandiset, deferred: bool
) -> None:
    """
    If the checksum of the Zarr, from the server or, while the server defers
    ingesting it, from its file listing, does not match the local one although
    no entry differs, uploading again cannot fix it, and the upload fails
    rather than reporting the Zarr as identical.
    """
    zarr.save(new_dandiset.dspath / "test.zarr", np.arange(100))
    original_wait = RemoteZarrAsset.wait_for_ingestion

    def wait_for_ingestion(self: RemoteZarrAsset) -> dict[str, Any]:
        # Whatever the server did, fake that it deferred ingestion, or not
        if deferred:
            return {
                **original_wait(self),
                "status": "Uploaded",
                "checksum": None,
                "ingestion_deferred_until": "2026-11-18T13:00:00Z",
            }
        return {**original_wait(self), "status": "Complete", "checksum": "bogus"}

    mocker.patch.object(RemoteZarrAsset, "wait_for_ingestion", wait_for_ingestion)
    listing_checksum = mocker.patch.object(
        zarr_files, "_remote_zarr_checksum", return_value="bogus"
    )
    events = _spy_zarr_iter_upload(mocker)

    with pytest.raises(RuntimeError, match="Unresolvable Zarr checksum mismatch"):
        new_dandiset.upload()

    # The checksum came from the file listing only if ingestion was deferred
    assert listing_checksum.call_count == int(deferred)
    assert [e["status"] for e in events].count("Checksum mismatch") == 1


@pytest.mark.ai_generated
def test_upload_zarr_deferred_ingestion_faked(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
    new_dandiset: SampleDandiset,
) -> None:
    """
    Under a faked deferral, the upload verifies the Zarr against its remote
    file listing and reports the deferral.
    """
    zarr.save(new_dandiset.dspath / "test.zarr", np.arange(100), np.arange(100, 0, -1))
    deferred_until = "2026-11-18T13:00:00Z"
    original_wait = RemoteZarrAsset.wait_for_ingestion

    def wait_for_ingestion(self: RemoteZarrAsset) -> dict[str, Any]:
        return {
            **original_wait(self),
            "status": "Uploaded",
            "checksum": None,
            "ingestion_deferred_until": deferred_until,
        }

    mocker.patch.object(RemoteZarrAsset, "wait_for_ingestion", wait_for_ingestion)
    remote_checksum = mocker.spy(zarr_files, "_remote_zarr_checksum")
    events = _spy_zarr_iter_upload(mocker)

    new_dandiset.upload()

    assert remote_checksum.call_count == 1
    assert not any(e["status"] == "Checksum mismatch" for e in events)
    assert events[-1] == {
        "status": "done",
        "message": "server ingestion deferred",
        "asset": anys.AnyInstance(RemoteZarrAsset),
    }
    assert f"not before {deferred_until}" in caplog.text


@pytest.mark.ai_generated
def test_zarr_upload_403_batch_retry_reduces_parallelism(
    new_dandiset: SampleDandiset,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that 403 errors trigger batch-level retry with reduced parallelism
    and exponential backoff, exercising the batch retry loop in iter_upload."""
    zarr_path = new_dandiset.dspath / "test.zarr"
    zarr.save(zarr_path, np.arange(100), np.arange(100, 0, -1))

    # Mock at the request() level so that _upload_zarr_file sees the 403
    # response and returns RETRY_NEEDED, triggering the batch retry loop.
    request_attempts: defaultdict[str, int] = defaultdict(int)
    original_request = RESTFullAPIClient.request

    def mock_request(self, method, path, **kwargs):
        urlpath = urlparse(path).path if path.startswith("http") else path
        request_attempts[urlpath] += 1

        # Simulate 403 on first attempt for files containing "arr_1"
        if method == "PUT" and "arr_1" in path and request_attempts[urlpath] == 1:
            resp = Mock(spec=requests.Response)
            resp.status_code = 403
            resp.ok = False
            resp.text = "Forbidden"
            resp.headers = {}
            error = requests.HTTPError("403 Forbidden", response=resp)
            error.response = resp
            raise error

        return original_request(self, method, path, **kwargs)

    monkeypatch.setattr(RESTFullAPIClient, "request", mock_request)
    # Speed up the test by removing the exponential backoff sleep
    monkeypatch.setattr("dandi.files.zarr.sleep", lambda _: None)

    with caplog.at_level("INFO", logger="dandi"):
        new_dandiset.upload()

    # Verify the upload succeeded
    (asset,) = new_dandiset.dandiset.get_assets()
    assert isinstance(asset, RemoteZarrAsset)
    assert asset.path == "test.zarr"

    # Verify the batch retry log message with worker count
    retry_msgs = [
        r.message for r in caplog.records if "requesting new URLs" in r.message
    ]
    assert len(retry_msgs) > 0, "Expected batch retry log message"
    assert "workers:" in retry_msgs[0], "Expected reduced worker count in retry log"


@pytest.mark.ai_generated
def test_zarr_upload_connection_error_diagnostics(
    new_dandiset: SampleDandiset,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that ConnectionError failures produce diagnostic summary logging."""
    zarr_path = new_dandiset.dspath / "test.zarr"
    zarr.save(zarr_path, np.arange(100), np.arange(100, 0, -1))

    # Mock put() to raise ConnectionError for all S3 uploads.
    # This bypasses tenacity retries (they would take too long) and directly
    # exercises _upload_zarr_file's except-Exception path and the
    # _handle_failed_items_and_raise diagnostics.
    original_put = RESTFullAPIClient.put

    def mock_put(self, url, **kwargs):
        if "dandi-dandisets" in url:
            raise requests.ConnectionError(
                "('Connection aborted.', ConnectionAbortedError(10053, "
                "'An established connection was aborted by the software "
                "in your host machine'))"
            )
        return original_put(self, url, **kwargs)

    monkeypatch.setattr(RESTFullAPIClient, "put", mock_put)

    with (
        caplog.at_level("ERROR", logger="dandi"),
        pytest.raises(requests.ConnectionError),
    ):
        new_dandiset.upload()

    # Verify the diagnostic summary was logged
    summary_msgs = [
        r.message for r in caplog.records if "Upload failure summary" in r.message
    ]
    assert (
        len(summary_msgs) == 1
    ), f"Expected 1 summary message, got {len(summary_msgs)}"
    summary = summary_msgs[0]
    assert "ConnectionError" in summary
    assert (
        "systematic" in summary
    ), "All-same-type failures should be flagged as systematic"


def _assert_upload_rejects_dandidownload(
    new_dandiset: SampleDandiset, badfile_path: Path, identifier: str
) -> None:
    make_nwb_file(
        badfile_path,
        session_description="test session",
        identifier=identifier,
        session_start_time=datetime(2017, 4, 15, 12, tzinfo=timezone.utc),
        subject=pynwb.file.Subject(subject_id="test"),
    )
    with pytest.raises(
        UploadError,
        match=f"contains {DOWNLOAD_SUFFIX} path which indicates incomplete download",
    ):
        new_dandiset.upload(allow_any_path=True)


@pytest.mark.ai_generated
def test_upload_rejects_dandidownload_paths(
    new_dandiset: SampleDandiset, tmp_path: Path
) -> None:
    """Test that upload rejects assets with .dandidownload paths"""
    dspath = new_dandiset.dspath

    # Test 1: Regular file with .dandidownload in path
    badfile_path = dspath / f"test{DOWNLOAD_SUFFIX}" / "file.nwb"
    badfile_path.parent.mkdir(parents=True)
    _assert_upload_rejects_dandidownload(new_dandiset, badfile_path, "test123")

    # Clean up for next test
    rmtree(badfile_path.parent)

    # Test 2: Zarr asset with .dandidownload in internal path
    zarr_path = dspath / "test.zarr"
    zarr.save(zarr_path, np.arange(100))

    # Create a .dandidownload directory inside the zarr
    bad_zarr_path = zarr_path / f"sub{DOWNLOAD_SUFFIX}"
    bad_zarr_path.mkdir()
    (bad_zarr_path / "badfile").write_text("bad data")

    with pytest.raises(
        UploadError,
        match=f"Zarr asset contains {DOWNLOAD_SUFFIX} path which indicates incomplete download",
    ):
        new_dandiset.upload()

    # Clean up
    rmtree(bad_zarr_path)

    # Test 3: Zarr asset with .dandidownload in filename
    bad_file_in_zarr = zarr_path / f"data{DOWNLOAD_SUFFIX}"
    bad_file_in_zarr.write_text("bad data")

    with pytest.raises(
        UploadError,
        match=f"Zarr asset contains {DOWNLOAD_SUFFIX} path which indicates incomplete download",
    ):
        new_dandiset.upload()

    # Clean up
    bad_file_in_zarr.unlink()

    # Test 4: Normal zarr should upload fine after removing bad paths
    new_dandiset.upload()
    (asset,) = new_dandiset.dandiset.get_assets()
    assert isinstance(asset, RemoteZarrAsset)
    assert asset.path == "test.zarr"


@pytest.mark.ai_generated
def test_upload_rejects_dandidownload_nwb_file(new_dandiset: SampleDandiset) -> None:
    """Test that upload rejects NWB files with .dandidownload in their path"""
    # Create an NWB file with .dandidownload in its name
    bad_nwb_path = new_dandiset.dspath / f"test{DOWNLOAD_SUFFIX}.nwb"
    _assert_upload_rejects_dandidownload(new_dandiset, bad_nwb_path, "test456")


# ---------- Partial Zarr upload (patch mode) tests ----------


def _remove_a_zarr_data_file(zarr_dandiset: SampleDandiset) -> str:
    local_zarr = zarr_dandiset.dspath / "sample.zarr"
    # Find and remove a data file (not .zgroup etc)
    data_files = [
        f for f in list_paths(local_zarr) if f.is_file() and not f.name.startswith(".")
    ]
    assert data_files, "Expected data files in zarr"
    removed_file = data_files[0]
    removed_relpath = removed_file.relative_to(local_zarr).as_posix()
    removed_file.unlink()
    return removed_relpath


@pytest.mark.ai_generated
def test_upload_zarr_patch_mode_no_delete(
    tmp_path: Path, zarr_dandiset: SampleDandiset
) -> None:
    """Upload with patch mode should NOT delete remote-only files."""
    asset = zarr_dandiset.dandiset.get_asset_by_path("sample.zarr")
    assert isinstance(asset, RemoteZarrAsset)

    # Delete a local file so it becomes remote-only
    removed_relpath = _remove_a_zarr_data_file(zarr_dandiset)

    # Upload in patch mode — remote file should be preserved
    zarr_dandiset.upload(zarr_mode="patch")

    asset = zarr_dandiset.dandiset.get_asset_by_path("sample.zarr")
    assert isinstance(asset, RemoteZarrAsset)
    remote_entries_after = set(str(e) for e in asset.iterfiles())
    assert (
        removed_relpath in remote_entries_after
    ), "Remote-only file was deleted in patch mode"


@pytest.mark.ai_generated
def test_upload_zarr_full_mode_delete(
    tmp_path: Path, zarr_dandiset: SampleDandiset
) -> None:
    """Upload with full mode (default) SHOULD delete remote-only files."""
    asset = zarr_dandiset.dandiset.get_asset_by_path("sample.zarr")
    assert isinstance(asset, RemoteZarrAsset)

    # Delete a local file
    removed_relpath = _remove_a_zarr_data_file(zarr_dandiset)

    # Upload in full mode — remote file should be deleted
    zarr_dandiset.upload(zarr_mode="full")

    asset = zarr_dandiset.dandiset.get_asset_by_path("sample.zarr")
    assert isinstance(asset, RemoteZarrAsset)
    remote_entries_after = set(str(e) for e in asset.iterfiles())
    assert (
        removed_relpath not in remote_entries_after
    ), "Remote-only file was NOT deleted in full mode"


@pytest.mark.ai_generated
def test_upload_zarr_patch_mode_updates_changed_file(
    tmp_path: Path, zarr_dandiset: SampleDandiset
) -> None:
    """Patch mode should still upload new/modified files."""
    local_zarr = zarr_dandiset.dspath / "sample.zarr"
    # Add a new file
    new_file = local_zarr / "new_entry.txt"
    new_file.write_text("new content")

    zarr_dandiset.upload(zarr_mode="patch", validation="skip")

    asset = zarr_dandiset.dandiset.get_asset_by_path("sample.zarr")
    assert isinstance(asset, RemoteZarrAsset)
    remote_entries = set(str(e) for e in asset.iterfiles())
    assert "new_entry.txt" in remote_entries, "New file was not uploaded in patch mode"


@pytest.mark.ai_generated
def test_upload_zarr_patch_mode_incremental_shards(
    tmp_path: Path, zarr_dandiset: SampleDandiset
) -> None:
    """Use Case 2 from doc/design/partial-zarr.md: incremental shard uploads.

    Emulates the workflow of a producer that cannot house the full Zarr
    locally: after an initial full upload, most local files are removed
    (as if the local checkout was pruned to just the metadata) and a new
    "shard" file is dropped in.  A patch-mode upload should push the new
    shard and leave every remote-only file untouched.
    """
    local_zarr = zarr_dandiset.dspath / "sample.zarr"

    # Snapshot the remote entries before we mutate anything locally.
    asset = zarr_dandiset.dandiset.get_asset_by_path("sample.zarr")
    assert isinstance(asset, RemoteZarrAsset)
    remote_entries_before = {str(e) for e in asset.iterfiles()}
    assert remote_entries_before, "Expected the fixture Zarr to have remote entries"

    # Prune the local tree to just the metadata files (names starting with
    # '.' or ending with .json / .zarray / .zgroup / .zattrs).  This mimics
    # the state of a checkout produced by `dandi download --zarr metadata`.
    metadata_suffixes = (".json", ".zarray", ".zgroup", ".zattrs")
    kept_relpaths: set[str] = set()
    for p in list_paths(local_zarr):
        if not p.is_file():
            continue
        is_metadata = p.name.startswith(".") or p.name.endswith(metadata_suffixes)
        if is_metadata:
            kept_relpaths.add(p.relative_to(local_zarr).as_posix())
        else:
            p.unlink()
    # Remove now-empty non-metadata directories.
    for d in sorted(
        (p for p in local_zarr.rglob("*") if p.is_dir()),
        key=lambda x: len(x.parts),
        reverse=True,
    ):
        try:
            d.rmdir()
        except OSError:
            pass  # not empty -- keep it

    pruned_remote_only = remote_entries_before - kept_relpaths
    assert pruned_remote_only, (
        "Test setup expected some purely-remote entries after pruning locally;"
        " adjust the metadata heuristic if the fixture Zarr changed."
    )

    # Add a new "shard" file that only exists locally.
    new_shard_relpath = "shard_new"
    new_shard = local_zarr / new_shard_relpath
    new_shard.write_bytes(b"synthetic shard payload")

    zarr_dandiset.upload(zarr_mode="patch", validation="skip")

    asset_after = zarr_dandiset.dandiset.get_asset_by_path("sample.zarr")
    assert isinstance(asset_after, RemoteZarrAsset)
    remote_entries_after = {str(e) for e in asset_after.iterfiles()}

    assert (
        new_shard_relpath in remote_entries_after
    ), "New shard was not uploaded in patch mode"
    missing = pruned_remote_only - remote_entries_after
    assert not missing, (
        "patch-mode upload deleted remote-only entries that were absent"
        f" locally: {sorted(missing)}"
    )


def _spy_zarr_iter_upload(mocker: MockerFixture) -> list[dict]:
    """
    Wrap ``ZarrAsset.iter_upload`` so its yielded status dicts are recorded
    in the returned list without changing behavior.  Used by #1893 tests.
    """
    events: list[dict] = []
    original = ZarrAsset.iter_upload

    def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        for ev in original(self, *args, **kwargs):
            events.append(dict(ev))
            yield ev

    mocker.patch.object(ZarrAsset, "iter_upload", wrapped)
    return events


@pytest.mark.ai_generated
def test_upload_unchanged_zarr_reports_skipped(
    mocker: MockerFixture, zarr_dandiset: SampleDandiset
) -> None:
    """
    Regression for https://github.com/dandi/dandi-cli/issues/1893.

    A second ``dandi upload`` of a bit-identical Zarr must render as
    STATUS="skipped" / MESSAGE="identical" rather than the previous
    "done / exists - reuploading" misreport.
    """
    events = _spy_zarr_iter_upload(mocker)

    zarr_dandiset.upload(validation="skip")

    skipped = [
        e
        for e in events
        if e.get("status") == "skipped" and e.get("message") == "identical"
    ]
    assert skipped, (
        "Expected iter_upload to yield {status=skipped, message='identical'}"
        f" for an unchanged Zarr; got: {events}"
    )


@pytest.mark.ai_generated
def test_upload_modified_zarr_reports_descriptive_message(
    mocker: MockerFixture, zarr_dandiset: SampleDandiset
) -> None:
    """
    Regression for https://github.com/dandi/dandi-cli/issues/1893.

    When a Zarr has changed locally, iter_upload should surface a
    MESSAGE that names each delta kind with file counts (and, for
    additions/modifications, a size) rather than the generic
    "exists - reuploading".
    """
    local_zarr = zarr_dandiset.dspath / "sample.zarr"

    # Introduce all three kinds of change: an addition, a modification,
    # and (by removing a data file) a deletion in full mode.
    (local_zarr / "shard_new").write_bytes(b"a" * 128)
    data_files = [
        p
        for p in local_zarr.rglob("*")
        if p.is_file()
        and not p.name.startswith(".")
        and not p.name.endswith((".json", ".zarray", ".zgroup", ".zattrs"))
        and p.name != "shard_new"
    ]
    assert len(data_files) >= 2, (
        "Fixture Zarr does not have enough data files to exercise both"
        " modify and delete branches; adjust the test."
    )
    data_files[0].write_bytes(b"b" * 64)  # modification
    data_files[1].unlink()  # deletion (full mode will drop remote-only)

    events = _spy_zarr_iter_upload(mocker)

    zarr_dandiset.upload(validation="skip")

    descriptive = [
        e
        for e in events
        if isinstance(e.get("message"), str)
        and (
            e["message"].startswith("adding ")
            or e["message"].startswith("modifying ")
            or e["message"].startswith("deleting ")
        )
        and e.get("status") not in ("skipped",)
    ]
    assert descriptive, (
        "Expected a descriptive MESSAGE ('adding/modifying/deleting ...')"
        f" from iter_upload for a modified Zarr; got: {events}"
    )
    msg = descriptive[0]["message"]
    # All three kinds of change should appear in this test's setup.
    assert "adding " in msg, msg
    assert "modifying " in msg, msg
    assert "deleting " in msg, msg


@pytest.mark.ai_generated
def test_upload_identical_files_in_parallel(new_dandiset: SampleDandiset) -> None:
    """
    Concurrent upload of many files with identical content must succeed: the
    blob created by one upload makes ``/uploads/{id}/validate/`` of the others
    respond with 409 (see dandi-cli#1650).
    """
    content = os.urandom(10 * 1024 * 1024)
    nfiles = 10
    for i in range(nfiles):
        (new_dandiset.dspath / f"identical-{i}.bin").write_bytes(content)
    new_dandiset.upload(allow_any_path=True, jobs=nfiles)
    paths = sorted(a.path for a in new_dandiset.dandiset.get_assets())
    assert paths == sorted(f"identical-{i}.bin" for i in range(nfiles))
    assert (
        len(
            {
                a.get_raw_metadata()["digest"]["dandi:dandi-etag"]
                for a in new_dandiset.dandiset.get_assets()
            }
        )
        == 1
    )


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "server_state",
    [
        {"status": "Uploaded"},
        {"status": "Uploaded", "ingestion_deferred_until": None},
        {"status": "Ingesting", "ingestion_deferred_until": None},
    ],
)
def test_upload_unchanged_zarr_ingestion_pending(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
    server_state: dict[str, Any],
    zarr_dandiset: SampleDandiset,
) -> None:
    """
    A rerun on a matching Zarr which the server has yet to ingest reports it
    without waiting for its ingestion, which the server may never finish.
    """
    (asset,) = zarr_dandiset.dandiset.get_assets()
    assert isinstance(asset, RemoteZarrAsset)
    zarr_path = f"/zarr/{asset.zarr}/"
    original_get = RESTFullAPIClient.get

    def get(self: RESTFullAPIClient, path: str, **kwargs: Any) -> Any:
        r = original_get(self, path, **kwargs)
        if path == zarr_path:
            r = {k: v for k, v in r.items() if k != "ingestion_deferred_until"}
            r.update(server_state, checksum=None)
        return r

    mocker.patch.object(RESTFullAPIClient, "get", get)
    wait = mocker.spy(RemoteZarrAsset, "wait_for_ingestion")
    events = _spy_zarr_iter_upload(mocker)

    zarr_dandiset.upload(validation="skip")

    assert wait.call_count == 0
    assert events[-1] == {
        "status": "skipped",
        "message": "identical; server ingestion pending",
        "asset": anys.AnyInstance(RemoteZarrAsset),
    }
    assert "server has not finished ingesting it" in caplog.text


@pytest.mark.ai_generated
def test_upload_unchanged_unfinalized_zarr(
    mocker: MockerFixture, zarr_dandiset: SampleDandiset
) -> None:
    """
    A rerun of an upload which ended before finalizing the Zarr finalizes it,
    rather than reporting the matching Zarr as identical and leaving it
    "Pending".
    """
    client = zarr_dandiset.client
    (asset,) = zarr_dandiset.dandiset.get_assets()
    assert isinstance(asset, RemoteZarrAsset)
    checksum = client.get(f"/zarr/{asset.zarr}/")["checksum"]
    make_zarr_pending(asset)

    events = _spy_zarr_iter_upload(mocker)
    zarr_dandiset.upload(validation="skip")

    assert events[-1]["status"] == "done"
    zarr_info = client.get(f"/zarr/{asset.zarr}/")
    assert zarr_info["status"] == "Complete"
    assert zarr_info["checksum"] == checksum


@pytest.mark.ai_generated
def test_upload_zarr_deferred_ingestion(
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
    zarr_dandiset: SampleDandiset,
) -> None:
    """
    Modifying an entry while the URL it was uploaded with is still valid makes
    dandi-archive#3018 defer ingesting the Zarr.  The upload does not wait for
    it, but reports the deferral, as does a rerun.
    """
    client = zarr_dandiset.client
    (asset,) = zarr_dandiset.dandiset.get_assets()
    assert isinstance(asset, RemoteZarrAsset)
    if "ingestion_deferred_until" not in client.get(f"/zarr/{asset.zarr}/"):
        pytest.skip("Server does not defer Zarr ingestion")
    # Modify a chunk, whose path depends on the Zarr format version
    chunk = next(
        p
        for p in (zarr_dandiset.dspath / "sample.zarr" / "arr_0").rglob("*")
        if p.is_file() and not p.name.startswith(".") and p.name != "zarr.json"
    )
    chunk.write_bytes(b"x" * 64)

    events = _spy_zarr_iter_upload(mocker)
    zarr_dandiset.upload(validation="skip")

    zarr_info = client.get(f"/zarr/{asset.zarr}/")
    if (deferred_until := zarr_info["ingestion_deferred_until"]) is None:
        # The URL expired before the modification was uploaded
        pytest.skip("Server did not defer Zarr ingestion")
    assert zarr_info["status"] == "Uploaded"
    assert events[-1] == {
        "status": "done",
        "message": "server ingestion deferred",
        "asset": anys.AnyInstance(RemoteZarrAsset),
    }
    assert not any(e["status"] == "Checksum mismatch" for e in events)
    assert f"not before {deferred_until}" in caplog.text

    events.clear()
    zarr_dandiset.upload(validation="skip")
    assert events[-1] == {
        "status": "skipped",
        "message": "identical; server ingestion deferred",
        "asset": anys.AnyInstance(RemoteZarrAsset),
    }


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "zarr_info,expected",
    [
        # dandi-archive without support for publishing Zarrs
        ({"zarr_id": "abc", "status": "Complete"}, False),
        # dandi-archive with https://github.com/dandi/dandi-archive/pull/3006
        ({"zarr_id": "abc", "status": "Complete", "published": False}, False),
        ({"zarr_id": "abc", "status": "Complete", "published": True}, True),
    ],
)
@responses.activate
def test_is_published_zarr(zarr_info: dict[str, Any], expected: bool) -> None:
    responses.add(responses.GET, "https://test.nil/api/zarr/abc/", json=zarr_info)
    with RESTFullAPIClient("https://test.nil/api") as client:
        assert _is_published_zarr(client, "abc") is expected


@pytest.mark.ai_generated
def test_upload_zarr_reuses_unassociated_zarr(new_dandiset: SampleDandiset) -> None:
    """
    A Zarr of the same name which no asset refers to (e.g. left by an
    interrupted upload) is found and reused, also by servers which do not
    know the ``published`` parameter of the Zarr listing.
    """
    zarr_id = new_dandiset.client.post(
        "/zarr/", json={"name": "sample.zarr", "dandiset": new_dandiset.dandiset_id}
    )["zarr_id"]
    zarr.save(new_dandiset.dspath / "sample.zarr", np.arange(1000))
    new_dandiset.upload()
    asset = new_dandiset.dandiset.get_asset_by_path("sample.zarr")
    assert isinstance(asset, RemoteZarrAsset)
    assert asset.zarr == zarr_id


def _publish_zarr_dandiset(ds: SampleDandiset) -> RemoteZarrAsset:
    """
    Publish a Dandiset whose only asset is :file:`sample.zarr` and return that
    asset as published.  The test is skipped if the server does not allow
    publishing Dandisets containing Zarrs
    (https://github.com/dandi/dandi-archive/pull/3006).
    """
    asset = ds.dandiset.get_asset_by_path("sample.zarr")
    assert isinstance(asset, RemoteZarrAsset)
    if "published" not in ds.client.get(f"/zarr/{asset.zarr}/"):
        pytest.skip("Server does not support publishing Dandisets containing Zarrs")
    ds.dandiset.wait_until_valid(65)
    (published,) = ds.dandiset.publish().get_assets()
    assert isinstance(published, RemoteZarrAsset)
    assert published.zarr == asset.zarr
    assert _is_published_zarr(ds.client, asset.zarr)
    return published


@pytest.mark.ai_generated
def test_upload_modified_published_zarr(
    mocker: MockerFixture, tmp_path: Path, zarr_dandiset: SampleDandiset
) -> None:
    """
    A published Zarr is immutable, so a modified local copy must be uploaded
    as a new Zarr of the same name, leaving the published version intact.
    """
    local_zarr = zarr_dandiset.dspath / "sample.zarr"
    dandiset = zarr_dandiset.dandiset
    client = zarr_dandiset.client

    def draft_zarr_id() -> str:
        asset = dandiset.get_asset_by_path("sample.zarr")
        assert isinstance(asset, RemoteZarrAsset)
        return asset.zarr

    def modify_local_zarr(n: int) -> None:
        rmtree(local_zarr)
        zarr.save(local_zarr, np.eye(n))

    published1 = _publish_zarr_dandiset(zarr_dandiset)
    v1 = published1.version_id
    zarr1 = published1.zarr

    # An unchanged Zarr is not uploaded again
    events = _spy_zarr_iter_upload(mocker)
    zarr_dandiset.upload()
    assert events[-1]["status"] == "skipped"
    assert draft_zarr_id() == zarr1

    # A changed one goes into a new Zarr, and the published one is retained
    modify_local_zarr(5)
    zarr_dandiset.upload()
    zarr2 = draft_zarr_id()
    assert zarr2 != zarr1
    assert not _is_published_zarr(client, zarr2)
    assert _is_published_zarr(client, zarr1)
    v1_asset = dandiset.for_version(v1).get_asset_by_path("sample.zarr")
    assert isinstance(v1_asset, RemoteZarrAsset)
    assert v1_asset.zarr == zarr1
    (tmp_path / "draft").mkdir()
    download(dandiset.version_api_url, tmp_path / "draft")
    assert_dirtrees_eq(
        local_zarr, tmp_path / "draft" / zarr_dandiset.dandiset_id / "sample.zarr"
    )

    # If the asset is gone, the unpublished Zarr of that name is found and
    # reused, although there is also a published one with the same name
    dandiset.get_asset_by_path("sample.zarr").delete()
    zarr_dandiset.upload()
    assert draft_zarr_id() == zarr2

    # And the same once again with two published Zarrs of the same name
    published2 = _publish_zarr_dandiset(zarr_dandiset)
    assert published2.zarr == zarr2
    modify_local_zarr(7)
    zarr_dandiset.upload()
    zarr3 = draft_zarr_id()
    assert zarr3 not in (zarr1, zarr2)
    dandiset.get_asset_by_path("sample.zarr").delete()
    zarr_dandiset.upload()
    assert draft_zarr_id() == zarr3

    # Each version has the content it was published with
    for name, version_id in [("v1", v1), ("v2", published2.version_id)]:
        (tmp_path / name).mkdir()
        download(dandiset.for_version(version_id).version_api_url, tmp_path / name)
    v1_zarr = zarr.open(tmp_path / "v1" / zarr_dandiset.dandiset_id / "sample.zarr")
    assert np.array_equal(v1_zarr["arr_0"][:], np.arange(1000))
    v2_zarr = zarr.open(tmp_path / "v2" / zarr_dandiset.dandiset_id / "sample.zarr")
    assert np.array_equal(v2_zarr[:], np.eye(5))


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "remote_empty", [False, True], ids=["remote-files", "remote-empty"]
)
def test_upload_modified_zarr_reported_published(
    mocker: MockerFixture,
    tmp_path: Path,
    zarr_dandiset: SampleDandiset,
    remote_empty: bool,
) -> None:
    """
    Exercise the handling of a published Zarr on any server, including those
    which do not support publishing Zarrs yet, by making the client believe
    that the Zarr of the asset is published.  Such a server still considers
    the Zarr unpublished, so it is what the lookup by name finds and reuses
    when "minting" the new Zarr; with a server which does support the feature
    see `test_upload_modified_published_zarr`.  A published Zarr without
    files, with which there is nothing to compare, is replaced all the same.
    """
    asset = zarr_dandiset.dandiset.get_asset_by_path("sample.zarr")
    assert isinstance(asset, RemoteZarrAsset)
    is_published = mocker.patch("dandi.files.zarr._is_published_zarr")
    is_published.return_value = True

    # Nothing to change: the server is not even asked
    events = _spy_zarr_iter_upload(mocker)
    zarr_dandiset.upload()
    assert events[-1]["status"] == "skipped"
    is_published.assert_not_called()

    # Something to change: a new Zarr is requested, once, and uploaded in full
    if remote_empty:
        # Also when there are no remote files to compare the local ones with
        asset.rmfiles(list(asset.iterfiles()))
    post = mocker.spy(RESTFullAPIClient, "post")
    rmtree(zarr_dandiset.dspath / "sample.zarr")
    zarr.save(zarr_dandiset.dspath / "sample.zarr", np.eye(5))
    events.clear()
    zarr_dandiset.upload()
    is_published.assert_called_once_with(mocker.ANY, asset.zarr)
    assert [c.args[1] for c in post.call_args_list if c.args[1] == "/zarr/"] == [
        "/zarr/"
    ]
    assert ({"status": "comparing against remote Zarr"} in events) is not remote_empty
    assert {
        "status": "producing asset",
        "message": "remote Zarr is published; uploading as new",
    } in events
    assert events[-1]["status"] == "done"
    download(zarr_dandiset.dandiset.version_api_url, tmp_path)
    assert_dirtrees_eq(
        zarr_dandiset.dspath / "sample.zarr",
        tmp_path / zarr_dandiset.dandiset_id / "sample.zarr",
    )


@pytest.mark.ai_generated
def test_upload_modified_zarr_reported_published_patch_mode(
    mocker: MockerFixture, zarr_dandiset: SampleDandiset
) -> None:
    """
    Patch mode cannot be carried out on a published Zarr: a new Zarr would
    lack the remote files which are not present locally.  The Zarr is only
    reported as published to the client, so this runs with any server.
    """
    asset = zarr_dandiset.dandiset.get_asset_by_path("sample.zarr")
    assert isinstance(asset, RemoteZarrAsset)
    mocker.patch("dandi.files.zarr._is_published_zarr", return_value=True)
    post = mocker.spy(RESTFullAPIClient, "post")
    (zarr_dandiset.dspath / "sample.zarr" / "extra").write_bytes(b"123")
    with pytest.raises(UploadError, match="published"):
        zarr_dandiset.upload(zarr_mode="patch")
    assert not [c for c in post.call_args_list if c.args[1] == "/zarr/"]
    assert "extra" not in {str(e) for e in asset.iterfiles()}


@pytest.mark.ai_generated
def test_upload_modified_published_zarr_patch_mode(
    zarr_dandiset: SampleDandiset,
) -> None:
    """
    Patch mode cannot be carried out on a published Zarr: a new Zarr would
    lack the remote files which are not present locally.
    """
    published = _publish_zarr_dandiset(zarr_dandiset)
    (zarr_dandiset.dspath / "sample.zarr" / "extra").write_bytes(b"123")
    with pytest.raises(UploadError, match="published"):
        zarr_dandiset.upload(zarr_mode="patch")
    asset = zarr_dandiset.dandiset.get_asset_by_path("sample.zarr")
    assert isinstance(asset, RemoteZarrAsset)
    assert asset.zarr == published.zarr
    assert [
        z["zarr_id"]
        for z in zarr_dandiset.client.paginate(
            "/zarr/", params={"dandiset": zarr_dandiset.dandiset_id}
        )
    ] == [published.zarr]


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "before,after,message",
    [
        (None, "dandiset.yaml\n", "Creating"),
        ("", "dandiset.yaml\n", "Appending"),
        ("*.log", "*.log\ndandiset.yaml\n", "Appending"),
        ("*.log\n", "*.log\ndandiset.yaml\n", "Appending"),
        ("dandiset.yaml\n", None, None),
        ("*.log\n /dandiset.yaml \n", None, None),
    ],
)
def test_ensure_bidsignore_entry(
    before: str | None,
    after: str | None,
    message: str | None,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bidsignore = tmp_path / ".bidsignore"
    if before is not None:
        bidsignore.write_text(before)
    with caplog.at_level(logging.INFO, logger="dandi"):
        assert _ensure_bidsignore_entry(tmp_path) is (after is not None)
    assert bidsignore.read_text() == (before if after is None else after)
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    if message is None:
        assert infos == []
    else:
        (info,) = infos
        assert info.startswith(message)


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "before,after",
    [(None, "dandiset.yaml\n"), ("*.log\n", "*.log\ndandiset.yaml\n")],
)
def test_upload_bids_adds_dandiset_yaml_to_bidsignore(
    before: str | None, after: str, bids_dandiset: SampleDandiset
) -> None:
    bidsignore = bids_dandiset.dspath / ".bidsignore"
    if before is None:
        bidsignore.unlink()
    else:
        bidsignore.write_text(before)
    # .bidsignore is to be uploaded even though it is not among the paths
    bids_dandiset.upload([bids_dandiset.dspath / "README"])
    assert bidsignore.read_text() == after
    assert sorted(asset.path for asset in bids_dandiset.dandiset.get_assets()) == [
        ".bidsignore",
        "README",
    ]


@pytest.mark.ai_generated
def test_upload_non_bids_no_bidsignore(text_dandiset: SampleDandiset) -> None:
    text_dandiset.upload()
    assert not (text_dandiset.dspath / ".bidsignore").exists()
