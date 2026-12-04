from hashlib import md5
import json
import os
from pathlib import Path
from urllib.parse import quote

import click
from click.testing import CliRunner
import pytest
from pytest_mock import MockerFixture
import responses
from zarr_checksum.tree import ZarrChecksumTree

from ..cmd_download import download
from ...consts import (
    DOWNLOAD_SUFFIX,
    DandiInstance,
    dandiset_metadata_file,
    known_instances,
)
from ...download import DownloadExisting, DownloadFormat, PathType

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
@pytest.mark.parametrize(
    "access,storage_status,selected,start_at",
    [
        pytest.param("dandi:OpenAccess", 200, False, 0, id="public"),
        pytest.param("dandi:OpenAccess", 200, True, 0, id="public-single-key"),
        pytest.param("dandi:EmbargoedAccess", None, False, 0, id="embargoed"),
        pytest.param("dandi:OpenAccess", None, False, 0, id="no-storage-url"),
        pytest.param("dandi:OpenAccess", 403, False, 0, id="storage-denied"),
        pytest.param("dandi:OpenAccess", 404, False, 0, id="storage-missing"),
        pytest.param("dandi:OpenAccess", 500, True, 0, id="storage-retry"),
        pytest.param("dandi:OpenAccess", 206, True, 2, id="storage-resume"),
        pytest.param("dandi:OpenAccess", 401, True, 2, id="fallback-resume"),
    ],
)
@responses.activate(assert_all_requests_are_fired=False)
def test_download_zarr_storage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    access: str,
    storage_status: int | None,
    selected: bool,
    start_at: int,
) -> None:
    api = "https://archive.example/api"
    instance = DandiInstance(name="synthetic", gui=None, api=api)
    mocker.patch("dandi.dandiarchive.get_instance", return_value=instance)
    monkeypatch.setenv("SYNTHETIC_API_KEY", "test-token")
    # Authenticate the archive session even when the asset itself is public.
    auth = {"Authorization": "token test-token"}
    responses.get(f"{api}/auth/token", match=[responses.matchers.header_matcher(auth)])

    zarr_id = "00000000-0000-4000-8000-000000000001"
    asset_id = "00000000-0000-4000-8000-000000000002"
    asset_url = f"{api}/assets/{asset_id}/"
    storage = f"https://bucket.example/zarr/{zarr_id}/"
    selected_key = "scale/1 #%.chunk"
    chunk_files = {"scale/0": b"first", selected_key: b"second"}
    expected_files = (
        {selected_key: chunk_files[selected_key]} if selected else chunk_files
    )
    zarr_path = tmp_path / "sample.zarr"
    if start_at:
        partial_path = zarr_path / (selected_key + DOWNLOAD_SUFFIX)
        partial_path.mkdir(parents=True)
        content = chunk_files[selected_key]
        (partial_path / "file").write_bytes(content[:start_at])
        (partial_path / "checksum").write_text(
            json.dumps({"md5": md5(content).hexdigest()})
        )

    checksum = ZarrChecksumTree()
    entries = []
    timestamp = "2026-01-01T00:00:00Z"
    for key, content in chunk_files.items():
        etag = md5(content).hexdigest()
        checksum.add_leaf(Path(key), len(content), etag)
        entries.append(
            {"Key": key, "ETag": etag, "Size": len(content), "LastModified": timestamp}
        )
    content_urls = [asset_url + "download/"]
    if storage_status is not None or access == "dandi:EmbargoedAccess":
        content_urls.append(storage)
    responses.get(asset_url + "info/", status=401)
    responses.get(
        asset_url + "info/",
        match=[responses.matchers.header_matcher(auth)],
        json={
            "asset_id": asset_id,
            "path": "sample.zarr",
            "zarr": zarr_id,
            "size": sum(map(len, chunk_files.values())),
            "created": timestamp,
            "modified": timestamp,
            "metadata": {
                "access": [{"status": access}],
                "contentUrl": content_urls,
                "digest": {"dandi:dandi-zarr-checksum": str(checksum.process())},
            },
        },
    )
    files_url = f"{api}/zarr/{zarr_id}/files"
    next_url = files_url + "?page=2"
    first_page = responses.get(
        files_url,
        match=[responses.matchers.query_param_matcher({})],
        json={"count": 2, "next": next_url, "results": entries[:1]},
    )
    second_page = responses.get(next_url, json={"next": None, "results": entries[1:]})

    direct_requests = {}
    archive_requests = {}
    retry_requests = {}
    for key, content in chunk_files.items():
        offset = start_at if key == selected_key else 0
        range_header = {"Range": f"bytes={offset}-"} if offset else {}
        body = content[offset:]
        success_status = 206 if offset else 200
        if storage_status is not None:
            entry_url = storage + quote(key)
            if storage_status == 500:
                retry_requests[key] = responses.get(
                    entry_url, status=500, headers={"Retry-After": "0"}
                )
            direct_requests[key] = responses.get(
                entry_url,
                status=success_status if storage_status == 500 else storage_status,
                body=body,
                match=[responses.matchers.header_matcher(range_header)],
            )
        archive_requests[key] = responses.get(
            files_url + "/",
            status=success_status,
            body=body,
            match=[
                responses.matchers.query_param_matcher(
                    {"prefix": key, "download": "true"}
                ),
                responses.matchers.header_matcher({**auth, **range_header}),
            ],
        )

    args = ["--output-dir", str(tmp_path), "--format", "debug", asset_url]
    if selected:
        args[:0] = ["--zarr", f"path:{selected_key}"]
    result = CliRunner().invoke(download, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert {
        file.relative_to(zarr_path).as_posix(): file.read_bytes()
        for file in zarr_path.rglob("*")
        if file.is_file()
    } == expected_files
    assert first_page.call_count == second_page.call_count == 1
    for key in chunk_files:
        requested = key in expected_files
        assert archive_requests[key].call_count == int(
            requested and storage_status not in (200, 206, 500)
        )
        if key in retry_requests:
            assert retry_requests[key].call_count == int(requested)
        if key in direct_requests:
            direct = direct_requests[key]
            assert direct.call_count == int(requested)
            assert all(
                "Authorization" not in call.request.headers for call in direct.calls
            )
