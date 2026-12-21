import os
from pathlib import Path

import click
from click.testing import CliRunner
import pytest

from ..cmd_download import download
from ...consts import dandiset_metadata_file, known_instances
from ...download import DownloadBIDS, DownloadExisting, DownloadFormat, PathType

DEFAULT_DOWNLOAD_KWARGS = {
    "existing": DownloadExisting.ERROR,
    "format": DownloadFormat.PYOUT,
    "jobs": 6,
    "jobs_per_zarr": None,
    "get_metadata": True,
    "get_assets": True,
    "preserve_tree": False,
    "sync": None,
    "zarr_filters": (),
    "path_type": PathType.EXACT,
    "bids": DownloadBIDS.AUTO,
}


def test_download_defaults(mocker):
    mock_download = mocker.patch("dandi.download.download")
    r = CliRunner().invoke(download)
    assert r.exit_code == 0
    mock_download.assert_called_once_with((), os.curdir, **DEFAULT_DOWNLOAD_KWARGS)


def test_download_all_types(mocker):
    mock_download = mocker.patch("dandi.download.download")
    r = CliRunner().invoke(download, ["--download", "all"])
    assert r.exit_code == 0
    mock_download.assert_called_once_with((), os.curdir, **DEFAULT_DOWNLOAD_KWARGS)


def test_download_metadata_only(mocker):
    mock_download = mocker.patch("dandi.download.download")
    r = CliRunner().invoke(download, ["--download", "dandiset.yaml"])
    assert r.exit_code == 0
    mock_download.assert_called_once_with(
        (), os.curdir, **{**DEFAULT_DOWNLOAD_KWARGS, "get_assets": False}
    )


def test_download_assets_only(mocker):
    mock_download = mocker.patch("dandi.download.download")
    r = CliRunner().invoke(download, ["--download", "assets"])
    assert r.exit_code == 0
    mock_download.assert_called_once_with(
        (), os.curdir, **{**DEFAULT_DOWNLOAD_KWARGS, "get_metadata": False}
    )


def test_download_bad_type(mocker):
    mock_download = mocker.patch("dandi.download.download")
    r = CliRunner().invoke(download, ["--download", "foo"], standalone_mode=False)
    assert r.exit_code != 0
    assert isinstance(r.exception, click.UsageError)
    assert (
        str(r.exception)
        == "'foo': invalid value; must be one of: assets, dandiset.yaml, all"
    )
    mock_download.assert_not_called()


def _invoke_in_dandiset(mocker, tmp_path, monkeypatch, instance, expected_url):
    mock_download = mocker.patch("dandi.download.download")
    runner = CliRunner()
    with monkeypatch.context() as m:
        m.chdir(tmp_path)
        Path(dandiset_metadata_file).write_text("identifier: '123456'\n")
        r = runner.invoke(download, ["-i", instance])
    assert r.exit_code == 0
    mock_download.assert_called_once_with(
        [expected_url], os.curdir, **DEFAULT_DOWNLOAD_KWARGS
    )


def test_download_gui_instance_in_dandiset(mocker, tmp_path, monkeypatch):
    _invoke_in_dandiset(
        mocker,
        tmp_path,
        monkeypatch,
        "dandi",
        "https://dandiarchive.org/#/dandiset/123456/draft",
    )


@pytest.mark.skipif(
    bool(known_instances["dandi-api-local-docker-tests"].gui),
    reason="this instance now has GUI URL",
)
def test_download_api_instance_in_dandiset(mocker, tmp_path, monkeypatch):
    _invoke_in_dandiset(
        mocker,
        tmp_path,
        monkeypatch,
        "dandi-api-local-docker-tests",
        "http://localhost:8000/api/dandisets/123456/",
    )


def test_download_url_instance_match(mocker):
    mock_download = mocker.patch("dandi.download.download")
    r = CliRunner().invoke(
        download,
        [
            "-i",
            "dandi-api-local-docker-tests",
            "http://localhost:8000/api/dandisets/123456/",
        ],
    )
    assert r.exit_code == 0
    mock_download.assert_called_once_with(
        ("http://localhost:8000/api/dandisets/123456/",),
        os.curdir,
        **DEFAULT_DOWNLOAD_KWARGS,
    )


def test_download_url_instance_conflict(mocker):
    mock_download = mocker.patch("dandi.download.download")
    r = CliRunner().invoke(
        download,
        ["-i", "dandi", "http://localhost:8000/api/dandisets/123456/"],
        standalone_mode=False,
    )
    assert r.exit_code != 0
    assert isinstance(r.exception, click.ClickException)
    assert (
        str(r.exception)
        == "http://localhost:8000/api/dandisets/123456/ does not point to 'dandi' instance"
    )
    mock_download.assert_not_called()


@pytest.mark.ai_generated
def test_download_bids(mocker):
    mock_download = mocker.patch("dandi.download.download")
    r = CliRunner().invoke(download, ["--bids", "yes"])
    assert r.exit_code == 0
    mock_download.assert_called_once_with(
        (), os.curdir, **{**DEFAULT_DOWNLOAD_KWARGS, "bids": DownloadBIDS.YES}
    )
