from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import partial
from glob import glob
import json
import logging
from multiprocessing import Manager, Process
import os
import os.path
from pathlib import Path
import re
from shutil import rmtree
from threading import Lock
import time
from typing import Any
from unittest import mock

from dandischema.models import ID_PATTERN, DigestType
import numpy as np
import pytest
from pytest_mock import MockerFixture
import requests
from requests.exceptions import HTTPError
import responses
import zarr

import dandi.download

from .fixtures import SampleDandiset, SampleDandisetFactory
from .skip import mark
from .test_helpers import (
    TWO_ARRAY_ZARR_LAYOUT,
    assert_dirtrees_eq,
    make_zarr_pending,
    zarr_format_of,
)
from ..consts import DRAFT, MTIME_TOLERANCE, SyncMode, dandiset_metadata_file
from ..dandiapi import AssetType, RemoteZarrAsset
from ..dandiarchive import DandisetURL, parse_dandi_url
from ..download import (
    DownloadDirectory,
    Downloader,
    DownloadExisting,
    DownloadFormat,
    PathType,
    ProgressCombiner,
    PYOUTHelper,
    _check_attempts_and_sleep,
    _download_file,
    _download_zarr,
    download,
)
from ..exceptions import NotFoundError
from ..misctypes import Digest
from ..support.digests import Digester
from ..utils import list_paths, yaml_load
from ..zarr_filter import ZarrFilter, make_zarr_entry_filter


# both urls point to 000027 (lean test dataset), and both draft and "released"
# version have only a single file ATM
@mark.skipif_no_network
@pytest.mark.parametrize(
    "url",
    [  # Should go through API
        "https://dandiarchive.org/dandiset/000027/0.210831.2033",
        # Drafts do not go through API ATM, but that should not be visible to user
        "https://dandiarchive.org/dandiset/000027/draft",
    ],
)
def test_download_000027(
    url: str, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    ret = download(url, tmp_path)  # type: ignore[func-returns-value]
    assert not ret  # we return nothing ATM, might want to "generate"
    dsdir = tmp_path / "000027"
    assert list_paths(dsdir, dirs=True) == [
        dsdir / "dandiset.yaml",
        dsdir / "sub-RAT123",
        dsdir / "sub-RAT123" / "sub-RAT123.nwb",
    ]
    # and checksum should be correct as well
    assert (
        Digester(["md5"])(dsdir / "sub-RAT123" / "sub-RAT123.nwb")["md5"]
        == "33318fd510094e4304868b4a481d4a5a"
    )
    # redownload - since already exist there should be an exception if we are
    # not using pyout
    with pytest.raises(FileExistsError):
        download(url, tmp_path, format=DownloadFormat.DEBUG)
    assert "FileExistsError" not in capsys.readouterr().out
    # Generic error should be raised if we are using pyout/parallelization
    with pytest.raises(RuntimeError) as exc:
        download(url, tmp_path)
    assert "FileExistsError" in capsys.readouterr().out
    assert "Encountered 1 error while downloading" in str(exc)

    # TODO: somehow get that status report about what was downloaded and what not
    download(url, tmp_path, existing=DownloadExisting.SKIP)  # TODO: check that skipped
    download(
        url, tmp_path, existing=DownloadExisting.OVERWRITE
    )  # TODO: check that redownloaded
    download(
        url, tmp_path, existing=DownloadExisting.REFRESH
    )  # TODO: check that skipped (the same)


@mark.skipif_no_network
@pytest.mark.parametrize(
    "url",
    [  # Should go through API
        "https://dandiarchive.org/dandiset/000027/0.210831.2033",
        # Drafts do not go through API ATM, but that should not be visible to user
        "https://dandiarchive.org/dandiset/000027/draft",
    ],
)
def test_download_000027_metadata_only(url: str, tmp_path: Path) -> None:
    ret = download(url, tmp_path, get_assets=False)  # type: ignore[func-returns-value]
    assert not ret  # we return nothing ATM, might want to "generate"
    dsdir = tmp_path / "000027"
    assert list_paths(dsdir, dirs=True) == [dsdir / "dandiset.yaml"]


@mark.skipif_no_network
@pytest.mark.parametrize(
    "url",
    [  # Should go through API
        "https://dandiarchive.org/dandiset/000027/0.210831.2033",
        # Drafts do not go through API ATM, but that should not be visible to user
        "https://dandiarchive.org/dandiset/000027/draft",
    ],
)
def test_download_000027_assets_only(url: str, tmp_path: Path) -> None:
    ret = download(url, tmp_path, get_metadata=False)  # type: ignore[func-returns-value]
    assert not ret  # we return nothing ATM, might want to "generate"
    dsdir = tmp_path / "000027"
    assert list_paths(dsdir, dirs=True) == [
        dsdir / "sub-RAT123",
        dsdir / "sub-RAT123" / "sub-RAT123.nwb",
    ]


@mark.skipif_no_network
@pytest.mark.parametrize("resizer", [lambda sz: 0, lambda sz: sz // 2, lambda sz: sz])
@pytest.mark.parametrize("version", ["0.210831.2033", DRAFT])
@pytest.mark.parametrize("break_download", [False, True])
def test_download_000027_resume(
    tmp_path: Path, resizer: Callable[[int], int], version: str, break_download: bool
) -> None:
    url = f"https://dandiarchive.org/dandiset/000027/{version}"
    digester = Digester()
    download(url, tmp_path, get_metadata=False)
    dsdir = tmp_path / "000027"
    nwb = dsdir / "sub-RAT123" / "sub-RAT123.nwb"
    digests = digester(str(nwb))
    dldir = nwb.with_name(nwb.name + ".dandidownload")
    dldir.mkdir()
    dlfile = dldir / "file"
    nwb.rename(dlfile)
    size = dlfile.stat().st_size
    os.truncate(dlfile, resizer(size))
    if break_download:
        bad_load = b"bad"
        if resizer(size) == size:  # no truncation
            os.truncate(dlfile, size - len(bad_load))
        with open(dlfile, "ab") as f:
            f.write(bad_load)
    with (dldir / "checksum").open("w") as fp:
        json.dump(digests, fp)

    with pytest.raises(RuntimeError) if break_download else nullcontext():
        download(url, tmp_path, get_metadata=False)
    assert list_paths(dsdir, dirs=True) == [
        dsdir / "sub-RAT123",
        dsdir / "sub-RAT123" / "sub-RAT123.nwb",
    ]
    assert nwb.stat().st_size == size
    if break_download:
        assert digester(str(nwb)) != digests
    else:
        assert digester(str(nwb)) == digests


@pytest.fixture()
def coarse_mtime_fs(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[[float], None]]:
    """Simulate a filesystem that does not store sub-second mtimes

    Yields a callable taking the granularity (in seconds) with which mtimes
    should be stored; until it is called, mtimes are stored as given.  This is
    done by patching `os.utime()` to quantize the times it is asked to set,
    which is what filesystems such as those on mounted Windows volumes, FAT and
    exFAT effectively do -- real (ext4/XFS/tmpfs) temporary directories store
    mtimes with nanosecond resolution and so cannot exercise this behavior.
    """
    real_utime = os.utime
    granularity = 0.0

    def quantizing_utime(
        path: Any, times: Any = None, *, ns: Any = None, **kwargs: Any
    ) -> None:
        # `os.utime()` accepts the times either as seconds (`times`) or as
        # nanoseconds (`ns`, used by e.g. `shutil.copystat()`), never both, so
        # quantize whichever was given and forward it the same way
        if granularity:
            if times is not None:
                times = tuple(t // granularity * granularity for t in times)
            if ns is not None:
                ns_granularity = int(granularity * 1_000_000_000)
                ns = tuple(n // ns_granularity * ns_granularity for n in ns)
        if ns is not None:
            real_utime(path, ns=ns, **kwargs)
        else:
            real_utime(path, times, **kwargs)

    def set_granularity(value: float) -> None:
        nonlocal granularity
        granularity = value

    monkeypatch.setattr(os, "utime", quantizing_utime)
    yield set_granularity


#: An arbitrary asset mtime with a non-zero sub-second component, i.e. one that
#: does not survive a round trip through a filesystem storing whole seconds only
COARSE_MTIME_RECORD = datetime(2026, 8, 22, 15, 21, 21, 651000, tzinfo=timezone.utc)

COARSE_MTIME_CONTENT = b"This is test text.\n"


@pytest.mark.ai_generated
@pytest.mark.parametrize("granularity", [0.0, 1.0, 2.0])
def test_download_file_refresh_coarse_mtime_fs(
    tmp_path: Path, coarse_mtime_fs: Callable[[float], None], granularity: float
) -> None:
    """`existing=refresh` must skip an unchanged file no matter how coarsely the
    filesystem stores the mtime that we ourselves set after downloading it.

    Regression test for https://github.com/dandi/dandi-cli/issues/1907 , where
    every file of a dandiset was redownloaded on every run whenever the
    destination did not store sub-second mtimes (a mounted Windows volume,
    FAT/exFAT, some network filesystems).
    """
    coarse_mtime_fs(granularity)
    path = tmp_path / "file.txt"
    downloads = 0

    def downloader(start_at: int = 0) -> Iterator[bytes]:
        nonlocal downloads
        downloads += 1
        yield COARSE_MTIME_CONTENT[start_at:]

    def download_it(existing: DownloadExisting) -> list[dict]:
        return list(
            _download_file(
                downloader,
                path,
                tmp_path,
                Lock(),
                size=len(COARSE_MTIME_CONTENT),
                mtime=COARSE_MTIME_RECORD,
                existing=existing,
            )
        )

    assert {"status": "setting mtime"} in download_it(DownloadExisting.ERROR)
    assert path.read_bytes() == COARSE_MTIME_CONTENT
    assert downloads == 1

    # The refresh pass must not transfer anything at all, however coarsely the
    # filesystem happened to store the mtime just set
    downloads = 0
    assert download_it(DownloadExisting.REFRESH) == [
        {
            "status": "skipped",
            "message": "same time and size",
            "size": len(COARSE_MTIME_CONTENT),
        }
    ]
    assert downloads == 0


@pytest.mark.ai_generated
def test_download_file_refresh_reports_mtime_mismatch(
    tmp_path: Path,
    coarse_mtime_fs: Callable[[float], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A genuinely out-of-date file is still redownloaded, and the rejected skip
    reports both timestamps, their delta, and the tolerance applied."""
    coarse_mtime_fs(1.0)
    path = tmp_path / "file.txt"
    path.write_bytes(COARSE_MTIME_CONTENT)
    # The local copy is an hour older than the record, i.e. out of date by far
    # more than any filesystem's mtime granularity
    stale = COARSE_MTIME_RECORD - timedelta(hours=1)
    os.utime(path, (time.time(), stale.timestamp()))

    def downloader(start_at: int = 0) -> Iterator[bytes]:
        yield COARSE_MTIME_CONTENT[start_at:]

    statuses = list(
        _download_file(
            downloader,
            path,
            tmp_path,
            Lock(),
            size=len(COARSE_MTIME_CONTENT),
            mtime=COARSE_MTIME_RECORD,
            existing=DownloadExisting.REFRESH,
        )
    )
    assert {"status": "downloading"} in statuses

    (msg,) = [
        r.getMessage() for r in caplog.records if "Redownloading" in r.getMessage()
    ]
    assert "same attributes: ['size']" in msg
    assert f"tolerance: {MTIME_TOLERANCE:g} s" in msg
    # The record's mtime is reported in full, so that someone reading the log
    # can see what it was compared against.  The local one is not asserted on:
    # it is whatever the filesystem stored, which is the point of the test.
    assert f"record mtime: {COARSE_MTIME_RECORD}" in msg


def test_download_newest_version(text_dandiset: SampleDandiset, tmp_path: Path) -> None:
    dandiset = text_dandiset.dandiset
    dandiset_id = text_dandiset.dandiset_id
    download(dandiset.api_url, tmp_path)
    assert (tmp_path / dandiset_id / "file.txt").read_text() == "This is test text.\n"
    dandiset.wait_until_valid()
    dandiset.publish()
    (text_dandiset.dspath / "file.txt").write_text("This is different text.\n")
    text_dandiset.upload()
    rmtree(tmp_path / dandiset_id)
    download(dandiset.api_url, tmp_path)
    assert (tmp_path / dandiset_id / "file.txt").read_text() == "This is test text.\n"


def test_download_folder(text_dandiset: SampleDandiset, tmp_path: Path) -> None:
    dandiset_id = text_dandiset.dandiset_id
    download(
        f"dandi://{text_dandiset.api.instance_id}/{dandiset_id}/subdir2/", tmp_path
    )
    assert list_paths(tmp_path, dirs=True) == [
        tmp_path / "subdir2",
        tmp_path / "subdir2" / "banana.txt",
        tmp_path / "subdir2" / "coconut.txt",
    ]
    assert (tmp_path / "subdir2" / "banana.txt").read_text() == "Banana\n"
    assert (tmp_path / "subdir2" / "coconut.txt").read_text() == "Coconut\n"


def test_download_folder_preserve_tree(
    text_dandiset: SampleDandiset, tmp_path: Path
) -> None:
    dandiset_id = text_dandiset.dandiset_id
    download(
        f"dandi://{text_dandiset.api.instance_id}/{dandiset_id}/subdir2/",
        tmp_path,
        preserve_tree=True,
    )
    assert list_paths(tmp_path, dirs=True) == [
        tmp_path / dandiset_id,
        tmp_path / dandiset_id / "dandiset.yaml",
        tmp_path / dandiset_id / "subdir2",
        tmp_path / dandiset_id / "subdir2" / "banana.txt",
        tmp_path / dandiset_id / "subdir2" / "coconut.txt",
    ]
    assert (tmp_path / dandiset_id / "subdir2" / "banana.txt").read_text() == "Banana\n"
    assert (
        tmp_path / dandiset_id / "subdir2" / "coconut.txt"
    ).read_text() == "Coconut\n"


def test_download_item(text_dandiset: SampleDandiset, tmp_path: Path) -> None:
    dandiset_id = text_dandiset.dandiset_id
    download(
        f"dandi://{text_dandiset.api.instance_id}/{dandiset_id}/subdir2/coconut.txt",
        tmp_path,
    )
    assert list_paths(tmp_path, dirs=True) == [tmp_path / "coconut.txt"]
    assert (tmp_path / "coconut.txt").read_text() == "Coconut\n"


def test_download_item_preserve_tree(
    text_dandiset: SampleDandiset, tmp_path: Path
) -> None:
    dandiset_id = text_dandiset.dandiset_id
    download(
        f"dandi://{text_dandiset.api.instance_id}/{dandiset_id}/subdir2/coconut.txt",
        tmp_path,
        preserve_tree=True,
    )
    assert list_paths(tmp_path, dirs=True) == [
        tmp_path / dandiset_id,
        tmp_path / dandiset_id / "dandiset.yaml",
        tmp_path / dandiset_id / "subdir2",
        tmp_path / dandiset_id / "subdir2" / "coconut.txt",
    ]
    assert (
        tmp_path / dandiset_id / "subdir2" / "coconut.txt"
    ).read_text() == "Coconut\n"


def test_download_dandiset_yaml(text_dandiset: SampleDandiset, tmp_path: Path) -> None:
    dandiset_id = text_dandiset.dandiset_id
    download(
        f"dandi://{text_dandiset.api.instance_id}/{dandiset_id}/dandiset.yaml",
        tmp_path,
    )
    assert list_paths(tmp_path, dirs=True) == [tmp_path / dandiset_metadata_file]
    with (tmp_path / dandiset_metadata_file).open(encoding="utf-8") as fp:
        metadata = yaml_load(fp)
    assert re.match(rf"^{ID_PATTERN}:{dandiset_id}/draft$", metadata["id"])


def test_download_asset_id(text_dandiset: SampleDandiset, tmp_path: Path) -> None:
    asset = text_dandiset.dandiset.get_asset_by_path("subdir2/coconut.txt")
    download(asset.download_url, tmp_path)
    assert list_paths(tmp_path, dirs=True) == [tmp_path / "coconut.txt"]
    assert (tmp_path / "coconut.txt").read_text() == "Coconut\n"


def test_download_asset_id_only(text_dandiset: SampleDandiset, tmp_path: Path) -> None:
    asset = text_dandiset.dandiset.get_asset_by_path("subdir2/coconut.txt")
    download(asset.base_download_url, tmp_path)
    assert list_paths(tmp_path, dirs=True) == [tmp_path / "coconut.txt"]
    assert (tmp_path / "coconut.txt").read_text() == "Coconut\n"


def test_download_asset_id_only_preserve_tree(
    text_dandiset: SampleDandiset, tmp_path: Path
) -> None:
    asset = text_dandiset.dandiset.get_asset_by_path("subdir2/coconut.txt")
    download(asset.base_download_url, tmp_path, preserve_tree=True)
    assert list_paths(tmp_path, dirs=False) == [tmp_path / "subdir2" / "coconut.txt"]
    assert (tmp_path / "subdir2" / "coconut.txt").read_text() == "Coconut\n"


def test_download_asset_by_equal_prefix(
    text_dandiset: SampleDandiset, tmp_path: Path
) -> None:
    download(
        f"{text_dandiset.dandiset.version_api_url}assets/?path=subdir1/apple.txt",
        tmp_path,
    )
    assert list_paths(tmp_path, dirs=True) == [tmp_path / "apple.txt"]
    assert (tmp_path / "apple.txt").read_text() == "Apple\n"


def _prep_sync_download(
    mocker: MockerFixture,
    text_dandiset: SampleDandiset,
    tmp_path: Path,
    return_value: str | None,
) -> tuple[Path, mock.MagicMock]:
    text_dandiset.dandiset.get_asset_by_path("file.txt").delete()
    dspath = tmp_path / text_dandiset.dandiset_id
    os.rename(text_dandiset.dspath, dspath)
    confirm_mock = mocker.patch(
        "dandi.download.abbrev_prompt", return_value=return_value
    )
    return dspath, confirm_mock


@pytest.mark.parametrize("confirm", [True, False])
def test_download_sync(
    confirm: bool, mocker: MockerFixture, text_dandiset: SampleDandiset, tmp_path: Path
) -> None:
    dspath, confirm_mock = _prep_sync_download(
        mocker, text_dandiset, tmp_path, "yes" if confirm else "no"
    )
    download(
        f"dandi://{text_dandiset.api.instance_id}/{text_dandiset.dandiset_id}",
        tmp_path,
        existing=DownloadExisting.OVERWRITE,
        sync=True,
    )
    confirm_mock.assert_called_with("Delete 1 local asset?", "yes", "no", "list")
    if confirm:
        assert not (dspath / "file.txt").exists()
    else:
        assert (dspath / "file.txt").exists()


@pytest.mark.ai_generated
def test_download_sync_do(
    mocker: MockerFixture, text_dandiset: SampleDandiset, tmp_path: Path
) -> None:
    dspath, confirm_mock = _prep_sync_download(mocker, text_dandiset, tmp_path, None)
    download(
        f"dandi://{text_dandiset.api.instance_id}/{text_dandiset.dandiset_id}",
        tmp_path,
        existing=DownloadExisting.OVERWRITE,
        sync=SyncMode.DO,
    )
    confirm_mock.assert_not_called()
    assert not (dspath / "file.txt").exists()


def _prep_sync_delete_two_assets(
    mocker: MockerFixture, text_dandiset: SampleDandiset
) -> mock.MagicMock:
    text_dandiset.dandiset.get_asset_by_path("file.txt").delete()
    text_dandiset.dandiset.get_asset_by_path("subdir2/banana.txt").delete()
    return mocker.patch("dandi.download.abbrev_prompt", return_value="yes")


def test_download_sync_folder(
    mocker: MockerFixture, text_dandiset: SampleDandiset
) -> None:
    confirm_mock = _prep_sync_delete_two_assets(mocker, text_dandiset)
    download(
        f"dandi://{text_dandiset.api.instance_id}/{text_dandiset.dandiset_id}/subdir2/",
        text_dandiset.dspath,
        existing=DownloadExisting.OVERWRITE,
        sync=True,
    )
    confirm_mock.assert_called_with("Delete 1 local asset?", "yes", "no", "list")
    assert (text_dandiset.dspath / "file.txt").exists()
    assert not (text_dandiset.dspath / "subdir2" / "banana.txt").exists()


def test_download_sync_list(
    capsys: pytest.CaptureFixture[str],
    mocker: MockerFixture,
    text_dandiset: SampleDandiset,
    tmp_path: Path,
) -> None:
    text_dandiset.dandiset.get_asset_by_path("file.txt").delete()
    dspath = tmp_path / text_dandiset.dandiset_id
    os.rename(text_dandiset.dspath, dspath)
    input_mock = mocker.patch("dandi.utils.input", side_effect=["list", "yes"])
    download(
        f"dandi://{text_dandiset.api.instance_id}/{text_dandiset.dandiset_id}",
        tmp_path,
        existing=DownloadExisting.OVERWRITE,
        sync=True,
    )
    assert not (dspath / "file.txt").exists()
    assert input_mock.call_args_list == [
        mocker.call("Delete 1 local asset? ([y]es/[n]o/[l]ist): "),
        mocker.call("Delete 1 local asset? ([y]es/[n]o/[l]ist): "),
    ]
    assert capsys.readouterr().out.splitlines()[-1] == str(dspath / "file.txt")


def test_download_sync_zarr(
    mocker: MockerFixture, zarr_dandiset: SampleDandiset, tmp_path: Path
) -> None:
    zarr_dandiset.dandiset.get_asset_by_path("sample.zarr").delete()
    dspath = tmp_path / zarr_dandiset.dandiset_id
    os.rename(zarr_dandiset.dspath, dspath)
    confirm_mock = mocker.patch("dandi.download.abbrev_prompt", return_value="yes")
    download(
        zarr_dandiset.dandiset.version_api_url,
        tmp_path,
        existing=DownloadExisting.OVERWRITE,
        sync=True,
    )
    confirm_mock.assert_called_with("Delete 1 local asset?", "yes", "no", "list")
    assert not (dspath / "sample.zarr").exists()


@responses.activate
def test_download_no_blobDateModified(
    text_dandiset: SampleDandiset, tmp_path: Path
) -> None:
    # Regression test for #806
    responses.add_passthru(re.compile("^http"))
    dandiset = text_dandiset.dandiset
    asset = dandiset.get_asset_by_path("file.txt")
    metadata = asset.get_raw_metadata()
    del metadata["blobDateModified"]
    responses.add(responses.GET, asset.api_url, json=metadata)
    download(dandiset.api_url, tmp_path)


@responses.activate
def test_download_metadata404(text_dandiset: SampleDandiset, tmp_path: Path) -> None:
    responses.add_passthru(re.compile("^http"))
    asset = text_dandiset.dandiset.get_asset_by_path("subdir1/apple.txt")
    responses.add(responses.GET, asset.api_url, status=404)
    statuses = list(
        Downloader(
            url=DandisetURL(
                instance=text_dandiset.api.instance,
                dandiset_id=text_dandiset.dandiset.identifier,
                version_id=text_dandiset.dandiset.version_id,
            ),
            output_dir=tmp_path,
            existing=DownloadExisting.ERROR,
            get_metadata=True,
            get_assets=True,
            preserve_tree=False,
            jobs_per_zarr=None,
            on_error="raise",
        ).download_generator()
    )
    errors = [s for s in statuses if s.get("status") == "error"]
    assert errors == [
        {
            "path": os.path.join(text_dandiset.dandiset_id, "subdir1", "apple.txt"),
            "status": "error",
            "message": f"No such asset: {asset}",
        }
    ]
    assert list_paths(tmp_path, dirs=True) == [
        tmp_path / text_dandiset.dandiset_id,
        tmp_path / text_dandiset.dandiset_id / dandiset_metadata_file,
        tmp_path / text_dandiset.dandiset_id / "file.txt",
        tmp_path / text_dandiset.dandiset_id / "subdir2",
        tmp_path / text_dandiset.dandiset_id / "subdir2" / "banana.txt",
        tmp_path / text_dandiset.dandiset_id / "subdir2" / "coconut.txt",
    ]


def test_download_zarr(tmp_path: Path, zarr_dandiset: SampleDandiset) -> None:
    download(zarr_dandiset.dandiset.version_api_url, tmp_path)
    assert_dirtrees_eq(
        zarr_dandiset.dspath / "sample.zarr",
        tmp_path / zarr_dandiset.dandiset_id / "sample.zarr",
    )


@pytest.mark.ai_generated
def test_download_zarr_not_ingested(
    caplog: pytest.LogCaptureFixture, tmp_path: Path, zarr_dandiset: SampleDandiset
) -> None:
    """
    A Zarr which the server has not ingested yet, and so has no checksum, is
    downloaded without verifying its checksum.
    """
    (asset,) = zarr_dandiset.dandiset.get_assets()
    assert isinstance(asset, RemoteZarrAsset)
    make_zarr_pending(asset)
    with pytest.raises(NotFoundError):
        asset.get_digest()

    statuses = _zarr_download_statuses(zarr_dandiset, tmp_path)

    assert any(s.get("checksum") == "-" for s in statuses)
    assert not any(s.get("status") == "error" for s in statuses)
    assert "has not computed the Zarr's checksum yet" in caplog.text
    assert_dirtrees_eq(
        zarr_dandiset.dspath / "sample.zarr",
        tmp_path / zarr_dandiset.dandiset_id / "sample.zarr",
    )


@pytest.mark.ai_generated
def test_download_zarr_checksum_differs(
    mocker: MockerFixture, tmp_path: Path, zarr_dandiset: SampleDandiset
) -> None:
    """
    A downloaded Zarr whose checksum differs from the one the server reports
    is reported as an error.
    """
    (asset,) = zarr_dandiset.dandiset.get_assets()
    assert isinstance(asset, RemoteZarrAsset)
    checksum = asset.get_digest().value
    bogus = "0" * 32 + "-1--1"
    mocker.patch.object(
        RemoteZarrAsset,
        "get_digest",
        return_value=Digest(algorithm=DigestType.dandi_zarr_checksum, value=bogus),
    )

    statuses = _zarr_download_statuses(zarr_dandiset, tmp_path)

    (differs,) = [s for s in statuses if s.get("checksum") == "differs"]
    assert differs["path"] == str(Path(zarr_dandiset.dandiset_id, "sample.zarr"))
    assert differs["status"] == "error"
    assert differs["message"] == f"Zarr checksum: downloaded {checksum} != {bogus}"
    assert {"status": "done", "path": differs["path"]} not in statuses


def _zarr_download_statuses(
    dandiset: SampleDandiset,
    output_dir: Path,
    existing: DownloadExisting = DownloadExisting.ERROR,
) -> list[dict]:
    return list(
        Downloader(
            url=DandisetURL(
                instance=dandiset.api.instance,
                dandiset_id=dandiset.dandiset.identifier,
                version_id=dandiset.dandiset.version_id,
            ),
            output_dir=output_dir,
            existing=existing,
            get_metadata=True,
            get_assets=True,
            preserve_tree=False,
            jobs_per_zarr=None,
            on_error="raise",
        ).download_generator()
    )


@pytest.mark.ai_generated
def test_download_zarr_clean_no_deleting_status(
    tmp_path: Path, zarr_dandiset: SampleDandiset
) -> None:
    # On a fresh, first-time download every local file corresponds to a remote
    # entry, so nothing is deleted and the "deleting extra files" status must
    # not be emitted.
    statuses = _zarr_download_statuses(zarr_dandiset, tmp_path)
    assert not any(s.get("status") == "deleting extra files" for s in statuses)
    assert_dirtrees_eq(
        zarr_dandiset.dspath / "sample.zarr",
        tmp_path / zarr_dandiset.dandiset_id / "sample.zarr",
    )


@pytest.mark.ai_generated
def test_download_zarr_deletes_orphan_files(
    tmp_path: Path, zarr_dandiset: SampleDandiset
) -> None:
    # First download cleanly.
    download(zarr_dandiset.dandiset.version_api_url, tmp_path)
    zarr_root = tmp_path / zarr_dandiset.dandiset_id / "sample.zarr"
    # Introduce orphaned local files (and a now-extra subdirectory) that do not
    # correspond to any remote Zarr entry.
    orphan_file = zarr_root / "orphan.bin"
    orphan_file.write_bytes(b"not a real zarr entry")
    orphan_dir = zarr_root / "orphan_dir"
    orphan_dir.mkdir()
    (orphan_dir / "nested_orphan.bin").write_bytes(b"also extra")
    assert orphan_file.exists()
    assert orphan_dir.exists()
    # Re-download: cleanup must remove the orphans and announce it.
    statuses = _zarr_download_statuses(
        zarr_dandiset, tmp_path, existing=DownloadExisting.OVERWRITE
    )
    assert any(s.get("status") == "deleting extra files" for s in statuses)
    assert not orphan_file.exists()
    assert not orphan_dir.exists()
    assert_dirtrees_eq(
        zarr_dandiset.dspath / "sample.zarr",
        zarr_root,
    )


def test_download_different_zarr(tmp_path: Path, zarr_dandiset: SampleDandiset) -> None:
    dd = tmp_path / zarr_dandiset.dandiset_id
    dd.mkdir()
    zarr.save(dd / "sample.zarr", np.eye(5))
    download(
        zarr_dandiset.dandiset.version_api_url,
        tmp_path,
        existing=DownloadExisting.OVERWRITE_DIFFERENT,
    )
    assert_dirtrees_eq(
        zarr_dandiset.dspath / "sample.zarr",
        tmp_path / zarr_dandiset.dandiset_id / "sample.zarr",
    )


def test_download_different_zarr_onto_excluded_dotfiles(
    tmp_path: Path, zarr_dandiset: SampleDandiset
) -> None:
    dd = tmp_path / zarr_dandiset.dandiset_id
    dd.mkdir()
    zarr_path = dd / "sample.zarr"
    zarr.save(zarr_path, np.eye(5))
    # `zarr_dandiset` was uploaded with default ``zarr.save`` — its on-disk
    # layout (and therefore the layout we expect to see after download) is
    # V2 for zarr-python 2.x, V3 for zarr-python 3.x.
    layout = TWO_ARRAY_ZARR_LAYOUT[zarr_format_of(zarr_dandiset.dspath / "sample.zarr")]
    (zarr_path / ".git").touch()
    (zarr_path / ".dandi").mkdir()
    (zarr_path / ".dandi" / "somefile.txt").touch()
    (zarr_path / ".datalad").mkdir()
    (zarr_path / ".gitattributes").touch()
    (zarr_path / "arr_0").mkdir()
    (zarr_path / "arr_0" / ".gitmodules").touch()
    download(
        zarr_dandiset.dandiset.version_api_url,
        tmp_path,
        existing=DownloadExisting.OVERWRITE_DIFFERENT,
    )
    dotfile_paths = [
        zarr_path / ".dandi",
        zarr_path / ".dandi" / "somefile.txt",
        zarr_path / ".datalad",
        zarr_path / ".git",
        zarr_path / ".gitattributes",
        zarr_path / "arr_0" / ".gitmodules",
    ]
    zarr_paths = [zarr_path / p for p in layout["files_and_dirs"]]
    assert list_paths(zarr_path, dirs=True, exclude_vcs=False) == sorted(
        set(dotfile_paths + zarr_paths)
    )


def test_download_different_zarr_delete_dir(
    new_dandiset: SampleDandiset, tmp_path: Path
) -> None:
    d = new_dandiset.dandiset
    dspath = new_dandiset.dspath
    zarr.save(dspath / "sample.zarr", np.eye(5))
    # The single-array ``np.eye(5)`` Zarr has a flatter layout than the
    # two-array Zarr below: in V2 no subdirs at all; in V3 only ``c/``
    # (the chunk container) rather than ``arr_0/`` and ``arr_1/``. This
    # is the contrast the test exercises — downloading the smaller Zarr
    # must delete the extra ``arr_*`` subdirs of the bigger one.
    initial_subdirs = {p.name for p in (dspath / "sample.zarr").iterdir() if p.is_dir()}
    if zarr_format_of(dspath / "sample.zarr") == "2":
        assert initial_subdirs == set()
    else:
        assert initial_subdirs == {"c"}
    new_dandiset.upload()
    dd = tmp_path / d.identifier
    dd.mkdir(parents=True, exist_ok=True)
    zarr.save(dd / "sample.zarr", np.arange(1000), np.arange(1000, 0, -1))
    assert any(p.is_dir() for p in (dd / "sample.zarr").iterdir())
    download(d.version_api_url, tmp_path, existing=DownloadExisting.OVERWRITE_DIFFERENT)
    assert_dirtrees_eq(dspath / "sample.zarr", dd / "sample.zarr")


def test_download_zarr_to_nonzarr_path(
    tmp_path: Path, zarr_dandiset: SampleDandiset
) -> None:
    dd = tmp_path / zarr_dandiset.dandiset_id
    dd.mkdir()
    (dd / "sample.zarr").write_text("This is not a Zarr.\n")
    download(
        zarr_dandiset.dandiset.version_api_url,
        tmp_path,
        existing=DownloadExisting.OVERWRITE_DIFFERENT,
    )
    assert_dirtrees_eq(
        zarr_dandiset.dspath / "sample.zarr",
        tmp_path / zarr_dandiset.dandiset_id / "sample.zarr",
    )


def test_download_nonzarr_to_zarr_path(
    new_dandiset: SampleDandiset, tmp_path: Path
) -> None:
    d = new_dandiset.dandiset
    (new_dandiset.dspath / "sample.zarr").write_text("This is not a Zarr.\n")
    new_dandiset.upload(allow_any_path=True)
    dd = tmp_path / d.identifier
    dd.mkdir(parents=True, exist_ok=True)
    zarr.save(dd / "sample.zarr", np.arange(1000), np.arange(1000, 0, -1))
    download(d.version_api_url, tmp_path, existing=DownloadExisting.OVERWRITE_DIFFERENT)
    assert (dd / "sample.zarr").is_file()
    assert (dd / "sample.zarr").read_text() == "This is not a Zarr.\n"


def test_download_zarr_asset_id_only(
    zarr_dandiset: SampleDandiset, tmp_path: Path
) -> None:
    asset = zarr_dandiset.dandiset.get_asset_by_path("sample.zarr")
    download(asset.base_download_url, tmp_path)
    assert list(tmp_path.iterdir()) == [tmp_path / "sample.zarr"]
    assert_dirtrees_eq(zarr_dandiset.dspath / "sample.zarr", tmp_path / "sample.zarr")


def test_download_zarr_subdir_has_only_subdirs(
    tmp_path: Path, new_dandiset: SampleDandiset
) -> None:
    zf = new_dandiset.dspath / "sample.zarr"
    zf.mkdir()
    (zf / "dirs").mkdir()
    (zf / "dirs" / "apple").mkdir()
    (zf / "dirs" / "apple" / "file.txt").write_text("Apple\n")
    (zf / "dirs" / "banana").mkdir()
    (zf / "dirs" / "banana" / "file.txt").write_text("Banana\n")
    (zf / "dirs" / "coconut").mkdir()
    (zf / "dirs" / "coconut" / "file.txt").write_text("Coconut\n")
    new_dandiset.upload(validation="skip")
    download(new_dandiset.dandiset.version_api_url, tmp_path)
    assert_dirtrees_eq(zf, tmp_path / new_dandiset.dandiset_id / "sample.zarr")


@pytest.mark.parametrize(
    "zarr_size,file_qty,inputs,expected",
    [
        (  # 0
            42,
            1,
            [
                ("lonely.txt", {"size": 42}),
                ("lonely.txt", {"status": "downloading"}),
                ("lonely.txt", {"done": 0, "done%": 0.0}),
                ("lonely.txt", {"done": 20, "done%": 20 / 42 * 100}),
                ("lonely.txt", {"done": 40, "done%": 40 / 42 * 100}),
                ("lonely.txt", {"done": 42, "done%": 100.0}),
                ("lonely.txt", {"checksum": "ok"}),
                ("lonely.txt", {"status": "setting mtime"}),
                ("lonely.txt", {"status": "done"}),
            ],
            [
                {"size": 42},
                {"status": "downloading"},
                {"done": 0, "done%": 0.0},
                {"done": 20, "done%": 20 / 42 * 100},
                {"done": 40, "done%": 40 / 42 * 100},
                {"done": 42, "done%": 100.0},
                {"done": 42, "done%": 100.0, "status": "done", "message": "1 done"},
            ],
        ),
        (  # 1
            169,
            2,
            [
                ("apple.txt", {"size": 42}),
                ("banana.txt", {"size": 127}),
                ("apple.txt", {"status": "downloading"}),
                ("banana.txt", {"status": "downloading"}),
                ("apple.txt", {"done": 0, "done%": 0.0}),
                ("banana.txt", {"done": 0, "done%": 0.0}),
                ("apple.txt", {"done": 20, "done%": 20 / 42 * 100}),
                ("banana.txt", {"done": 40, "done%": 40 / 127 * 100}),
                ("apple.txt", {"done": 40, "done%": 40 / 42 * 100}),
                ("banana.txt", {"done": 80, "done%": 80 / 127 * 100}),
                ("apple.txt", {"done": 42, "done%": 100.0}),
                ("banana.txt", {"done": 120, "done%": 120 / 127 * 100}),
                ("apple.txt", {"checksum": "ok"}),
                ("banana.txt", {"done": 127, "done%": 100.0}),
                ("apple.txt", {"status": "setting mtime"}),
                ("banana.txt", {"checksum": "ok"}),
                ("apple.txt", {"status": "done"}),
                ("banana.txt", {"status": "setting mtime"}),
                ("banana.txt", {"status": "done"}),
            ],
            [
                {"size": 169},
                {"status": "downloading"},
                {"done": 0, "done%": 0.0},
                {"done": 0, "done%": 0.0},
                {"done": 20, "done%": 20 / 169 * 100},
                {"done": 60, "done%": 60 / 169 * 100},
                {"done": 80, "done%": 80 / 169 * 100},
                {"done": 120, "done%": 120 / 169 * 100},
                {"done": 122, "done%": 122 / 169 * 100},
                {"done": 162, "done%": 162 / 169 * 100},
                {"done": 169, "done%": 100.0},
                {"done": 169, "done%": 100.0, "message": "1 done"},
                {"done": 169, "done%": 100.0, "status": "done", "message": "2 done"},
            ],
        ),
        (  # 2
            169,
            2,
            [
                ("apple.txt", {"size": 42}),
                ("apple.txt", {"status": "downloading"}),
                ("apple.txt", {"done": 0, "done%": 0.0}),
                ("apple.txt", {"done": 20, "done%": 20 / 42 * 100}),
                ("banana.txt", {"size": 127}),
                ("apple.txt", {"done": 40, "done%": 40 / 42 * 100}),
                ("banana.txt", {"status": "downloading"}),
                ("apple.txt", {"done": 42, "done%": 100.0}),
                ("banana.txt", {"done": 0, "done%": 0.0}),
                ("apple.txt", {"checksum": "ok"}),
                ("banana.txt", {"done": 40, "done%": 40 / 127 * 100}),
                ("apple.txt", {"status": "setting mtime"}),
                ("banana.txt", {"done": 80, "done%": 80 / 127 * 100}),
                ("apple.txt", {"status": "done"}),
                ("banana.txt", {"done": 120, "done%": 120 / 127 * 100}),
                ("banana.txt", {"done": 127, "done%": 100.0}),
                ("banana.txt", {"checksum": "ok"}),
                ("banana.txt", {"status": "setting mtime"}),
                ("banana.txt", {"status": "done"}),
            ],
            [
                {"size": 169},
                {"status": "downloading"},
                {"done": 0, "done%": 0.0},
                {"done": 20, "done%": 20 / 169 * 100},
                {"done": 20, "done%": 20 / 169 * 100},
                {"done": 40, "done%": 40 / 169 * 100},
                {"done": 42, "done%": 42 / 169 * 100},
                {"done": 42, "done%": 42 / 169 * 100},
                {"done": 82, "done%": 82 / 169 * 100},
                {"done": 122, "done%": 122 / 169 * 100},
                {"done": 122, "done%": 122 / 169 * 100, "message": "1 done"},
                {"done": 162, "done%": 162 / 169 * 100},
                {"done": 169, "done%": 169 / 169 * 100},
                {
                    "done": 169,
                    "done%": 169 / 169 * 100,
                    "status": "done",
                    "message": "2 done",
                },
            ],
        ),
        (  # 3
            169,
            2,
            [
                ("apple.txt", {"size": 42}),
                ("apple.txt", {"status": "downloading"}),
                ("apple.txt", {"done": 0, "done%": 0.0}),
                ("apple.txt", {"done": 20, "done%": 20 / 42 * 100}),
                ("apple.txt", {"done": 40, "done%": 40 / 42 * 100}),
                ("apple.txt", {"done": 42, "done%": 100.0}),
                ("apple.txt", {"checksum": "ok"}),
                ("apple.txt", {"status": "setting mtime"}),
                ("apple.txt", {"status": "done"}),
                ("banana.txt", {"size": 127}),
                ("banana.txt", {"status": "downloading"}),
                ("banana.txt", {"done": 0, "done%": 0.0}),
                ("banana.txt", {"done": 40, "done%": 40 / 127 * 100}),
                ("banana.txt", {"done": 80, "done%": 80 / 127 * 100}),
                ("banana.txt", {"done": 120, "done%": 120 / 127 * 100}),
                ("banana.txt", {"done": 127, "done%": 100.0}),
                ("banana.txt", {"checksum": "ok"}),
                ("banana.txt", {"status": "setting mtime"}),
                ("banana.txt", {"status": "done"}),
            ],
            [
                {"size": 169},
                {"status": "downloading"},
                {"done": 0, "done%": 0.0},
                {"done": 20, "done%": 20 / 169 * 100},
                {"done": 40, "done%": 40 / 169 * 100},
                {"done": 42, "done%": 42 / 169 * 100},
                {"done": 42, "done%": 42 / 169 * 100, "message": "1 done"},
                {"done": 42, "done%": 42 / 169 * 100},
                {"done": 82, "done%": 82 / 169 * 100},
                {"done": 122, "done%": 122 / 169 * 100},
                {"done": 162, "done%": 162 / 169 * 100},
                {"done": 169, "done%": 100.0},
                {"done": 169, "done%": 100.0, "status": "done", "message": "2 done"},
            ],
        ),
        (  # 4
            169,
            2,
            [
                ("apple.txt", {"size": 42}),
                ("banana.txt", {"size": 127}),
                ("apple.txt", {"status": "downloading"}),
                ("banana.txt", {"status": "downloading"}),
                ("apple.txt", {"done": 0, "done%": 0.0}),
                ("banana.txt", {"done": 0, "done%": 0.0}),
                ("apple.txt", {"done": 20, "done%": 20 / 42 * 100}),
                ("banana.txt", {"done": 40, "done%": 40 / 127 * 100}),
                ("apple.txt", {"done": 40, "done%": 40 / 42 * 100}),
                ("banana.txt", {"status": "error", "message": "Internet broke"}),
                ("apple.txt", {"done": 42, "done%": 100.0}),
                ("apple.txt", {"checksum": "ok"}),
                ("apple.txt", {"status": "setting mtime"}),
                ("apple.txt", {"status": "done"}),
            ],
            [
                {"size": 169},
                {"status": "downloading"},
                {"done": 0, "done%": 0.0},
                {"done": 0, "done%": 0.0},
                {"done": 20, "done%": 20 / 169 * 100},
                {"done": 60, "done%": 60 / 169 * 100},
                {"done": 80, "done%": 80 / 169 * 100},
                {"done": 40, "done%": 40 / 169 * 100, "message": "1 errored"},
                {"done": 42, "done%": 42 / 169 * 100},
                {
                    "done": 42,
                    "done%": 42 / 169 * 100,
                    "status": "error",
                    "message": "1 done, 1 errored",
                },
            ],
        ),
        (  # 5
            0,
            1,
            [("lonely.txt", {"status": "skipped", "message": "already exists"})],
            [{"status": "skipped", "message": "1 skipped"}],
        ),
        (  # 6
            169,
            2,
            [
                ("apple.txt", {"size": 42}),
                (
                    "banana.txt",
                    {"size": 127, "status": "skipped", "message": "already exists"},
                ),
                ("apple.txt", {"status": "downloading"}),
                ("apple.txt", {"done": 0, "done%": 0.0}),
                ("apple.txt", {"done": 20, "done%": 20 / 42 * 100}),
                ("apple.txt", {"done": 40, "done%": 40 / 42 * 100}),
                ("apple.txt", {"done": 42, "done%": 100.0}),
                ("apple.txt", {"checksum": "ok"}),
                ("apple.txt", {"status": "setting mtime"}),
                ("apple.txt", {"status": "done"}),
            ],
            [
                {"size": 169},
                {"done": 127, "done%": (127 + 0) / 169 * 100, "message": "1 skipped"},
                {"status": "downloading"},
                {"done": 127 + 0, "done%": (127 + 0) / 169 * 100},
                {"done": 127 + 20, "done%": (127 + 20) / 169 * 100},
                {"done": 127 + 40, "done%": (127 + 40) / 169 * 100},
                {"done": 127 + 42, "done%": 100.0},
                {
                    "done": 127 + 42,
                    "done%": 100.0,
                    "status": "done",
                    "message": "1 done, 1 skipped",
                },
            ],
        ),
        (  # 7
            169,
            2,
            [
                ("apple.txt", {"size": 42}),
                ("banana.txt", {"size": 127}),
                ("apple.txt", {"status": "downloading"}),
                ("banana.txt", {"status": "downloading"}),
                ("apple.txt", {"done": 0, "done%": 0.0}),
                ("banana.txt", {"done": 0, "done%": 0.0}),
                ("apple.txt", {"done": 20, "done%": 20 / 42 * 100}),
                ("banana.txt", {"done": 40, "done%": 40 / 127 * 100}),
                ("apple.txt", {"done": 40, "done%": 40 / 42 * 100}),
                ("banana.txt", {"done": 80, "done%": 80 / 127 * 100}),
                ("apple.txt", {"done": 42, "done%": 100.0}),
                ("banana.txt", {"done": 120, "done%": 120 / 127 * 100}),
                ("apple.txt", {"checksum": "ok"}),
                ("banana.txt", {"done": 127, "done%": 100.0}),
                ("apple.txt", {"status": "setting mtime"}),
                (
                    "banana.txt",
                    {
                        "checksum": "differs",
                        "status": "error",
                        "message": "Checksum differs",
                    },
                ),
                ("apple.txt", {"status": "done"}),
            ],
            [
                {"size": 169},
                {"status": "downloading"},
                {"done": 0, "done%": 0.0},
                {"done": 0, "done%": 0.0},
                {"done": 20, "done%": 20 / 169 * 100},
                {"done": 60, "done%": 60 / 169 * 100},
                {"done": 80, "done%": 80 / 169 * 100},
                {"done": 120, "done%": 120 / 169 * 100},
                {"done": 122, "done%": 122 / 169 * 100},
                {"done": 162, "done%": 162 / 169 * 100},
                {"done": 169, "done%": 100.0},
                {"done": 169, "done%": 100.0, "message": "1 errored"},
                {
                    "done": 169,
                    "done%": 100.0,
                    "status": "error",
                    "message": "1 done, 1 errored",
                },
            ],
        ),
        (  # 8
            179,
            3,
            [
                ("apple.txt", {"size": 42}),
                ("banana.txt", {"size": 127}),
                ("apple.txt", {"status": "downloading"}),
                ("banana.txt", {"status": "downloading"}),
                (
                    "coconut",
                    {"size": 10, "status": "skipped", "message": "already exists"},
                ),
                ("apple.txt", {"done": 0, "done%": 0.0}),
                ("banana.txt", {"done": 0, "done%": 0.0}),
                ("apple.txt", {"done": 20, "done%": 20 / 42 * 100}),
                ("banana.txt", {"done": 40, "done%": 40 / 127 * 100}),
                ("apple.txt", {"done": 40, "done%": 40 / 42 * 100}),
                ("banana.txt", {"done": 80, "done%": 80 / 127 * 100}),
                ("apple.txt", {"done": 42, "done%": 100.0}),
                (
                    "apple.txt",
                    {
                        "checksum": "differs",
                        "status": "error",
                        "message": "Checksum differs",
                    },
                ),
                ("banana.txt", {"done": 120, "done%": 120 / 127 * 100}),
                ("banana.txt", {"done": 127, "done%": 100.0}),
                ("banana.txt", {"checksum": "ok"}),
                ("banana.txt", {"status": "setting mtime"}),
                ("banana.txt", {"status": "done"}),
            ],
            [
                {"size": 179},
                {"status": "downloading"},
                {"done": 10, "done%": 10 / 179 * 100, "message": "1 skipped"},
                {"done": 10, "done%": 10 / 179 * 100},
                {"done": 10, "done%": 10 / 179 * 100},
                {"done": 10 + 20, "done%": (10 + 20) / 179 * 100},
                {"done": 10 + 60, "done%": (10 + 60) / 179 * 100},
                {"done": 10 + 80, "done%": (10 + 80) / 179 * 100},
                {"done": 10 + 120, "done%": (10 + 120) / 179 * 100},
                {"done": 10 + 122, "done%": (10 + 122) / 179 * 100},
                {
                    "done": 10 + 122,
                    "done%": (10 + 122) / 179 * 100,
                    "message": "1 errored, 1 skipped",
                },
                {"done": 10 + 162, "done%": (10 + 162) / 179 * 100},
                {"done": 179, "done%": 100.0},
                {
                    "done": 179,
                    "done%": 100.0,
                    "status": "error",
                    "message": "1 done, 1 errored, 1 skipped",
                },
            ],
        ),
    ],
)
def test_progress_combiner(
    zarr_size: int, file_qty: int, inputs: list[tuple[str, dict]], expected: list[dict]
) -> None:
    pc = ProgressCombiner(zarr_size=zarr_size, file_qty=file_qty)
    outputs: list[dict] = []
    for path, status in inputs:
        outputs.extend(pc.feed(path, status))
    assert outputs == expected


def test_download_multiple_urls(
    text_dandiset: SampleDandiset,
    tmp_path: Path,
    sample_dandiset_factory: SampleDandisetFactory,
) -> None:
    # We can't request both `text_dandiset` and `zarr_dandiset`, as those will
    # end up using the same `new_dandiset`.  Hence, we need to fall back to
    # using `sample_dandiset_factory` here.
    zarr_dandiset = sample_dandiset_factory.mkdandiset("Sample Zarr Dandiset")
    zarr_local = zarr_dandiset.dspath / "sample.zarr"
    zarr.save(zarr_local, np.arange(1000), np.arange(1000, 0, -1))
    layout = TWO_ARRAY_ZARR_LAYOUT[zarr_format_of(zarr_local)]
    zarr_dandiset.upload()

    download([text_dandiset.dandiset.api_url, zarr_dandiset.dandiset.api_url], tmp_path)
    zarr_root = tmp_path / zarr_dandiset.dandiset_id / "sample.zarr"
    assert list_paths(tmp_path) == [
        tmp_path / text_dandiset.dandiset_id / "dandiset.yaml",
        tmp_path / text_dandiset.dandiset_id / "file.txt",
        tmp_path / text_dandiset.dandiset_id / "subdir1" / "apple.txt",
        tmp_path / text_dandiset.dandiset_id / "subdir2" / "banana.txt",
        tmp_path / text_dandiset.dandiset_id / "subdir2" / "coconut.txt",
        tmp_path / zarr_dandiset.dandiset_id / "dandiset.yaml",
        *[zarr_root / p for p in layout["files"]],
    ]


def _assert_glob_download(tmp_path: Path) -> None:
    assert list_paths(tmp_path, dirs=True) == [
        tmp_path / "subdir1",
        tmp_path / "subdir1" / "apple.txt",
        tmp_path / "subdir2",
        tmp_path / "subdir2" / "banana.txt",
        tmp_path / "subdir2" / "coconut.txt",
    ]
    assert (tmp_path / "subdir1" / "apple.txt").read_text() == "Apple\n"
    assert (tmp_path / "subdir2" / "banana.txt").read_text() == "Banana\n"
    assert (tmp_path / "subdir2" / "coconut.txt").read_text() == "Coconut\n"


def test_download_glob_option(text_dandiset: SampleDandiset, tmp_path: Path) -> None:
    dandiset_id = text_dandiset.dandiset_id
    download(
        f"dandi://{text_dandiset.api.instance_id}/{dandiset_id}/s*.Txt",
        tmp_path,
        path_type=PathType.GLOB,
    )
    _assert_glob_download(tmp_path)


def test_download_glob_url(text_dandiset: SampleDandiset, tmp_path: Path) -> None:
    download(f"{text_dandiset.dandiset.version_api_url}assets/?glob=s*.Txt", tmp_path)
    _assert_glob_download(tmp_path)


def test_download_sync_glob(
    mocker: MockerFixture, text_dandiset: SampleDandiset
) -> None:
    confirm_mock = _prep_sync_delete_two_assets(mocker, text_dandiset)
    download(
        f"{text_dandiset.dandiset.version_api_url}assets/?glob=s*.Txt",
        text_dandiset.dspath,
        existing=DownloadExisting.OVERWRITE,
        sync=True,
    )
    confirm_mock.assert_called_with("Delete 1 local asset?", "yes", "no", "list")
    assert (text_dandiset.dspath / "file.txt").exists()
    assert not (text_dandiset.dspath / "subdir2" / "banana.txt").exists()


@pytest.mark.parametrize(
    "url",
    [
        "dandi://{instance_id}/{dandiset_id}/does/not/exist/",
        "{api_url}/dandisets/{dandiset_id}/versions/draft/assets/?path=does/not/exist",
        "{api_url}/dandisets/{dandiset_id}/versions/draft/assets/?glob=d*/*/*st",
    ],
)
def test_download_nonexistent_multiasset(
    text_dandiset: SampleDandiset, tmp_path: Path, url: str
) -> None:
    with pytest.raises(NotFoundError):
        download(
            url.format(
                instance_id=text_dandiset.api.instance_id,
                api_url=text_dandiset.dandiset.api_url,
                dandiset_id=text_dandiset.dandiset_id,
            ),
            tmp_path,
        )
    assert list(tmp_path.iterdir()) == []


def test_download_empty_dandiset(new_dandiset: SampleDandiset, tmp_path: Path) -> None:
    download(new_dandiset.dandiset.api_url, tmp_path)
    assert list_paths(tmp_path, dirs=True) == [
        tmp_path / new_dandiset.dandiset_id,
        tmp_path / new_dandiset.dandiset_id / "dandiset.yaml",
    ]


def test_download_empty_dandiset_and_nonexistent_multiasset(
    sample_dandiset_factory: SampleDandisetFactory,
    text_dandiset: SampleDandiset,
    tmp_path: Path,
) -> None:
    empty_dandiset = sample_dandiset_factory.mkdandiset("Empty Dandiset")
    with pytest.raises(NotFoundError):
        download(
            [
                empty_dandiset.dandiset.api_url,
                (
                    f"dandi://{text_dandiset.api.instance_id}"
                    f"/{text_dandiset.dandiset_id}/does/not/exist/"
                ),
            ],
            tmp_path,
        )
    assert list_paths(tmp_path, dirs=True) == [
        tmp_path / empty_dandiset.dandiset_id,
        tmp_path / empty_dandiset.dandiset_id / "dandiset.yaml",
    ]


def test_pyouthelper_time_remaining_1339():
    """
    Ensure that time remaining goes down!
    https://github.com/dandi/dandi-cli/issues/1339

    Since time.now() is called inside the agg methods, we
    simulate time elapsing by changing t0

    Assume downloading files totaling 100 arbitrary units at rates to trigger
    a few hours, then countdown to 0.
    check that ETA goes down like we want it to
    """

    helper = PYOUTHelper()
    helper.items_summary.size = 100

    # first check hours
    # 5 hours remaining = 50% done in 60*60*5
    helper.items_summary.t0 = time.time() - (60 * 60 * 5)
    done = helper.agg_done(iter([50]))
    assert done[-1] == "ETA: 5 hours<"

    # 5 minutes remaining = 50% done in 60 * 5
    helper.items_summary.t0 = time.time() - (5 * 60)
    done = helper.agg_done(iter([50]))
    assert done[-1] == "ETA: 5 minutes<"

    # countdown the last 10 seconds!
    for i in range(11):
        helper.items_summary.t0 = time.time() - (100 - (10 - i))
        done = helper.agg_done(iter([100 - (10 - i)]))
        if i == 9:
            assert done[-1] == "ETA: a second<"
        elif i == 10:
            # once done, dont print ETA
            assert len(done) == 2
        else:
            assert done[-1] == f"ETA: {10 - i} seconds<"


@mark.skipif_on_windows  # https://github.com/pytest-dev/pytest/issues/12964
def test_DownloadDirectory_basic(tmp_path: Path) -> None:
    with DownloadDirectory(tmp_path, digests={}) as dl:
        assert dl.dirpath.exists()
        assert dl.writefile.exists()
        assert dl.writefile.stat().st_size == 0
        assert dl.offset == 0

        dl.append(b"123")
        assert dl.fp is not None
        dl.fp.flush()  # appends are not flushed automatically
        assert dl.writefile.stat().st_size == 3
        assert dl.offset == 0  # doesn't change

        dl.append(b"456")
        inode_number = dl.writefile.stat().st_ino
        assert inode_number != tmp_path.stat().st_ino

    # but after we are done - should be a full file!
    assert tmp_path.stat().st_size == 6
    assert tmp_path.read_bytes() == b"123456"
    # we moved the file, didn't copy (expensive)
    assert inode_number == tmp_path.stat().st_ino

    # no problem with overwriting with new content
    with DownloadDirectory(tmp_path, digests={}) as dl:
        dl.append(b"789")
    assert tmp_path.read_bytes() == b"789"

    # even if path is a directory which we "overwrite"
    tmp_path.unlink()
    tmp_path.mkdir()
    (tmp_path / "somedata.dat").write_text("content")
    with DownloadDirectory(tmp_path, digests={}) as dl:
        assert set(glob(f"{tmp_path}*")) == {str(tmp_path), str(dl.dirpath)}
        dl.append(b"123")
    assert tmp_path.read_bytes() == b"123"

    # no temp .dandidownload folder is left behind
    assert set(glob(f"{tmp_path}*")) == {str(tmp_path)}

    # test locking
    with Manager() as manager:
        results = manager.list()
        with DownloadDirectory(tmp_path, digests={}) as dl:
            dl.append(b"123")
            p1 = Process(target=_download_directory_subproc, args=(tmp_path, results))
            p1.start()
            p1.join()
        assert len(results) == 1
        assert results[0] == f"Could not acquire download lock for {tmp_path}"
    assert tmp_path.read_bytes() == b"123"


# needs to be a top-level function for pickling
def _download_directory_subproc(path, results):
    try:
        with DownloadDirectory(path, digests={}):
            results.append("re-entered fine")
    except Exception as exc:
        results.append(str(exc))


def test_DownloadDirectory_exc(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="dandi")
    # and now let's exit with exception
    with pytest.raises(RuntimeError):
        with DownloadDirectory(tmp_path, digests={}) as dl:
            dl.append(b"456")
            raise RuntimeError("Boom")
    assert (
        "dandi",
        10,
        f"{dl.dirpath} - entered __exit__ with position 3 with exception: "
        "<class 'RuntimeError'>, Boom",
    ) == caplog.record_tuples[-1]
    # and we left without cleanup but closed things up after ourselves
    assert tmp_path.exists()
    assert tmp_path.is_dir()
    assert dl.dirpath.exists()
    assert dl.fp is None
    assert dl.writefile.read_bytes() == b"456"


def test__check_attempts_and_sleep() -> None:
    f = partial(_check_attempts_and_sleep, Path("some/path"))

    response403 = requests.Response()
    response403.status_code = 403  # no retry

    response500 = requests.Response()
    response500.status_code = 500

    # we do retry if cause is unknown (no response)
    with mock.patch("time.sleep") as mock_sleep:
        assert f(HTTPError(), attempt=1, attempts_allowed=2) == 2
        mock_sleep.assert_called_once()
        assert mock_sleep.call_args.args[0] >= 0

    # or if some 500
    with mock.patch("time.sleep") as mock_sleep:
        assert f(HTTPError(response=response500), attempt=1, attempts_allowed=2) == 2
        mock_sleep.assert_called_once()
        assert mock_sleep.call_args.args[0] >= 0

    # do not bother if already at limit
    with mock.patch("time.sleep") as mock_sleep:
        assert f(HTTPError(), attempt=2, attempts_allowed=2) == 0
        mock_sleep.assert_not_called()

    # do not bother if 403
    with mock.patch("time.sleep") as mock_sleep:
        assert f(HTTPError(response=response403), attempt=1, attempts_allowed=2) == 0
        mock_sleep.assert_not_called()

    # And in case of "Aggressive setting" when DANDI_DOWNLOAD_AGGRESSIVE_RETRY
    # env var is set to 1, we retry if there was extra content downloaded
    # patch env var DANDI_DOWNLOAD_AGGRESSIVE_RETRY
    with mock.patch.dict(os.environ, {"DANDI_DOWNLOAD_AGGRESSIVE_RETRY": "1"}):
        with mock.patch("time.sleep") as mock_sleep:
            assert (
                f(HTTPError(), attempt=2, attempts_allowed=2, downloaded_in_attempt=0)
                == 0
            )
            mock_sleep.assert_not_called()

            assert (
                f(HTTPError(), attempt=2, attempts_allowed=2, downloaded_in_attempt=1)
                == 3
            )
            mock_sleep.assert_called_once()
            assert mock_sleep.call_args.args[0] >= 0


@pytest.mark.ai_generated
@pytest.mark.parametrize("status_code", [400, 403, 404])
def test__check_attempts_and_sleep_no_retry(status_code: int) -> None:
    response = requests.Response()
    response.status_code = status_code
    with mock.patch("time.sleep") as mock_sleep:
        assert (
            _check_attempts_and_sleep(
                Path("some/path"),
                HTTPError(response=response),
                attempt=1,
                attempts_allowed=2,
            )
            == 0
        )
        mock_sleep.assert_not_called()


@pytest.mark.parametrize("status_code", [429, 503])
def test__check_attempts_and_sleep_retries(status_code: int) -> None:
    f = partial(_check_attempts_and_sleep, Path("some/path"))

    response = requests.Response()
    response.status_code = status_code

    response.headers["Retry-After"] = "10"
    with mock.patch("time.sleep") as mock_sleep:
        assert f(HTTPError(response=response), attempt=1, attempts_allowed=2) == 2
        mock_sleep.assert_called_once()
        assert mock_sleep.call_args.args[0] == 10

    response.headers["Retry-After"] = "Wed, 21 Oct 2015 07:28:00 GMT"
    with mock.patch("time.sleep") as mock_sleep, mock.patch(
        "dandi.utils.datetime"
    ) as mock_datetime:
        # shifted by 2 minutes
        mock_datetime.datetime.now.return_value = parsedate_to_datetime(
            "Wed, 21 Oct 2015 07:26:00 GMT"
        )
        assert f(HTTPError(response=response), attempt=1, attempts_allowed=2) == 2
        mock_sleep.assert_called_once()
        assert mock_sleep.call_args.args[0] == 120

    # we would still sleep some time if Retry-After is not decypherable
    response.headers["Retry-After"] = "indecipherable"
    with mock.patch("time.sleep") as mock_sleep:
        assert (
            _check_attempts_and_sleep(
                Path("some/path"),
                HTTPError(response=response),
                attempt=1,
                attempts_allowed=2,
            )
            == 2
        )
        mock_sleep.assert_called_once()
        assert mock_sleep.call_args.args[0] > 0

    def check_retry_after(retry_after: str, now: str, sleeps: bool) -> None:
        response.headers["Retry-After"] = retry_after
        with mock.patch("time.sleep") as mock_sleep, mock.patch(
            "dandi.utils.datetime"
        ) as mock_datetime:
            mock_datetime.datetime.now.return_value = parsedate_to_datetime(now)
            assert f(HTTPError(response=response), attempt=1, attempts_allowed=2) == 2
            mock_sleep.assert_called_once()
            if sleeps:
                assert mock_sleep.call_args.args[0] > 0
            else:
                assert not mock_sleep.call_args.args[0]

    # shifted by 1 year! (too long) -- we do sleep some time
    check_retry_after(
        "Wed, 21 Oct 2016 07:28:00 GMT", "Wed, 21 Oct 2015 07:28:00 GMT", sleeps=True
    )

    # in the past second (too quick) -- we do not sleep really
    check_retry_after(
        "Wed, 21 Oct 2015 07:27:59 GMT", "Wed, 21 Oct 2015 07:28:00 GMT", sleeps=False
    )


# ---------- Partial Zarr download tests ----------


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "zarr_filters",
    [("glob:**/.z*", "glob:**/zarr.json"), ("metadata",)],
    ids=["glob", "alias"],
)
def test_download_zarr_metadata_only(
    tmp_path: Path, zarr_dandiset: SampleDandiset, zarr_filters: tuple[str, ...]
) -> None:
    """Download only the metadata files of a zarr asset.

    Zarr v2 stores metadata in dot-files (``.zarray``/``.zgroup``/``.zattrs``),
    while Zarr v3 uses ``zarr.json``.  Match both so the test is agnostic to
    the on-disk format produced by the installed zarr-python.
    """
    download(
        zarr_dandiset.dandiset.version_api_url, tmp_path, zarr_filters=zarr_filters
    )
    zarr_dir = tmp_path / zarr_dandiset.dandiset_id / "sample.zarr"
    assert zarr_dir.exists()
    all_files = list_paths(zarr_dir)
    assert len(all_files) > 0
    for f in all_files:
        assert (
            f.name.startswith(".z") or f.name == "zarr.json"
        ), f"Non-metadata file downloaded: {f}"


@pytest.mark.ai_generated
def test_download_zarr_filter_no_delete(
    tmp_path: Path, zarr_dandiset: SampleDandiset
) -> None:
    """Verify local files outside filter scope are NOT deleted during partial download."""
    dd = tmp_path / zarr_dandiset.dandiset_id
    dd.mkdir()
    zarr_dir = dd / "sample.zarr"
    zarr_dir.mkdir()
    # Create a pre-existing "extra" file
    extra = zarr_dir / "extra_local_file.txt"
    extra.write_text("should not be deleted")

    download(
        zarr_dandiset.dandiset.version_api_url,
        tmp_path,
        zarr_filters=("glob:**/.z*",),
        existing=DownloadExisting.OVERWRITE,
    )
    # The extra file should still exist (filter mode skips deletion)
    assert extra.exists(), "Local file outside filter scope was deleted"


@pytest.mark.ai_generated
def test_download_zarr_with_path_filter(
    tmp_path: Path, new_dandiset: SampleDandiset
) -> None:
    """Download only a specific subtree using path: filter."""
    zf = new_dandiset.dspath / "sample.zarr"
    zf.mkdir()
    (zf / "a").mkdir()
    (zf / "a" / "data.bin").write_text("data-a")
    (zf / "b").mkdir()
    (zf / "b" / "data.bin").write_text("data-b")
    new_dandiset.upload(validation="skip")

    download(
        new_dandiset.dandiset.version_api_url,
        tmp_path,
        zarr_filters=("path:a",),
    )
    zarr_dir = tmp_path / new_dandiset.dandiset_id / "sample.zarr"
    assert (zarr_dir / "a" / "data.bin").exists()
    assert not (zarr_dir / "b").exists(), "Files outside path filter were downloaded"


@pytest.mark.ai_generated
def test_download_zarr_filter_nonexistent(
    tmp_path: Path, zarr_dandiset: SampleDandiset
) -> None:
    """A filter matching nothing should download nothing, without error."""
    download(
        zarr_dandiset.dandiset.version_api_url,
        tmp_path,
        zarr_filters=("path:nonexistent/path",),
    )
    zarr_dir = tmp_path / zarr_dandiset.dandiset_id / "sample.zarr"
    if zarr_dir.exists():
        # Should have no actual data files
        data_files = [f for f in list_paths(zarr_dir) if not f.name.startswith(".")]
        assert len(data_files) == 0


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "url,zarr_filters,error",
    [
        (
            "https://dandiarchive.org/dandiset/000027",
            ("metadata",),
            "--sync and --zarr cannot be used together",
        ),
        (
            "dandi://dandi/000027/sample.zarr/0/0",
            (),
            "--sync cannot be used with a URL pointing inside a Zarr asset",
        ),
    ],
)
def test_download_zarr_sync_conflict(
    url: str, zarr_filters: tuple[str, ...], error: str
) -> None:
    """A partial zarr download and ``--sync`` are mutually exclusive."""
    with pytest.raises(ValueError, match=re.escape(error)):
        download(url, "/tmp/unused", sync=True, zarr_filters=zarr_filters)


def _make_downloader(
    url: str, tmp_path: Path, zarr_filters: Sequence[ZarrFilter] = ()
) -> Downloader:
    return Downloader(
        url=parse_dandi_url(url),
        output_dir=tmp_path,
        existing=DownloadExisting.ERROR,
        get_metadata=True,
        get_assets=True,
        preserve_tree=False,
        jobs_per_zarr=None,
        on_error="raise",
        zarr_filters=list(zarr_filters),
    )


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "url,zarr_filters,included,excluded,url_filters",
    [
        # A URL inside a zarr restricts that download to its subpath ...
        (
            "dandi://dandi/000108/sub-1/file.ome.zarr/0/0",
            (),
            ["0/0/.zarray"],
            ["1/1/.zarray"],
            [ZarrFilter("path", "0/0")],
        ),
        # ... and no other URL in the same invocation is affected
        ("dandi://dandi/000108/sub-2/other.ome.zarr", (), None, None, []),
        # ``--zarr`` filters apply to every asset, whatever the URL
        (
            "dandi://dandi/000108/sub-2/other.ome.zarr",
            (ZarrFilter("path", "a"),),
            ["a/data.bin"],
            ["b/data.bin"],
            [],
        ),
    ],
)
def test_downloader_zarr_filters(
    tmp_path: Path,
    url: str,
    zarr_filters: Sequence[ZarrFilter],
    included: list[str] | None,
    excluded: list[str] | None,
    url_filters: list[ZarrFilter],
) -> None:
    """Only the URL's own subpath filters its download; ``--zarr`` filters all.

    ``included``/``excluded`` of `None` means no filtering at all, i.e. the
    whole zarr is downloaded.  A non-empty ``url_filters`` marks the entries as
    named by the user, so matching none of them is an error.
    """
    dl = _make_downloader(url, tmp_path, zarr_filters)
    assert dl.url_zarr_filters == url_filters
    if included is None:
        assert dl.zarr_entry_filter is None
    else:
        assert dl.zarr_entry_filter is not None
        assert all(dl.zarr_entry_filter(p) for p in included)
        assert excluded is not None
        assert not any(dl.zarr_entry_filter(p) for p in excluded)


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "asset_path,leaves",
    [
        ("sub-1/file.txt", False),
        # Dots that do not make up a whole component are fine
        ("sub-1/..file.txt", False),
        ("sub-1/.../file.txt", False),
        ("../evil.txt", True),
        ("sub-1/../../evil.txt", True),
        # Only a leading slash is stripped, leaving "../evil.txt"
        ("/../evil.txt", True),
        # These leave the output directory on Windows
        ("..\\evil.txt", True),
        ("sub-1\\..\\..\\evil.txt", True),
        ("\\evil.txt", True),
        ("C:evil.txt", True),
        ("C:/evil.txt", True),
        ("\\\\host\\share\\evil.txt", True),
    ],
)
def test_download_asset_path_leaving_output_dir(
    tmp_path: Path, asset_path: str, leaves: bool
) -> None:
    """An asset path sent by the server cannot make us write outside of the
    output directory: such an asset is reported as an error instead"""
    _, targets, records = _download_mock_assets(tmp_path, [asset_path])
    if leaves:
        assert targets == []
        assert records == [_refused_asset_record(asset_path)]
    else:
        assert targets == [tmp_path / "000027" / asset_path]
        assert records == [{"status": "done", "path": str(Path("000027", asset_path))}]


@pytest.mark.ai_generated
def test_download_asset_path_leaving_output_dir_others_downloaded(
    tmp_path: Path,
) -> None:
    """Refusing an asset skips only that asset"""
    _, targets, records = _download_mock_assets(
        tmp_path, ["../evil.txt", "sub-1/file.txt"]
    )
    assert targets == [tmp_path / "000027" / "sub-1" / "file.txt"]
    assert records == [
        _refused_asset_record("../evil.txt"),
        {"status": "done", "path": str(Path("000027", "sub-1", "file.txt"))},
    ]


@pytest.mark.ai_generated
@mark.skipif_on_windows  # a backslash cannot be in a file name
def test_download_asset_path_leaving_output_dir_sync_keeps(tmp_path: Path) -> None:
    """With --sync, the local copy of a refused asset is not deleted"""
    local = tmp_path / "000027" / "\\evil.txt"
    local.parent.mkdir()
    local.write_text("old\n")
    (tmp_path / "000027" / "gone.txt").write_text("old\n")
    dl, targets, records = _download_mock_assets(tmp_path, ["\\evil.txt"])
    assert targets == []
    assert records == [_refused_asset_record("\\evil.txt")]
    assert dl.delete_for_sync() == [tmp_path / "000027" / "gone.txt"]


def _refused_asset_record(asset_path: str) -> dict:
    return {
        "path": asset_path,
        "status": "error",
        "message": f"Refusing to download asset {asset_path!r}: its path"
        " leads outside of the output directory",
    }


def _download_mock_assets(
    tmp_path: Path, asset_paths: list[str]
) -> tuple[Downloader, list[Path], list[dict]]:
    """Run `Downloader.download_generator()` for Dandiset 000027 on mock blob
    assets with the given paths; return the downloader, the paths passed to
    `_download_file()`, and the records yielded"""
    assets = []
    for asset_path in asset_paths:
        asset = mock.Mock(path=asset_path, asset_type=AssetType.BLOB)
        asset.get_raw_metadata.return_value = {
            "digest": {"dandi:dandi-etag": "0" * 32 + "-1"},
            "blobDateModified": "2026-01-01T00:00:00+00:00",
        }
        assets.append(asset)
    targets: list[Path] = []

    def download_file(_downloader: Any, path: Path, **_kwargs: Any) -> Iterator[dict]:
        targets.append(path)
        yield {"status": "done"}

    dl = _make_downloader("dandi://dandi/000027", tmp_path)
    with mock.patch.object(
        dl.url, "navigate", lambda **_: nullcontext((None, None, assets))
    ), mock.patch.object(dandi.download, "_download_file", download_file):
        records = list(dl.download_generator())
    return dl, targets, records


@pytest.mark.ai_generated
@pytest.mark.parametrize("ok_keys", [[], ["0/0"], ["0/0", "0/1"]])
def test_download_zarr_entry_leaving_zarr_dir(
    tmp_path: Path, ok_keys: list[str]
) -> None:
    """A Zarr entry key sent by the server cannot make us write outside of the
    Zarr's directory: such entries are skipped and the Zarr ends in one error,
    without deleting local files or verifying the Zarr's checksum"""
    bad_keys = ["../../evil.txt", "/tmp/evil.txt", "0\\..\\..\\evil.txt"]
    entries = []
    for key in bad_keys[:2] + ok_keys + bad_keys[2:]:
        entry = mock.MagicMock(
            digest=Digest(algorithm=DigestType.md5, value="0" * 32),
            size=1,
            modified=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        entry.configure_mock(**{"__str__.return_value": key})
        entries.append(entry)
    asset = mock.Mock(size=len(entries))
    asset.iterfiles.return_value = iter(entries)
    zarr_path = tmp_path / "x.zarr"
    zarr_path.mkdir()
    (zarr_path / "extra").write_text("local\n")
    targets: list[Path] = []

    def download_file(_downloader: Any, path: Path, **_kwargs: Any) -> Iterator[dict]:
        targets.append(path)
        yield {"status": "downloading"}
        yield {"status": "done"}

    with mock.patch.object(dandi.download, "_download_file", download_file):
        records = list(
            _download_zarr(
                asset,
                zarr_path,
                toplevel_path=tmp_path,
                existing=DownloadExisting.ERROR,
                lock=Lock(),
            )
        )
    assert sorted(targets) == sorted(zarr_path / k for k in ok_keys)
    assert records[-1] == {
        "status": "error",
        "message": "Refusing to download Zarr entries"
        f" {', '.join(map(repr, bad_keys))}:"
        " their paths lead outside of the Zarr's directory",
    }
    assert all(r.get("status") != "done" for r in records)
    assert (zarr_path / "extra").exists()
    asset.get_digest.assert_not_called()


def _upload_zarrs(ds: SampleDandiset, *names_subdirs: tuple[str, str]) -> None:
    """Upload a zarr per ``(name, subdirs)``, each subdir holding a `data.bin`."""
    for name, subdirs in names_subdirs:
        zf = ds.dspath / name
        zf.mkdir()
        for sub in subdirs:
            (zf / sub).mkdir()
            (zf / sub / "data.bin").write_text(f"data-{sub}")
    ds.upload(validation="skip")


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "suffix,whole_zarr",
    [
        # A subpath fetches only that subtree ...
        ("/a", False),
        # ... and a trailing slash below the boundary means the same
        ("/a/", False),
        # At the boundary, with or without a slash, the whole zarr is fetched
        ("", True),
        ("/", True),
    ],
)
def test_download_zarr_url_subpath(
    tmp_path: Path, new_dandiset: SampleDandiset, suffix: str, whole_zarr: bool
) -> None:
    """A URL inside a zarr fetches that subtree; a trailing slash is ignored."""
    _upload_zarrs(new_dandiset, ("sample.zarr", "ab"))
    download(
        f"dandi://{new_dandiset.api.instance_id}"
        f"/{new_dandiset.dandiset_id}/sample.zarr{suffix}",
        tmp_path,
    )
    zarr_dir = tmp_path / "sample.zarr"
    assert (zarr_dir / "a" / "data.bin").read_text() == "data-a"
    if whole_zarr:
        assert (zarr_dir / "b" / "data.bin").read_text() == "data-b"
    else:
        assert not (zarr_dir / "b").exists()


@pytest.mark.ai_generated
def test_download_url_subpath_of_non_zarr_asset(
    tmp_path: Path, new_dandiset: SampleDandiset
) -> None:
    """A subpath under a blob that merely *looks* like a Zarr is an error.

    The URL's subpath cannot be honoured, and downloading the whole blob
    instead would silently give the user something they did not ask for.
    """
    (new_dandiset.dspath / "sample.zarr").write_text("This is not a Zarr.\n")
    new_dandiset.upload(allow_any_path=True)
    with pytest.raises(RuntimeError, match="1 error while downloading"):
        download(
            f"dandi://{new_dandiset.api.instance_id}"
            f"/{new_dandiset.dandiset_id}/sample.zarr/0/0",
            tmp_path,
        )


@pytest.mark.ai_generated
def test_download_zarr_url_subpath_nonexistent(
    tmp_path: Path, new_dandiset: SampleDandiset, caplog: pytest.LogCaptureFixture
) -> None:
    """A URL naming a nonexistent path inside a Zarr asset errors out."""
    _upload_zarrs(new_dandiset, ("sample.zarr", "ab"))
    with pytest.raises(RuntimeError, match="1 error while downloading"):
        download(
            f"dandi://{new_dandiset.api.instance_id}"
            f"/{new_dandiset.dandiset_id}/sample.zarr/nonexistent",
            tmp_path,
        )
    assert "No entries in the Zarr asset match 'nonexistent'" in caplog.text


@pytest.mark.ai_generated
def test_download_zarr_url_subpath_does_not_filter_other_urls(
    tmp_path: Path, new_dandiset: SampleDandiset
) -> None:
    """A Zarr subpath in one URL must not restrict a second URL's download."""
    _upload_zarrs(new_dandiset, ("sample.zarr", "ab"), ("other.zarr", "cd"))
    prefix = f"dandi://{new_dandiset.api.instance_id}/{new_dandiset.dandiset_id}"
    download([f"{prefix}/sample.zarr/a", f"{prefix}/other.zarr"], tmp_path)
    # First URL: only the requested subtree
    assert (tmp_path / "sample.zarr" / "a" / "data.bin").exists()
    assert not (tmp_path / "sample.zarr" / "b").exists()
    # Second URL: the whole Zarr, unaffected by the first URL's subpath
    assert (tmp_path / "other.zarr" / "c" / "data.bin").read_text() == "data-c"
    assert (tmp_path / "other.zarr" / "d" / "data.bin").read_text() == "data-d"


class _FakeZarrEntry:
    """Minimal stand-in for a `RemoteZarrEntry` for `_download_zarr` tests."""

    def __init__(self, path: str, size: int = 10) -> None:
        self.path = path
        self.size = size
        self.digest = Digest(algorithm=DigestType.md5, value="0" * 32)
        self.modified = datetime(2024, 1, 1, tzinfo=timezone.utc)

    def __str__(self) -> str:
        return self.path

    def get_download_file_iter(self) -> Callable[[], Iterator[bytes]]:
        return lambda: iter([])


class _FakeZarrAsset:
    """Minimal stand-in for a `BaseRemoteZarrAsset` for `_download_zarr` tests."""

    def __init__(self, paths: Sequence[str]) -> None:
        self.paths = list(paths)
        self.size = 10 * len(self.paths)

    def iterfiles(self, prefix: str | None = None) -> Iterator[_FakeZarrEntry]:
        return iter([_FakeZarrEntry(p) for p in self.paths])


def _run_download_zarr(
    tmp_path: Path,
    paths: Sequence[str],
    filters: Sequence[ZarrFilter],
    required_filters: Sequence[ZarrFilter] = (),
) -> list[dict]:
    """Drive `_download_zarr` over a fake asset, stubbing out the file transfer."""
    with mock.patch.object(
        dandi.download,
        "_download_file",
        lambda *args, **kwargs: iter(
            [{"size": 10}, {"status": "downloading"}, {"status": "done"}]
        ),
    ):
        return list(
            dandi.download._download_zarr(
                _FakeZarrAsset(paths),  # type: ignore[arg-type]
                tmp_path / "sample.zarr",
                toplevel_path=tmp_path,
                existing=DownloadExisting.OVERWRITE,
                lock=Lock(),
                jobs=1,
                zarr_entry_filter=make_zarr_entry_filter(list(filters)),
                required_filters=list(required_filters),
            )
        )


NO_MATCH = "No entries in the Zarr asset match 'nonexistent'"


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "filters,required,error,downloads",
    [
        # A URL subpath matching nothing is an error ...
        ([ZarrFilter("path", "nonexistent")], True, NO_MATCH, False),
        # ... even when ``--zarr`` filters match and entries are downloaded
        (
            [ZarrFilter("path", "nonexistent"), ZarrFilter("glob", "**/.z*")],
            True,
            NO_MATCH,
            True,
        ),
        # Without a URL subpath, matching nothing is a silent no-op
        ([ZarrFilter("path", "nonexistent")], False, None, False),
        # A URL subpath that does match downloads without error
        ([ZarrFilter("path", "a")], True, None, True),
    ],
)
def test_download_zarr_required_filters(
    tmp_path: Path,
    filters: list[ZarrFilter],
    required: bool,
    error: str | None,
    downloads: bool,
) -> None:
    """Entries named by a URL must exist; ``--zarr`` filters need not match.

    ``required`` marks the first filter as URL-derived.  ``downloads`` says
    whether any entry was expected to be fetched, which is what distinguishes
    "matched nothing at all" from "matched only the ``--zarr`` filters".
    """
    out = _run_download_zarr(
        tmp_path,
        [".zgroup", "a/data.bin"],
        filters,
        required_filters=filters[:1] if required else (),
    )
    errors = [r for r in out if r.get("status") == "error"]
    assert [r["message"] for r in errors] == ([error] if error else [])
    assert any("size" in r or "done" in r for r in out) is downloads
    if error is None:
        assert out[-1] == {"status": "done"}
