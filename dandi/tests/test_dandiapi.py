from __future__ import annotations

import builtins
from collections.abc import Sequence
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import random
import re
from shutil import rmtree
from typing import Any
from uuid import uuid4

import anys
import click
import dandischema
from dandischema.consts import ALLOWED_INPUT_SCHEMAS
from dandischema.models import (
    UUID_PATTERN,
    DigestType,
    get_schema_version,
    nwb_standard,
)
from packaging.version import Version as _PackagingVersion
import pytest
from pytest_mock import MockerFixture
import requests
import responses

from .fixtures import DandiAPI, SampleDandiset, SampleDandisetFactory
from .skip import mark
from .. import dandiapi
from ..consts import (
    DRAFT,
    VERSION_REGEX,
    DandiInstance,
    dandiset_identifier_regex,
    dandiset_metadata_file,
)
from ..dandiapi import (
    BaseRemoteZarrAsset,
    BulkDeleteResult,
    DandiAPIClient,
    RemoteAsset,
    RemoteBlobAsset,
    RemoteDandiset,
    RemoteZarrAsset,
    RemoteZarrEntry,
    Version,
    VersionStatus,
)
from ..download import download
from ..exceptions import (
    AssetsNotFoundError,
    BulkDeleteUnsupportedError,
    HTTP404Error,
    NotFoundError,
    SchemaVersionError,
    ZarrIngestionError,
)
from ..files import GenericAsset, dandi_file
from ..files.bases import _SCHEMA_BAREASSET_HAS_DATASTANDARD
from ..misctypes import Digest
from ..utils import list_paths

# These tests exercise the 0.8.0 -> 0.7.0 downgrade wiring, which requires
# both the 0.8.0-era metadata schema and the migration paths for `sameAs` /
# `releaseNotes` -- all of which landed together in dandischema 0.14.0.
# `py3-lowest` resolves to `dandischema==0.12.0` and simply skips them.
_needs_downgrade = pytest.mark.skipif(
    _PackagingVersion(dandischema.__version__) < _PackagingVersion("0.14.0"),
    reason="Downgrade tests require dandischema >= 0.14.0",
)


def test_upload(
    new_dandiset: SampleDandiset, simple1_nwb: Path, tmp_path: Path
) -> None:
    d = new_dandiset.dandiset
    assert d.version_id == DRAFT
    d.upload_raw_asset(simple1_nwb, {"path": "testing/simple1.nwb"})
    (asset,) = d.get_assets()
    assert asset.path == "testing/simple1.nwb"
    d.download_directory("./", tmp_path)
    paths = list_paths(tmp_path)
    assert paths == [tmp_path / "testing" / "simple1.nwb"]
    assert paths[0].stat().st_size == simple1_nwb.stat().st_size


@pytest.mark.ai_generated
@pytest.mark.parametrize("bad_path", ["dir/../../evil.txt", "dir/\\evil.txt"])
def test_download_directory_path_leaving_dirpath(
    mocker: MockerFixture, tmp_path: Path, bad_path: str
) -> None:
    """An asset path sent by the server cannot make `download_directory()`
    write outside of ``dirpath``: nothing is downloaded then"""
    good = mocker.Mock(path="dir/file.txt")
    bad = mocker.Mock(path=bad_path)
    d = mocker.Mock(_normalize_path=RemoteDandiset._normalize_path)
    d.get_assets_with_path_prefix.return_value = iter([good, bad])
    with pytest.raises(ValueError, match="Refusing to download assets"):
        RemoteDandiset.download_directory(d, "dir", tmp_path)
    good.download.assert_not_called()
    bad.download.assert_not_called()


def test_publish_and_manipulate(new_dandiset: SampleDandiset, tmp_path: Path) -> None:
    d = new_dandiset.dandiset
    dandiset_id = d.identifier
    dspath = new_dandiset.dspath
    assert str(d) == f"DANDI-API-LOCAL-DOCKER-TESTS:{dandiset_id}/draft"
    (dspath / "subdir").mkdir()
    (dspath / "subdir" / "file.txt").write_text("This is test text.\n")
    (dspath / "subdir" / "doomed.txt").write_text("This will be deleted.\n")
    new_dandiset.upload(allow_any_path=True)

    d.wait_until_valid()
    v = d.publish().version
    version_id = v.identifier
    assert version_id != "draft"
    assert str(v) == version_id
    dv = d.for_version(v)
    assert str(dv) == f"DANDI-API-LOCAL-DOCKER-TESTS:{dandiset_id}/{version_id}"

    dandiset_yaml = tmp_path / dandiset_id / dandiset_metadata_file
    file_in_version = tmp_path / dandiset_id / "subdir" / "file.txt"

    (dspath / "subdir" / "file.txt").write_text("This is different text.\n")
    (dspath / "subdir" / "file2.txt").write_text("This is more text.\n")
    new_dandiset.upload(allow_any_path=True)
    d.get_asset_by_path("subdir/doomed.txt").delete()

    download(d.version_api_url, tmp_path)
    assert list_paths(tmp_path) == [
        dandiset_yaml,
        file_in_version,
        file_in_version.with_name("file2.txt"),
    ]
    assert file_in_version.read_text() == "This is different text.\n"
    assert file_in_version.with_name("file2.txt").read_text() == "This is more text.\n"

    rmtree(tmp_path / dandiset_id)
    download(dv.version_api_url, tmp_path)
    assert list_paths(tmp_path) == [
        dandiset_yaml,
        file_in_version.with_name("doomed.txt"),
        file_in_version,
    ]
    assert file_in_version.read_text() == "This is test text.\n"
    assert (
        file_in_version.with_name("doomed.txt").read_text() == "This will be deleted.\n"
    )


def test_get_asset_metadata(new_dandiset: SampleDandiset, simple1_nwb: Path) -> None:
    d = new_dandiset.dandiset
    d.upload_raw_asset(simple1_nwb, {"path": "testing/simple1.nwb", "foo": "bar"})
    (asset,) = d.get_assets()
    assert str(asset) == f"DANDI-API-LOCAL-DOCKER-TESTS:assets/{asset.identifier}"
    metadata = asset.get_raw_metadata()
    assert metadata["path"] == "testing/simple1.nwb"
    assert metadata["foo"] == "bar"


def test_large_upload(new_dandiset: SampleDandiset, tmp_path: Path) -> None:
    asset_file = tmp_path / "asset.dat"
    meg = bytes(random.choices(range(256), k=1 << 20))
    with asset_file.open("wb") as fp:
        for _ in range(100):
            fp.write(meg)
    new_dandiset.dandiset.upload_raw_asset(asset_file, {"path": "testing/asset.dat"})


def test_authenticate_bad_key_good_key_input(
    local_dandi_api: DandiAPI, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    good_key = local_dandi_api.api_key
    bad_key = "1234567890"
    client_name = local_dandi_api.instance_id
    app_id = f"dandi-api-{client_name}"

    backend_mock = mocker.Mock(spec=["set_password"])
    keyring_lookup_mock = mocker.patch(
        "dandi.dandiapi.keyring_lookup", return_value=(backend_mock, None)
    )
    input_mock = mocker.patch("dandi.dandiapi.input", side_effect=[bad_key, good_key])
    is_interactive_mock = mocker.patch(
        "dandi.dandiapi.is_interactive", return_value=True
    )
    confirm_mock = mocker.patch("click.confirm", return_value=True)

    local_dandi_api.monkeypatch_del_api_key_env(monkeypatch)

    client = DandiAPIClient(local_dandi_api.api_url)
    assert "Authorization" not in client.session.headers
    client.dandi_authenticate()
    assert client.session.headers["Authorization"] == f"token {good_key}"

    backend_mock.set_password.assert_called_once_with(app_id, "key", good_key)
    keyring_lookup_mock.assert_called_once_with(app_id, "key")
    assert input_mock.call_args_list == (
        [mocker.call(f"Please provide API Key for {client_name}: ")] * 2
    )
    is_interactive_mock.assert_called_once()
    confirm_mock.assert_called_once_with("API key is invalid; enter another?")


def test_authenticate_good_key_keyring(
    local_dandi_api: DandiAPI, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    good_key = local_dandi_api.api_key
    client_name = local_dandi_api.instance_id
    app_id = f"dandi-api-{client_name}"

    backend_mock = mocker.Mock(spec=["set_password"])
    keyring_lookup_mock = mocker.patch(
        "dandi.dandiapi.keyring_lookup", return_value=(backend_mock, good_key)
    )
    input_spy = mocker.spy(builtins, "input")
    is_interactive_spy = mocker.spy(dandiapi, "is_interactive")
    confirm_spy = mocker.spy(click, "confirm")

    local_dandi_api.monkeypatch_del_api_key_env(monkeypatch)

    client = DandiAPIClient(local_dandi_api.api_url)
    assert "Authorization" not in client.session.headers
    client.dandi_authenticate()
    assert client.session.headers["Authorization"] == f"token {good_key}"

    backend_mock.set_password.assert_not_called()
    keyring_lookup_mock.assert_called_once_with(app_id, "key")
    input_spy.assert_not_called()
    is_interactive_spy.assert_not_called()
    confirm_spy.assert_not_called()


def test_authenticate_bad_key_keyring_good_key_input(
    local_dandi_api: DandiAPI, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    good_key = local_dandi_api.api_key
    bad_key = "1234567890"
    client_name = local_dandi_api.instance_id
    app_id = f"dandi-api-{client_name}"

    backend_mock = mocker.Mock(spec=["set_password"])
    keyring_lookup_mock = mocker.patch(
        "dandi.dandiapi.keyring_lookup", return_value=(backend_mock, bad_key)
    )
    input_mock = mocker.patch("dandi.dandiapi.input", return_value=good_key)
    is_interactive_mock = mocker.patch(
        "dandi.dandiapi.is_interactive", return_value=True
    )
    confirm_mock = mocker.patch("click.confirm", return_value=True)

    local_dandi_api.monkeypatch_del_api_key_env(monkeypatch)

    client = DandiAPIClient(local_dandi_api.api_url)
    assert "Authorization" not in client.session.headers
    client.dandi_authenticate()
    assert client.session.headers["Authorization"] == f"token {good_key}"

    backend_mock.set_password.assert_called_once_with(app_id, "key", good_key)
    keyring_lookup_mock.assert_called_once_with(app_id, "key")
    input_mock.assert_called_once_with(f"Please provide API Key for {client_name}: ")
    is_interactive_mock.assert_called_once()
    confirm_mock.assert_called_once_with("API key is invalid; enter another?")


def _fetch_content(client: DandiAPIClient, url: str, tmp_path: Path) -> None:
    r = client.get(url, stream=True, json_resp=False)
    with open(tmp_path / "asset.nwb", "wb") as fp:
        for chunk in r.iter_content(chunk_size=8192):
            fp.write(chunk)


@mark.skipif_no_network
def test_get_content_url(tmp_path: Path) -> None:
    with DandiAPIClient.for_dandi_instance("dandi") as client:
        asset = client.get_dandiset("000027", "draft").get_asset_by_path(
            "sub-RAT123/sub-RAT123.nwb"
        )
        url = asset.get_content_url()
        assert re.match(
            "https://api.dandiarchive.org/api/assets/"
            # note: Yarik doesn't care if there is a trailing /
            + UUID_PATTERN.rstrip("$") + "/download/?$",
            url,
        )
        _fetch_content(client, url, tmp_path)


@mark.skipif_no_network
def test_get_content_url_regex(tmp_path: Path) -> None:
    with DandiAPIClient.for_dandi_instance("dandi") as client:
        asset = client.get_dandiset("000027", "draft").get_asset_by_path(
            "sub-RAT123/sub-RAT123.nwb"
        )
        url = asset.get_content_url(r"amazonaws.com/.*blobs/")
        _fetch_content(client, url, tmp_path)


@mark.skipif_no_network
def test_get_content_url_follow_one_redirects_strip_query() -> None:
    with DandiAPIClient.for_dandi_instance("dandi") as client:
        asset = client.get_dandiset("000027", "draft").get_asset_by_path(
            "sub-RAT123/sub-RAT123.nwb"
        )
        url = asset.get_content_url(follow_redirects=1, strip_query=True)
        assert url == (
            "https://dandiarchive.s3.amazonaws.com/blobs/2db/af0/2dbaf0fd-5003"
            "-4a0a-b4c0-bc8cdbdb3826"
        )


def test_remote_asset_json_dict(text_dandiset: SampleDandiset) -> None:
    asset = text_dandiset.dandiset.get_asset_by_path("file.txt")
    assert asset.json_dict() == {
        "asset_id": anys.ANY_STR,
        "modified": anys.ANY_AWARE_DATETIME_STR,
        "created": anys.ANY_AWARE_DATETIME_STR,
        "path": anys.ANY_STR,
        "size": anys.ANY_INT,
        "blob": anys.ANY_STR,
    }


@pytest.mark.parametrize(
    "server_schema_version,local_schema_version,should_raise,expected_message_start",
    [
        # Current/identity matching -- always ok
        (get_schema_version(), None, False, None),
        (get_schema_version(), get_schema_version(), False, None),
        ("0.6.7", "0.6.7", False, None),
        # Less - is not good since we  might be missing fields and it is easy
        # for client to upgrade.
        (
            "4.5.6",
            "4.5.5",
            True,
            "Server uses schema version 4.5.6; client only supports prior 4.5.5 "
            "and it is not among any of the allowed upgradable schema versions",
        ),
        (
            "0.6.7",
            "0.3.0",
            True,
            "Server uses schema version 0.6.7; client only supports prior 0.3.0",
        ),
        (
            "0.6.7",
            "0.6.6",  # can be upgraded and thus uploaded!
            False,
            None,
        ),
        # Now - incompatible, for 0.x -- rely on MAJOR.MINOR
        (
            "0.6.7",
            "0.7.0",
            True,
            "Server uses older incompatible schema version 0.6.7; client supports 0.7.0",
        ),
        # ...unless the older server version is in
        # `ALLOWED_TARGET_SCHEMAS` (i.e. `_maybe_downgrade_metadata` can
        # downgrade to it on upload) -- then a warning, not an error.
        pytest.param("0.7.0", "0.8.0", False, None, marks=_needs_downgrade),
        pytest.param("0.6.10", "0.8.0", False, None, marks=_needs_downgrade),
        # After 1.x -- rely on MAJOR.
        ("1.0.0", "1.2.3", False, None),
        ("1.6.7", "1.7.0", False, None),
        ("1.6.7", "1.8.3", False, None),
        (
            "1.6.7",
            "2.7.0",
            True,
            "Server uses older incompatible schema version 1.6.7; client supports 2.7.0",
        ),
    ],
)
@responses.activate
def test_check_schema_version(
    server_schema_version: str,
    local_schema_version: str | None,
    should_raise: bool,
    expected_message_start: str | None,
) -> None:
    server_info = {
        "schema_version": server_schema_version,
        # as dandi-archive reports it
        "allowed_schema_versions": ALLOWED_INPUT_SCHEMAS,
        "version": "0.0.0",
        "services": {
            "api": {"url": "https://test.nil/api"},
        },
        "cli-minimal-version": "0.0.0",
        "cli-bad-versions": [],
    }
    responses.add(
        responses.GET,
        "https://test.nil/server-info",
        json=server_info,
    )
    responses.add(
        responses.GET,
        "https://test.nil/api/info/",
        json=server_info,
    )
    client = DandiAPIClient("https://test.nil/api")
    if should_raise:
        with pytest.raises(SchemaVersionError) as excinfo:
            client.check_schema_version(local_schema_version)
        if expected_message_start:
            assert str(excinfo.value).startswith(expected_message_start)
    else:
        client.check_schema_version(local_schema_version)


def _server_info(schema_version: str) -> dict:
    return {
        "schema_version": schema_version,
        "version": "0.0.0",
        "services": {"api": {"url": "https://test.nil/api"}},
        "cli-minimal-version": "0.0.0",
        "cli-bad-versions": [],
    }


def _mock_server_info(schema_version: str) -> None:
    info = _server_info(schema_version)
    responses.add(responses.GET, "https://test.nil/server-info", json=info)
    responses.add(responses.GET, "https://test.nil/api/info/", json=info)


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "allowed_schema_versions,local_schema_version,should_raise",
    [
        (["9.9.8", "9.9.9"], "9.9.8", False),
        # In the client's own ALLOWED_INPUT_SCHEMAS, but not allowed by the server
        (["9.9.8", "9.9.9"], "0.6.9", True),
        # A server not reporting the field (dandi-archive < 0.19.0) allows none
        (None, "9.9.8", True),
    ],
)
@responses.activate
def test_check_schema_version_allowed_by_server(
    allowed_schema_versions: list[str] | None,
    local_schema_version: str,
    should_raise: bool,
) -> None:
    info = _server_info("9.9.9")
    if allowed_schema_versions is not None:
        info["allowed_schema_versions"] = allowed_schema_versions
    responses.add(responses.GET, "https://test.nil/server-info", json=info)
    responses.add(responses.GET, "https://test.nil/api/info/", json=info)
    client = DandiAPIClient("https://test.nil/api")
    if should_raise:
        with pytest.raises(
            SchemaVersionError, match="not among any of the allowed upgradable"
        ):
            client.check_schema_version(local_schema_version)
    else:
        client.check_schema_version(local_schema_version)


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "server_schema,obj_schema,expected_schema,dropped,kept",
    [
        # server on same version -- no touch, sameAs preserved
        ("0.8.0", "0.8.0", "0.8.0", [], ["sameAs", "releaseNotes"]),
        # server one minor behind -- downgrade to 0.7.0, drop sameAs (added 0.7.1),
        # keep releaseNotes (added 0.7.0)
        pytest.param(
            "0.7.0",
            "0.8.0",
            "0.7.0",
            ["sameAs"],
            ["releaseNotes"],
            marks=_needs_downgrade,
        ),
        # server on 0.6.10 -- both sameAs and releaseNotes go
        pytest.param(
            "0.6.10",
            "0.8.0",
            "0.6.10",
            ["sameAs", "releaseNotes"],
            [],
            marks=_needs_downgrade,
        ),
        # server on an unsupported (too-old) target -- leave metadata alone
        ("0.6.5", "0.8.0", "0.8.0", [], ["sameAs", "releaseNotes"]),
    ],
)
@responses.activate
def test__maybe_downgrade_metadata(
    server_schema: str,
    obj_schema: str,
    expected_schema: str,
    dropped: list[str],
    kept: list[str],
) -> None:
    _mock_server_info(server_schema)
    client = DandiAPIClient("https://test.nil/api")
    metadata = {
        "schemaKey": "Dandiset",
        "schemaVersion": obj_schema,
        "name": "n",
        "description": "d",
        "identifier": "DANDI:000001",
        "sameAs": [],
        "releaseNotes": "",
    }
    out = client._maybe_downgrade_metadata(metadata)
    assert out["schemaVersion"] == expected_schema
    for f in dropped:
        assert f not in out, f"expected {f!r} to be stripped"
    for f in kept:
        assert f in out, f"expected {f!r} to be kept"


@pytest.mark.ai_generated
@_needs_downgrade
@pytest.mark.parametrize(
    "server_schema,obj_schema,populated_field,populated_value",
    [
        # sameAs was added in 0.8.0 -- server on 0.7.0 cannot accept it,
        # and a non-empty value cannot be simply stripped.
        ("0.7.0", "0.8.0", "sameAs", ["DANDI:000002"]),
        # releaseNotes was added in 0.7.0 -- server on 0.6.10 cannot accept
        # it, and a non-empty value cannot be simply stripped.
        ("0.6.10", "0.7.0", "releaseNotes", "Some release notes."),
    ],
)
@responses.activate
def test__maybe_downgrade_metadata_falls_through_on_populated_field(
    server_schema: str,
    obj_schema: str,
    populated_field: str,
    populated_value: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    When ``dandischema.metadata.migrate`` refuses because a post-server-version
    field carries a non-empty value that cannot be simply stripped, the client
    must log a warning and return the original metadata unchanged so the
    server can decide.
    """
    _mock_server_info(server_schema)
    client = DandiAPIClient("https://test.nil/api")
    metadata = {
        "schemaKey": "Dandiset",
        "schemaVersion": obj_schema,
        "name": "n",
        "description": "d",
        "identifier": "DANDI:000001",
        populated_field: populated_value,
    }
    with caplog.at_level(logging.WARNING, logger="dandi"):
        out = client._maybe_downgrade_metadata(metadata)
    assert out is metadata
    assert out["schemaVersion"] == obj_schema
    assert out[populated_field] == populated_value
    assert any(
        "Could not downgrade metadata" in rec.message and populated_field in rec.message
        for rec in caplog.records
    )


@pytest.mark.ai_generated
@pytest.mark.skipif(
    not _SCHEMA_BAREASSET_HAS_DATASTANDARD,
    reason="dandischema too old, no dataStandard on BareAsset",
)
@pytest.mark.parametrize("server_schema", ["0.7.0", "0.8.0"])
@responses.activate
def test__maybe_downgrade_metadata_drops_asset_datastandard(server_schema: str) -> None:
    """
    Per-asset ``dataStandard`` (added in schema 0.8.1) is dropped, even if
    populated, when uploading to an older server, which would otherwise be
    sent metadata of a schema version it cannot validate.
    """
    _mock_server_info(server_schema)
    client = DandiAPIClient("https://test.nil/api")
    metadata = {
        "schemaKey": "BareAsset",
        "schemaVersion": get_schema_version(),
        "path": "sub-1/sub-1.nwb",
        "encodingFormat": "application/x-nwb",
        "dataStandard": [{**nwb_standard, "version": "2.7.0"}],
    }
    out = client._maybe_downgrade_metadata(metadata)
    assert out["schemaVersion"] == server_schema
    assert "dataStandard" not in out
    assert {k: v for k, v in out.items() if k != "schemaVersion"} == {
        k: v for k, v in metadata.items() if k not in ("schemaVersion", "dataStandard")
    }
    # the original is left intact
    assert metadata["dataStandard"] == [{**nwb_standard, "version": "2.7.0"}]


@pytest.mark.ai_generated
@responses.activate
def test__maybe_downgrade_request_metadata_shape_check() -> None:
    """
    The request-body interceptor only touches bodies whose `metadata`
    sub-dict has *both* `schemaKey` and `schemaVersion` as strings.
    Anything else -- non-dict body, missing `metadata` key, `metadata`
    that isn't a dict, `metadata` missing either shape marker -- must
    pass through unchanged (identity).
    """
    _mock_server_info("0.7.0")
    client = DandiAPIClient("https://test.nil/api")
    non_matches = [
        None,
        "a string body",
        42,
        [{"metadata": {"schemaKey": "Dandiset", "schemaVersion": "0.8.0"}}],
        {},
        {"metadata": "not a dict"},
        {"metadata": {"schemaVersion": "0.8.0"}},  # missing schemaKey
        {"metadata": {"schemaKey": "Dandiset"}},  # missing schemaVersion
        {"metadata": {"schemaKey": "Dandiset", "schemaVersion": 800}},  # non-str
        {"other_key": {"schemaKey": "Dandiset", "schemaVersion": "0.8.0"}},
    ]
    for body in non_matches:
        assert client._maybe_downgrade_request_metadata(body) is body


@pytest.mark.ai_generated
@_needs_downgrade
@responses.activate
def test__maybe_downgrade_request_metadata_downgrades() -> None:
    """
    When the body shape matches, the interceptor swaps in a downgraded
    metadata dict, returning a *new* body (does not mutate input).
    """
    _mock_server_info("0.7.0")
    client = DandiAPIClient("https://test.nil/api")
    md = {
        "schemaKey": "Dandiset",
        "schemaVersion": "0.8.0",
        "name": "n",
        "sameAs": [],
    }
    body = {"metadata": md, "name": "n"}
    out = client._maybe_downgrade_request_metadata(body)
    assert out is not body  # new body
    assert out["metadata"]["schemaVersion"] == "0.7.0"
    assert "sameAs" not in out["metadata"]
    assert out["name"] == "n"
    # original body untouched
    assert body["metadata"] is md
    assert md["schemaVersion"] == "0.8.0"


@pytest.mark.ai_generated
@_needs_downgrade
@responses.activate
def test_set_raw_metadata_downgrades_on_older_server() -> None:
    """
    When the server reports an older schema version than the metadata carries,
    `RemoteVersion.set_raw_metadata` must downgrade the metadata before the
    outgoing PUT.  Reproduces the CI failure seen with dandi-schema #342.
    """
    _mock_server_info("0.7.0")

    captured: dict = {}

    def _put_callback(request: Any) -> tuple[int, dict, str]:
        captured["body"] = json.loads(request.body)
        return (200, {}, json.dumps({}))

    responses.add_callback(
        responses.PUT,
        re.compile(r"^https://test\.nil/api/dandisets/000001/versions/draft/$"),
        callback=_put_callback,
        content_type="application/json",
    )

    client = DandiAPIClient("https://test.nil/api")
    ver = Version(
        identifier="draft",
        name="draft",
        asset_count=0,
        size=0,
        created=datetime.now(timezone.utc),
        modified=datetime.now(timezone.utc),
        status=VersionStatus.PENDING,
    )
    d = RemoteDandiset(client=client, identifier="000001", version=ver)
    d.set_raw_metadata(
        {
            "schemaKey": "Dandiset",
            "schemaVersion": "0.8.0",
            "name": "n",
            "description": "d",
            "identifier": "DANDI:000001",
            "sameAs": [],
        }
    )
    sent = captured["body"]["metadata"]
    assert sent["schemaVersion"] == "0.7.0"
    assert "sameAs" not in sent


def test_get_dandisets(text_dandiset: SampleDandiset) -> None:
    dandisets = list(text_dandiset.client.get_dandisets())
    assert text_dandiset.dandiset_id in [d.identifier for d in dandisets]


def test_get_embargoed_dandisets(
    sample_dandiset_factory: SampleDandisetFactory,
) -> None:
    ds = sample_dandiset_factory.mkdandiset("Embargoed Dandiset", embargo=True)
    dandisets = list(ds.client.get_dandisets(embargoed=True))
    assert ds.dandiset_id in [d.identifier for d in dandisets]
    dandisets = list(ds.client.get_dandisets(embargoed=False))
    assert ds.dandiset_id not in [d.identifier for d in dandisets]
    dandisets = list(ds.client.get_dandisets(embargoed=None))
    assert ds.dandiset_id not in [d.identifier for d in dandisets]


def test_get_draft_dandisets(new_dandiset: SampleDandiset) -> None:
    dandisets = list(new_dandiset.client.get_dandisets(draft=True))
    assert new_dandiset.dandiset_id in [d.identifier for d in dandisets]
    dandisets = list(new_dandiset.client.get_dandisets(draft=False))
    assert new_dandiset.dandiset_id not in [d.identifier for d in dandisets]
    dandisets = list(new_dandiset.client.get_dandisets(draft=None))
    assert new_dandiset.dandiset_id in [d.identifier for d in dandisets]


def test_get_empty_dandisets(new_dandiset: SampleDandiset) -> None:
    dandisets = list(new_dandiset.client.get_dandisets(empty=True))
    assert new_dandiset.dandiset_id in [d.identifier for d in dandisets]
    dandisets = list(new_dandiset.client.get_dandisets(empty=False))
    assert new_dandiset.dandiset_id not in [d.identifier for d in dandisets]
    dandisets = list(new_dandiset.client.get_dandisets(empty=None))
    assert new_dandiset.dandiset_id in [d.identifier for d in dandisets]


def test_search_get_dandisets(
    sample_dandiset_factory: SampleDandisetFactory,
) -> None:
    ds = sample_dandiset_factory.mkdandiset("Unicorn Dandiset")
    dandisets = list(ds.client.get_dandisets(search="Unicorn"))
    assert ds.dandiset_id in [d.identifier for d in dandisets]
    dandisets = list(ds.client.get_dandisets(search="Dragon"))
    assert ds.dandiset_id not in [d.identifier for d in dandisets]


def _assert_dandiset_fields(
    dandiset: RemoteDandiset, version_id: str, most_recent_published: str | None
) -> None:
    assert dandiset.version_id == version_id
    assert isinstance(dandiset.created, datetime)
    assert isinstance(dandiset.modified, datetime)
    assert isinstance(dandiset.version, Version)
    assert dandiset.version.identifier == version_id
    if most_recent_published is None:
        assert dandiset.most_recent_published_version is None
    else:
        assert isinstance(dandiset.most_recent_published_version, Version)
        assert (
            dandiset.most_recent_published_version.identifier == most_recent_published
        )
    assert isinstance(dandiset.draft_version, Version)
    assert isinstance(dandiset.contact_person, str)


def test_get_dandiset_lazy(
    mocker: MockerFixture, text_dandiset: SampleDandiset
) -> None:
    client = text_dandiset.client
    get_spy = mocker.spy(client, "get")
    dandiset = client.get_dandiset(text_dandiset.dandiset_id, DRAFT, lazy=True)
    get_spy.assert_not_called()
    assert dandiset.version_id == DRAFT
    get_spy.assert_not_called()
    assert isinstance(dandiset.created, datetime)
    get_spy.assert_called_once()
    get_spy.reset_mock()
    _assert_dandiset_fields(dandiset, DRAFT, None)
    get_spy.assert_not_called()


def test_get_dandiset_non_lazy(
    mocker: MockerFixture, text_dandiset: SampleDandiset
) -> None:
    client = text_dandiset.client
    get_spy = mocker.spy(client, "get")
    dandiset = client.get_dandiset(text_dandiset.dandiset_id, DRAFT, lazy=False)
    get_spy.assert_called_once()
    get_spy.reset_mock()
    assert dandiset.version_id == DRAFT
    get_spy.assert_not_called()
    _assert_dandiset_fields(dandiset, DRAFT, None)
    get_spy.assert_not_called()


@pytest.mark.parametrize("lazy", [True, False])
def test_get_dandiset_no_version_id(lazy: bool, text_dandiset: SampleDandiset) -> None:
    dandiset = text_dandiset.client.get_dandiset(text_dandiset.dandiset_id, lazy=lazy)
    _assert_dandiset_fields(dandiset, DRAFT, None)
    versions = list(dandiset.get_versions())
    assert len(versions) == 1
    assert versions[0].identifier == DRAFT


@pytest.mark.parametrize("lazy", [True, False])
def test_get_dandiset_published(lazy: bool, text_dandiset: SampleDandiset) -> None:
    d = text_dandiset.dandiset
    d.wait_until_valid()
    v = d.publish().version.identifier
    dandiset = text_dandiset.client.get_dandiset(d.identifier, v, lazy=lazy)
    _assert_dandiset_fields(dandiset, v, v)
    versions = list(dandiset.get_versions())
    assert len(versions) == 2
    assert sorted(vobj.identifier for vobj in versions) == [v, DRAFT]


@pytest.mark.parametrize("lazy", [True, False])
def test_get_dandiset_published_no_version_id(
    lazy: bool, text_dandiset: SampleDandiset
) -> None:
    d = text_dandiset.dandiset
    d.wait_until_valid()
    v = d.publish().version.identifier
    dandiset = text_dandiset.client.get_dandiset(d.identifier, lazy=lazy)
    _assert_dandiset_fields(dandiset, v, v)
    versions = list(dandiset.get_versions())
    assert len(versions) == 2
    assert sorted(vobj.identifier for vobj in versions) == [v, DRAFT]


@pytest.mark.parametrize("lazy", [True, False])
def test_get_dandiset_published_draft(
    lazy: bool, text_dandiset: SampleDandiset
) -> None:
    d = text_dandiset.dandiset
    d.wait_until_valid()
    v = d.publish().version.identifier
    dandiset = text_dandiset.client.get_dandiset(d.identifier, DRAFT, lazy=lazy)
    _assert_dandiset_fields(dandiset, DRAFT, v)
    versions = list(dandiset.get_versions())
    assert len(versions) == 2
    assert sorted(vobj.identifier for vobj in versions) == [v, DRAFT]


@pytest.mark.parametrize("lazy", [True, False])
def test_get_dandiset_published_other_version(
    lazy: bool, text_dandiset: SampleDandiset
) -> None:
    d = text_dandiset.dandiset
    d.wait_until_valid()
    v1 = d.publish().version.identifier

    (text_dandiset.dspath / "file2.txt").write_text("This is more text.\n")
    text_dandiset.upload()
    d.wait_until_valid()
    v2 = d.publish().version.identifier
    assert v1 != v2

    dandiset = text_dandiset.client.get_dandiset(d.identifier, v1, lazy=lazy)
    _assert_dandiset_fields(dandiset, v1, v2)

    versions = list(dandiset.get_versions())
    assert len(versions) == 3
    assert sorted(vobj.identifier for vobj in versions) == [v1, v2, DRAFT]


def test_set_asset_metadata(text_dandiset: SampleDandiset) -> None:
    asset = text_dandiset.dandiset.get_asset_by_path("file.txt")
    md = asset.get_metadata()
    md.blobDateModified = datetime(2038, 1, 19, 3, 14, 7, tzinfo=timezone.utc)
    asset.set_metadata(md)
    assert asset.get_raw_metadata()["blobDateModified"] == "2038-01-19T03:14:07Z"


def test_remote_dandiset_json_dict(text_dandiset: SampleDandiset) -> None:
    data = text_dandiset.dandiset.json_dict()
    assert data == {
        "identifier": anys.AnyFullmatch(dandiset_identifier_regex),
        "created": anys.ANY_AWARE_DATETIME_STR,
        "modified": anys.ANY_AWARE_DATETIME_STR,
        "contact_person": anys.ANY_STR,
        "embargo_status": anys.ANY_STR,
        "most_recent_published_version": None,
        "draft_version": {
            "version": anys.AnyFullmatch(VERSION_REGEX),
            "name": anys.ANY_STR,
            "asset_count": anys.ANY_INT,
            "size": anys.ANY_INT,
            "created": anys.ANY_AWARE_DATETIME_STR,
            "modified": anys.ANY_AWARE_DATETIME_STR,
            "status": anys.ANY_STR,
        },
        "version": anys.ANY_DICT,
    }
    assert data["draft_version"] == data["version"]


def test_set_dandiset_metadata(text_dandiset: SampleDandiset) -> None:
    dandiset = text_dandiset.dandiset
    md = dandiset.get_metadata()
    md.description = "A test Dandiset with altered metadata"
    dandiset.set_metadata(md)
    assert (
        dandiset.get_raw_metadata()["description"]
        == "A test Dandiset with altered metadata"
    )


@pytest.mark.parametrize(
    "digest_type,digest_regex",
    [
        (DigestType.dandi_etag, r"[0-9a-f]{32}-\d{1,5}"),
        ("dandi:dandi-etag", r"[0-9a-f]{32}-\d{1,5}"),
        (None, r"[0-9a-f]{32}-\d{1,5}"),
    ],
)
def test_get_raw_digest(
    digest_type: str | DigestType | None,
    digest_regex: str,
    text_dandiset: SampleDandiset,
) -> None:
    asset = text_dandiset.dandiset.get_asset_by_path("file.txt")
    d = asset.get_raw_digest(digest_type)
    assert re.fullmatch(digest_regex, d)


def test_get_raw_digest_nonexistent(text_dandiset: SampleDandiset) -> None:
    asset = text_dandiset.dandiset.get_asset_by_path("file.txt")
    with pytest.raises(NotFoundError):
        asset.get_raw_digest("md5")


def test_refresh(text_dandiset: SampleDandiset) -> None:
    dandiset = text_dandiset.dandiset
    mtime = dandiset.version.modified
    md = dandiset.get_metadata()
    md.description = "A test Dandiset with altered metadata"
    dandiset.set_metadata(md)
    dandiset.wait_until_valid()
    dandiset.publish()
    assert dandiset.version.modified == mtime
    assert dandiset.most_recent_published_version is None
    dandiset.refresh()
    assert dandiset.version_id == DRAFT
    assert dandiset.version.modified > mtime
    assert dandiset.most_recent_published_version is not None


def test_get_asset_with_and_without_metadata(
    mocker: MockerFixture, text_dandiset: SampleDandiset
) -> None:
    path_asset = text_dandiset.dandiset.get_asset_by_path("file.txt")
    id_asset = text_dandiset.dandiset.get_asset(path_asset.identifier)
    assert path_asset == id_asset
    assert path_asset._metadata is None
    assert id_asset._metadata is not None
    get_spy = mocker.spy(text_dandiset.client, "get")
    id_metadata = id_asset.get_raw_metadata()
    get_spy.assert_not_called()
    path_metadata = path_asset.get_raw_metadata()
    get_spy.assert_called_once()
    assert path_metadata == id_metadata


@responses.activate
def test_retry_logging(caplog: pytest.LogCaptureFixture) -> None:
    responses.add(
        responses.GET,
        "https://test.nil/server-info",
        json={
            "schema_version": get_schema_version(),
            "version": "0.0.0",
            "services": {
                "api": {"url": "https://test.nil/api"},
            },
            "cli-minimal-version": "0.0.0",
            "cli-bad-versions": [],
        },
    )
    responses.add(responses.GET, "https://test.nil/api/info/", status=503)
    responses.add(responses.GET, "https://test.nil/api/info/", status=503)
    responses.add(responses.GET, "https://test.nil/api/info/", json={"foo": "bar"})
    client = DandiAPIClient("https://test.nil/api")
    assert client.get("/info/") == {"foo": "bar"}
    responses.assert_call_count("https://test.nil/api/info/", 3)
    assert (
        "dandi",
        logging.DEBUG,
        "GET https://test.nil/api/info/",
    ) in caplog.record_tuples
    assert (
        "dandi",
        logging.WARNING,
        "Will retry: Error 503 while sending GET request to https://test.nil/api/info/: ",
    ) in caplog.record_tuples
    assert (
        "dandi",
        logging.INFO,
        "GET https://test.nil/api/info/ succeeded after 2 retries",
    ) in caplog.record_tuples
    assert ("dandi", logging.DEBUG, "Response: 200") in caplog.record_tuples


def test_get_assets_order(text_dandiset: SampleDandiset) -> None:
    assert [
        asset.path for asset in text_dandiset.dandiset.get_assets(order="path")
    ] == ["file.txt", "subdir1/apple.txt", "subdir2/banana.txt", "subdir2/coconut.txt"]
    assert [
        asset.path for asset in text_dandiset.dandiset.get_assets(order="-path")
    ] == ["subdir2/coconut.txt", "subdir2/banana.txt", "subdir1/apple.txt", "file.txt"]


def test_get_assets_with_path_prefix(text_dandiset: SampleDandiset) -> None:
    def _get_assets_with_path_prefix(prefix: str, **kw: Any) -> list[str]:
        return [
            asset.path
            for asset in text_dandiset.dandiset.get_assets_with_path_prefix(
                prefix, **kw
            )
        ]

    assert (
        sorted(_get_assets_with_path_prefix("subdir"))
        == sorted(_get_assets_with_path_prefix("./subdir"))
        == sorted(_get_assets_with_path_prefix("./subdir2/../sub"))
        == [
            "subdir1/apple.txt",
            "subdir2/banana.txt",
            "subdir2/coconut.txt",
        ]
    )
    assert (
        _get_assets_with_path_prefix("subdir/")
        == _get_assets_with_path_prefix("./subdir/")
        == _get_assets_with_path_prefix("../subdir1/")
        == []
    )
    assert (
        sorted(_get_assets_with_path_prefix("subdir2"))
        == sorted(_get_assets_with_path_prefix("a/../subdir2"))
        == sorted(_get_assets_with_path_prefix("./subdir2"))
        == [
            "subdir2/banana.txt",
            "subdir2/coconut.txt",
        ]
    )
    assert _get_assets_with_path_prefix("subdir", order="path") == [
        "subdir1/apple.txt",
        "subdir2/banana.txt",
        "subdir2/coconut.txt",
    ]
    assert _get_assets_with_path_prefix("subdir", order="-path") == [
        "subdir2/coconut.txt",
        "subdir2/banana.txt",
        "subdir1/apple.txt",
    ]


def test_get_assets_by_glob(text_dandiset: SampleDandiset) -> None:
    assert sorted(
        asset.path for asset in text_dandiset.dandiset.get_assets_by_glob("*a*.txt")
    ) == ["subdir1/apple.txt", "subdir2/banana.txt"]
    assert [
        asset.path
        for asset in text_dandiset.dandiset.get_assets_by_glob("*a*.txt", order="path")
    ] == ["subdir1/apple.txt", "subdir2/banana.txt"]
    assert [
        asset.path
        for asset in text_dandiset.dandiset.get_assets_by_glob("*a*.txt", order="-path")
    ] == ["subdir2/banana.txt", "subdir1/apple.txt"]


def test_empty_zarr_iterfiles(new_dandiset: SampleDandiset) -> None:
    client = new_dandiset.client
    r = client.post(
        "/zarr/", json={"name": "empty.zarr", "dandiset": new_dandiset.dandiset_id}
    )
    zarr_id = r["zarr_id"]
    r = client.post(
        f"{new_dandiset.dandiset.version_api_path}assets/",
        json={"metadata": {"path": "empty.zarr"}, "zarr_id": zarr_id},
    )
    a = RemoteAsset.from_data(new_dandiset.dandiset, r)
    assert isinstance(a, RemoteZarrAsset)
    assert list(a.iterfiles()) == []


def test_get_many_pages_of_assets(
    mocker: MockerFixture, new_dandiset: SampleDandiset
) -> None:
    new_dandiset.client.page_size = 4
    get_spy = mocker.spy(new_dandiset.client, "get")
    paths: list[str] = []
    for i in range(26):
        p = new_dandiset.dspath / f"{i:04}.txt"
        paths.append(p.name)
        p.write_text(f"File #{i}\n")
        df = dandi_file(p, new_dandiset.dspath)
        assert isinstance(df, GenericAsset)
        df.upload(new_dandiset.dandiset, {"description": f"File #{i}"})
    assert [
        asset.path for asset in new_dandiset.dandiset.get_assets(order="path")
    ] == paths
    assert get_spy.call_count == 7
    pth = f"{new_dandiset.dandiset.version_api_path}assets/"
    get_spy.assert_any_call(
        pth, params={"order": "path", "page_size": 4}, json_resp=False
    )
    for n in range(2, 8):
        get_spy.assert_any_call(
            pth, params={"order": "path", "page_size": 4, "page": n}
        )


def test_rename(text_dandiset: SampleDandiset) -> None:
    asset = text_dandiset.dandiset.get_asset_by_path("file.txt")
    asset.rename("foo/bar.txt")
    assert asset.path == "foo/bar.txt"
    assert asset.get_raw_metadata()["path"] == "foo/bar.txt"
    asset2 = text_dandiset.dandiset.get_asset_by_path("foo/bar.txt")
    assert asset.identifier == asset2.identifier


def test_rename_collision(text_dandiset: SampleDandiset) -> None:
    asset1 = text_dandiset.dandiset.get_asset_by_path("file.txt")
    asset2 = text_dandiset.dandiset.get_asset_by_path("subdir1/apple.txt")
    with pytest.raises(requests.HTTPError):
        asset1.rename("subdir1/apple.txt")
    assert asset1.path == "file.txt"
    assert asset1.get_raw_metadata()["path"] == "file.txt"
    asset1a = text_dandiset.dandiset.get_asset_by_path("file.txt")
    assert asset1a.path == "file.txt"
    assert asset1a.get_raw_metadata()["path"] == "file.txt"
    asset2a = text_dandiset.dandiset.get_asset_by_path("subdir1/apple.txt")
    assert asset2.identifier == asset2a.identifier


@pytest.mark.parametrize("dest", ["subdir1", "subdir1/apple.txt/core.dat"])
def test_rename_type_mismatch(text_dandiset: SampleDandiset, dest: str) -> None:
    asset1 = text_dandiset.dandiset.get_asset_by_path("file.txt")
    with pytest.raises(requests.HTTPError):
        asset1.rename(dest)
    assert asset1.path == "file.txt"
    assert asset1.get_raw_metadata()["path"] == "file.txt"
    asset1a = text_dandiset.dandiset.get_asset_by_path("file.txt")
    assert asset1a.path == "file.txt"
    assert asset1a.get_raw_metadata()["path"] == "file.txt"
    with pytest.raises(NotFoundError):
        text_dandiset.dandiset.get_asset_by_path(dest)


@pytest.mark.ai_generated
@pytest.mark.parametrize("name,module", [("foo.txt", "fsspec"), ("foo.h5", "remfile")])
def test_asset_as_readable_open(
    new_dandiset: SampleDandiset, tmp_path: Path, name: str, module: str
) -> None:
    pytest.importorskip(module)
    p = tmp_path / name
    # Write bytes so that the LF doesn't get converted on Windows:
    content = b"This is test text.\n"
    p.write_bytes(content)
    d = new_dandiset.dandiset
    d.upload_raw_asset(p, {"path": name})
    (asset,) = d.get_assets()
    assert isinstance(asset, RemoteBlobAsset)
    # The purpose of this test is to check that RemoteReadableAsset.open()
    # returns a filehandle that can immediately be used, so don't use a `with`
    # block here, as that opens fsspec file objects.
    fp = asset.as_readable().open()
    try:
        assert type(fp).__module__.split(".")[0] == module
        assert fp.read() == content
    finally:
        fp.close()


@pytest.mark.parametrize(
    ("instance_name", "expected_env_var_name"),
    [
        ("dandi", "DANDI_API_KEY"),
        ("dandi-api-local-docker-tests", "DANDI_API_LOCAL_DOCKER_TESTS_API_KEY"),
        ("dandi-sandbox", "DANDI_SANDBOX_API_KEY"),
        ("ember-dandi-sandbox", "EMBER_DANDI_SANDBOX_API_KEY"),
    ],
)
def test_get_api_key_env_var(instance_name: str, expected_env_var_name: str) -> None:
    dandi_api_client = DandiAPIClient(
        dandi_instance=DandiInstance(
            name=instance_name, gui="https://example.com", api="https://api.example.com"
        )
    )
    assert dandi_api_client.api_key_env_var == expected_env_var_name


BULK_DELETE_URL = (
    "https://test.nil/api/dandisets/000001/versions/draft/assets/bulk-delete/"
)

VERSION_URL = "https://test.nil/api/dandisets/000001/versions/draft/"


def _bulk_delete_dandiset(version: str = DRAFT) -> RemoteDandiset:
    _mock_server_info(get_schema_version())
    return RemoteDandiset(DandiAPIClient("https://test.nil/api"), "000001", version)


def _bulk_delete_calls() -> list[Any]:
    return [c for c in responses.calls if c.request.method == "POST"]


def _version_calls() -> list[Any]:
    return [
        c
        for c in responses.calls
        if c.request.method == "GET" and c.request.url == VERSION_URL
    ]


def _single_delete_url(asset_id: str) -> str:
    return f"https://test.nil/api/dandisets/000001/versions/draft/assets/{asset_id}/"


def _single_delete_urls() -> list[str]:
    return [str(c.request.url) for c in responses.calls if c.request.method == "DELETE"]


def _bulk_delete_request_ids() -> list[list[str]]:
    return [json.loads(c.request.body)["asset_ids"] for c in _bulk_delete_calls()]


def _add_bulk_delete_response(missing: Sequence[str] = ()) -> None:
    # Respond to bulk deletion requests as the archive does: with the IDs of
    # the requested assets that were deleted, leaving out those in `missing`
    # (i.e., those not belonging to the version)
    def callback(request: requests.PreparedRequest) -> tuple[int, dict, str]:
        assert request.body is not None
        ids = json.loads(request.body)["asset_ids"]
        return (200, {}, json.dumps([i for i in ids if i not in missing]))

    responses.add_callback(
        responses.POST,
        BULK_DELETE_URL,
        callback=callback,
        content_type="application/json",
    )


def _add_fallback_responses(
    ids: Sequence[str] = (), missing: Sequence[str] = (), **bulk_kwargs: Any
) -> None:
    # Respond as an archive without the bulk deletion endpoint does: with a
    # 404 to bulk deletion requests, with the draft version to requests for it,
    # and to single-asset deletion requests for `ids` with a 404 for those in
    # `missing` and a 204 otherwise
    if not bulk_kwargs:
        bulk_kwargs = {"json": {"detail": "x"}}
    responses.add(responses.POST, BULK_DELETE_URL, status=404, **bulk_kwargs)
    responses.add(responses.GET, VERSION_URL, json={})
    for aid in ids:
        if aid in missing:
            responses.add(
                responses.DELETE,
                _single_delete_url(aid),
                status=404,
                json={"detail": "Not found."},
            )
        else:
            responses.add(responses.DELETE, _single_delete_url(aid), status=204)


@pytest.mark.ai_generated
@responses.activate
def test_delete_assets_batches_and_deduplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dandiapi, "BULK_DELETE_BATCH_SIZE", 2)
    _add_bulk_delete_response()
    ids = [str(uuid4()) for _ in range(5)]
    result = _bulk_delete_dandiset().delete_assets([*ids, ids[1], ids[0]])
    assert _bulk_delete_request_ids() == [ids[0:2], ids[2:4], ids[4:5]]
    assert result == BulkDeleteResult(deleted=ids, absent=[])


@pytest.mark.ai_generated
@responses.activate
def test_iter_delete_assets_yields_per_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dandiapi, "BULK_DELETE_BATCH_SIZE", 2)
    _add_bulk_delete_response()
    ids = [str(uuid4()) for _ in range(3)]
    results = list(_bulk_delete_dandiset().iter_delete_assets(ids))
    assert results == [
        BulkDeleteResult(deleted=ids[0:2], absent=[]),
        BulkDeleteResult(deleted=ids[2:3], absent=[]),
    ]


@pytest.mark.ai_generated
@responses.activate
def test_delete_assets_empty() -> None:
    result = _bulk_delete_dandiset().delete_assets([])
    assert result == BulkDeleteResult()
    assert len(_bulk_delete_calls()) == 0


@pytest.mark.ai_generated
@pytest.mark.parametrize("bulk_supported", [True, False])
@responses.activate
def test_delete_assets_skips_missing(
    caplog: pytest.LogCaptureFixture, bulk_supported: bool
) -> None:
    ids = [str(uuid4()) for _ in range(3)]
    if bulk_supported:
        _add_bulk_delete_response(missing=[ids[1]])
    else:
        _add_fallback_responses(ids, missing=[ids[1]])
    with caplog.at_level(logging.DEBUG, logger="dandi"):
        result = _bulk_delete_dandiset().delete_assets(ids)
    assert _bulk_delete_request_ids() == [ids]
    if not bulk_supported:
        assert _single_delete_urls() == [_single_delete_url(aid) for aid in ids]
    assert result == BulkDeleteResult(deleted=[ids[0], ids[2]], absent=[ids[1]])
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.ai_generated
@responses.activate
def test_delete_assets_all_missing() -> None:
    ids = [str(uuid4()) for _ in range(2)]
    responses.add(responses.POST, BULK_DELETE_URL, json=[])
    result = _bulk_delete_dandiset().delete_assets(ids)
    assert len(_bulk_delete_calls()) == 1
    assert result == BulkDeleteResult(deleted=[], absent=ids)


@pytest.mark.ai_generated
@responses.activate
def test_delete_assets_matches_returned_ids() -> None:
    # Returned IDs are matched case-insensitively and reported as requested,
    # in the order of the request; IDs that were not requested are ignored
    ids = [str(uuid4()) for _ in range(3)]
    responses.add(
        responses.POST,
        BULK_DELETE_URL,
        json=[str(uuid4()), ids[2], ids[0].upper()],
    )
    result = _bulk_delete_dandiset().delete_assets(ids)
    assert result == BulkDeleteResult(deleted=[ids[0], ids[2]], absent=[ids[1]])


@pytest.mark.ai_generated
@pytest.mark.parametrize("nmissing", [1, 2])
@responses.activate
def test_delete_assets_no_skip_missing(nmissing: int) -> None:
    ids = [str(uuid4()) for _ in range(3)]
    missing = ids[1 : 1 + nmissing]
    _add_bulk_delete_response(missing=missing)
    ds = _bulk_delete_dandiset()
    with pytest.raises(AssetsNotFoundError) as excinfo:
        ds.delete_assets(ids, skip_missing=False)
    assert excinfo.value.missing_asset_ids == set(missing)
    # The server deletes the assets that do belong to the version regardless
    assert excinfo.value.deleted_asset_ids == [i for i in ids if i not in missing]
    assert len(_bulk_delete_calls()) == 1
    if nmissing == 1:
        assert str(excinfo.value) == (
            f"{ds}: asset {missing[0]} does not belong to the version and was"
            " not deleted"
        )
    else:
        assert str(excinfo.value) == (
            f"{ds}: assets not belonging to the version were not deleted:"
            f" {', '.join(missing)}"
        )


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "kwargs",
    [
        {"json": {"detail": "Not found."}},
        {"body": "<h1>Not Found</h1>", "content_type": "text/html"},
    ],
)
@responses.activate
def test_delete_assets_falls_back_on_404(
    kwargs: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dandiapi, "BULK_DELETE_BATCH_SIZE", 2)
    ids = [str(uuid4()) for _ in range(3)]
    _add_fallback_responses(ids, **kwargs)
    ds = _bulk_delete_dandiset()
    results = list(ds.iter_delete_assets(ids))
    assert results == [
        BulkDeleteResult(deleted=ids[0:2], absent=[]),
        BulkDeleteResult(deleted=ids[2:3], absent=[]),
    ]
    # The bulk endpoint is only tried once; later batches go straight to
    # single-asset deletion
    assert len(_bulk_delete_calls()) == 1
    assert _single_delete_urls() == [_single_delete_url(aid) for aid in ids]


@pytest.mark.ai_generated
@responses.activate
def test_delete_assets_fallback_logged_once(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Use of the fallback is logged at INFO level (see "Compatibility with
    # dandi-archive instances" in DEVELOPMENT.md), and only once per client
    monkeypatch.setattr(dandiapi, "BULK_DELETE_BATCH_SIZE", 2)
    ids = [str(uuid4()) for _ in range(3)]
    _add_fallback_responses(ids)
    ds = _bulk_delete_dandiset()
    with caplog.at_level(logging.DEBUG, logger="dandi"):
        ds.delete_assets(ids)
    msg = (
        f"{ds}: server does not support bulk asset deletion; deleting assets one"
        " at a time"
    )
    assert [t for t in caplog.record_tuples if "bulk asset deletion" in t[2]] == [
        ("dandi", logging.INFO, msg)
    ]


@pytest.mark.ai_generated
@responses.activate
def test_delete_assets_404_for_missing_version(
    caplog: pytest.LogCaptureFixture,
) -> None:
    responses.add(responses.POST, BULK_DELETE_URL, status=404, json={"detail": "x"})
    responses.add(responses.GET, VERSION_URL, status=404, json={"detail": "Not found."})
    ds = _bulk_delete_dandiset()
    with caplog.at_level(logging.DEBUG, logger="dandi"):
        with pytest.raises(NotFoundError, match="version not found"):
            ds.delete_assets([str(uuid4())])
    # The expected 404s are not logged as errors; the exception reports them
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(_bulk_delete_calls()) == 1
    assert _single_delete_urls() == []
    # A missing version says nothing about the endpoint, so the fallback is
    # not remembered
    assert not ds.client._bulk_delete_unsupported


@pytest.mark.ai_generated
@responses.activate
def test_delete_assets_fallback_remembered_by_client() -> None:
    ids = [str(uuid4()) for _ in range(2)]
    _add_fallback_responses(ids)
    ds = _bulk_delete_dandiset()
    ds.delete_assets([ids[0]])
    RemoteDandiset(ds.client, "000001", DRAFT).delete_assets([ids[1]])
    assert len(_bulk_delete_calls()) == 1
    assert len(_version_calls()) == 1
    assert _single_delete_urls() == [_single_delete_url(aid) for aid in ids]


@pytest.mark.ai_generated
@responses.activate
def test_delete_asset_batch_raise_if_unsupported() -> None:
    # With `raise_if_unsupported`, nothing is deleted on a server without bulk
    # deletion, whether that is found out by this call or already known
    _add_fallback_responses()
    ds = _bulk_delete_dandiset()
    for _ in range(2):
        with pytest.raises(BulkDeleteUnsupportedError):
            ds._delete_asset_batch(
                [str(uuid4())], skip_missing=True, raise_if_unsupported=True
            )
        assert ds.client._bulk_delete_unsupported
    assert len(_bulk_delete_calls()) == 1
    assert _single_delete_urls() == []


@pytest.mark.ai_generated
@responses.activate
def test_delete_assets_fallback_no_skip_missing() -> None:
    # As with bulk deletion, the whole batch is processed before the error is
    # raised
    ids = [str(uuid4()) for _ in range(4)]
    _add_fallback_responses(ids, missing=ids[1:3])
    with pytest.raises(AssetsNotFoundError) as excinfo:
        _bulk_delete_dandiset().delete_assets(ids, skip_missing=False)
    assert excinfo.value.missing_asset_ids == set(ids[1:3])
    assert excinfo.value.deleted_asset_ids == [ids[0], ids[3]]
    assert _single_delete_urls() == [_single_delete_url(aid) for aid in ids]
    # The version is checked once when bulk deletion fails, and once more for
    # the first missing asset
    assert len(_version_calls()) == 2


@pytest.mark.ai_generated
@responses.activate
def test_delete_assets_fallback_missing_version(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Once the client knows that the server lacks bulk deletion, a 404 from
    # the single-asset endpoint is checked against the version too
    responses.add(responses.GET, VERSION_URL, status=404, json={"detail": "Not found."})
    ids = [str(uuid4()) for _ in range(2)]
    for aid in ids:
        responses.add(
            responses.DELETE,
            _single_delete_url(aid),
            status=404,
            json={"detail": "Not found."},
        )
    ds = _bulk_delete_dandiset()
    ds.client._bulk_delete_unsupported = True
    with caplog.at_level(logging.DEBUG, logger="dandi"):
        with pytest.raises(NotFoundError, match="version not found"):
            ds.delete_assets(ids)
    # The expected 404s are not logged as errors; the exception reports them
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(_bulk_delete_calls()) == 0
    assert _single_delete_urls() == [_single_delete_url(ids[0])]
    assert len(_version_calls()) == 1


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "kwargs",
    [
        {"json": 2},
        {"json": {"deleted": []}},
        {"json": [1, 2]},
        {"status": 204},
    ],
)
@responses.activate
def test_delete_assets_unexpected_response(kwargs: dict[str, Any]) -> None:
    responses.add(responses.POST, BULK_DELETE_URL, **kwargs)
    with pytest.raises(RuntimeError, match="unexpected response"):
        _bulk_delete_dandiset().delete_assets([str(uuid4())])
    assert len(_bulk_delete_calls()) == 1


@pytest.mark.ai_generated
@pytest.mark.parametrize("status", [400, 403, 405])
@responses.activate
def test_delete_assets_other_errors_not_handled(status: int) -> None:
    responses.add(
        responses.POST, BULK_DELETE_URL, status=status, json={"detail": "nope"}
    )
    ds = _bulk_delete_dandiset()
    with pytest.raises(requests.HTTPError) as excinfo:
        ds.delete_assets([str(uuid4())])
    assert not isinstance(excinfo.value, HTTP404Error)
    assert len(_bulk_delete_calls()) == 1
    assert _single_delete_urls() == []
    assert not ds.client._bulk_delete_unsupported


@pytest.mark.ai_generated
@responses.activate
def test_delete_assets_requires_draft() -> None:
    # Raised when `iter_delete_assets()` is called, before it is iterated over
    with pytest.raises(ValueError, match="only the draft version"):
        _bulk_delete_dandiset("0.210831.2033").iter_delete_assets([str(uuid4())])
    assert len(_bulk_delete_calls()) == 0


@pytest.mark.ai_generated
@responses.activate
def test_delete_assets_rejects_asset_from_other_dandiset() -> None:
    ds = _bulk_delete_dandiset()
    other = RemoteDandiset(ds.client, "000002", DRAFT)
    asset = RemoteAsset.from_data(
        other,
        {
            "asset_id": str(uuid4()),
            "path": "foo.txt",
            "size": 0,
            "created": "2020-01-01T00:00:00Z",
            "modified": "2020-01-01T00:00:00Z",
            "blob": str(uuid4()),
        },
    )
    # Raised when `iter_delete_assets()` is called, before it is iterated over,
    # even if valid assets precede the offending one
    with pytest.raises(ValueError, match="belongs to 000002/draft"):
        ds.iter_delete_assets([str(uuid4()), asset])
    assert len(_bulk_delete_calls()) == 0


@pytest.mark.ai_generated
def test_delete_assets_integration(
    monkeypatch: pytest.MonkeyPatch, text_dandiset: SampleDandiset
) -> None:
    monkeypatch.setattr(dandiapi, "BULK_DELETE_BATCH_SIZE", 2)
    d = text_dandiset.dandiset
    doomed = [
        d.get_asset_by_path("file.txt"),
        d.get_asset_by_path("subdir1/apple.txt"),
        d.get_asset_by_path("subdir2/banana.txt"),
    ]
    result = d.delete_assets([doomed[0], doomed[1].identifier, doomed[2]])
    assert result == BulkDeleteResult(deleted=[a.identifier for a in doomed], absent=[])
    assert [a.path for a in d.get_assets()] == ["subdir2/coconut.txt"]


@pytest.mark.ai_generated
def test_delete_assets_already_deleted_integration(
    text_dandiset: SampleDandiset,
) -> None:
    # Exercises the handling of the response actually returned by the server
    # when a request names an asset that no longer belongs to the version
    d = text_dandiset.dandiset
    gone = d.get_asset_by_path("file.txt")
    banana = d.get_asset_by_path("subdir2/banana.txt")
    coconut = d.get_asset_by_path("subdir2/coconut.txt")
    d.delete_assets([gone])

    # The missing asset comes last so that the other one is deleted whether
    # or not the server supports bulk deletion: the single-asset fallback
    # stops at the first missing asset
    with pytest.raises(AssetsNotFoundError) as excinfo:
        d.delete_assets([banana, gone], skip_missing=False)
    assert excinfo.value.missing_asset_ids == {gone.identifier}
    # The asset that did belong to the version was deleted regardless
    assert excinfo.value.deleted_asset_ids == [banana.identifier]
    with pytest.raises(NotFoundError):
        d.get_asset_by_path("subdir2/banana.txt")

    result = d.delete_assets([gone, coconut])
    assert result == BulkDeleteResult(
        deleted=[coconut.identifier], absent=[gone.identifier]
    )
    assert [a.path for a in d.get_assets()] == ["subdir1/apple.txt"]


@pytest.mark.ai_generated
def test_remote_asset_delete(
    mocker: MockerFixture, text_dandiset: SampleDandiset
) -> None:
    d = text_dandiset.dandiset
    asset = d.get_asset_by_path("file.txt")
    # The client is shared between tests, so an earlier test may already have
    # found that the server does not support bulk deletion
    known_unsupported = d.client._bulk_delete_unsupported
    post_spy = mocker.spy(dandiapi.RESTFullAPIClient, "post")
    delete_spy = mocker.spy(dandiapi.RESTFullAPIClient, "delete")
    asset.delete()
    if known_unsupported:
        post_spy.assert_not_called()
    else:
        # Otherwise, the bulk deletion endpoint is tried first
        post_spy.assert_called_once_with(
            mocker.ANY,
            f"{d.version_api_path}assets/bulk-delete/",
            json={"asset_ids": [asset.identifier]},
            quiet_statuses=[404],
        )
    if d.client._bulk_delete_unsupported:
        # The server predates the bulk deletion endpoint, so the asset was
        # deleted with the single-asset deletion endpoint instead
        delete_spy.assert_called_once_with(
            mocker.ANY,
            f"{d.version_api_path}assets/{asset.identifier}/",
            quiet_statuses=[404],
        )
    else:
        delete_spy.assert_not_called()
    with pytest.raises(NotFoundError):
        d.get_asset_by_path("file.txt")
    # Deleting an asset that is already gone is still an error either way
    with pytest.raises(AssetsNotFoundError) as excinfo:
        asset.delete()
    assert excinfo.value.missing_asset_ids == {asset.identifier}
    assert excinfo.value.deleted_asset_ids == []


@pytest.mark.ai_generated
def test_all_public_api() -> None:
    """``dandi.dandiapi.__all__`` must be defined, resolvable and limited to
    the documented public API (not leak imports or helper names)."""
    m = dandiapi

    assert m.__doc__
    names = set(m.__all__)
    assert len(names) == len(m.__all__)
    for n in names:
        assert hasattr(m, n), n
    ns: dict = {}
    exec("from dandi.dandiapi import *", ns)
    exported = {k for k in ns if k != "__builtins__"}
    assert exported == names
    assert {"DandiAPIClient", "RemoteDandiset", "RemoteAsset"} <= names
    assert not {"APIBase", "RemoteDandisetData", "ZarrEntryServerData"} & names


def _zarr_asset_for_mocked_server() -> BaseRemoteZarrAsset:
    _mock_server_info(dandischema.consts.DANDI_SCHEMA_VERSION)
    now = datetime.now(timezone.utc)
    return BaseRemoteZarrAsset.model_validate(
        {
            "client": DandiAPIClient("https://test.nil/api"),
            "asset_id": "abc",
            "path": "sample.zarr",
            "size": 0,
            "created": now,
            "modified": now,
            "zarr": "zarr-id",
        }
    )


_MOCK_ZARR_URL = "https://test.nil/api/zarr/zarr-id/"


def _zarr_polls() -> int:
    return sum(c.request.url == _MOCK_ZARR_URL for c in responses.calls)


def _mock_zarr_states(*states: dict[str, Any]) -> None:
    for state in states:
        responses.add(
            responses.GET,
            _MOCK_ZARR_URL,
            json={"zarr_id": "zarr-id", "checksum": None, **state},
        )


@pytest.mark.ai_generated
@responses.activate
def test_wait_for_ingestion_without_deferral_support(
    caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    """A server without dandi-archive#3018 never defers; wait for "Complete"."""
    mocker.patch.object(dandiapi, "sleep")
    _mock_zarr_states(
        {"status": "Uploaded"},
        {"status": "Ingesting"},
        {"status": "Complete", "checksum": "abc-1--1"},
    )
    r = _zarr_asset_for_mocked_server().wait_for_ingestion()
    assert r["status"] == "Complete"
    assert r["checksum"] == "abc-1--1"
    assert _zarr_polls() == 3
    assert "Server does not report deferred Zarr ingestion" in caplog.text


@pytest.mark.ai_generated
@responses.activate
def test_wait_for_ingestion_complete(
    caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    mocker.patch.object(dandiapi, "sleep")
    # The second poll comes after a whole progress interval, which is logged
    interval = dandiapi.ZARR_INGESTION_PROGRESS_INTERVAL
    mocker.patch.object(dandiapi, "time", side_effect=[0, 1, interval + 1])
    _mock_zarr_states(
        {"status": "Uploaded", "ingestion_deferred_until": None},
        {"status": "Ingesting", "ingestion_deferred_until": None},
        {
            "status": "Complete",
            "checksum": "abc-1--1",
            "ingestion_deferred_until": None,
        },
    )
    r = _zarr_asset_for_mocked_server().wait_for_ingestion()
    assert r["status"] == "Complete"
    assert _zarr_polls() == 3
    assert "Server does not report deferred Zarr ingestion" not in caplog.text
    assert caplog.text.count("Still waiting for the server to ingest Zarr") == 1


@pytest.mark.ai_generated
@responses.activate
def test_wait_for_ingestion_deferred(mocker: MockerFixture) -> None:
    """A deferred ingestion is not waited for."""
    mocker.patch.object(dandiapi, "sleep")
    deferred_until = "2026-11-17T13:00:00Z"
    _mock_zarr_states(
        {"status": "Uploaded", "ingestion_deferred_until": None},
        {"status": "Ingesting", "ingestion_deferred_until": None},
        {"status": "Uploaded", "ingestion_deferred_until": deferred_until},
    )
    r = _zarr_asset_for_mocked_server().wait_for_ingestion()
    assert r["status"] == "Uploaded"
    assert r["ingestion_deferred_until"] == deferred_until
    assert _zarr_polls() == 3


@pytest.mark.ai_generated
@responses.activate
def test_wait_for_ingestion_retried_after_deferral(mocker: MockerFixture) -> None:
    """
    The server keeps "ingestion_deferred_until" while retrying a deferred
    ingestion; a Zarr being ingested again is waited for.
    """
    mocker.patch.object(dandiapi, "sleep")
    deferred_until = "2026-11-17T13:00:00Z"
    _mock_zarr_states(
        {"status": "Ingesting", "ingestion_deferred_until": deferred_until},
        {
            "status": "Complete",
            "checksum": "abc-1--1",
            "ingestion_deferred_until": None,
        },
    )
    r = _zarr_asset_for_mocked_server().wait_for_ingestion()
    assert r["status"] == "Complete"
    assert _zarr_polls() == 2


@pytest.mark.ai_generated
@responses.activate
def test_wait_for_ingestion_modified_meanwhile(mocker: MockerFixture) -> None:
    mocker.patch.object(dandiapi, "sleep")
    _mock_zarr_states(
        {"status": "Uploaded", "ingestion_deferred_until": None},
        {"status": "Pending", "ingestion_deferred_until": None},
    )
    with pytest.raises(ZarrIngestionError, match="zarr-id was modified"):
        _zarr_asset_for_mocked_server().wait_for_ingestion()


@pytest.mark.ai_generated
@responses.activate
def test_rmfiles_reingest_deferred(
    caplog: pytest.LogCaptureFixture, mocker: MockerFixture
) -> None:
    """``rmfiles(reingest=True)`` does not wait for a deferred ingestion."""
    mocker.patch.object(dandiapi, "sleep")
    asset = _zarr_asset_for_mocked_server()
    responses.add(responses.DELETE, f"{_MOCK_ZARR_URL}files/", status=204)
    responses.add(responses.POST, f"{_MOCK_ZARR_URL}finalize/", status=204)
    deferred_until = "2026-11-18T13:00:00Z"
    _mock_zarr_states(
        {"status": "Uploaded", "ingestion_deferred_until": deferred_until},
    )
    entry = RemoteZarrEntry(
        client=asset.client,
        zarr_id=asset.zarr,
        parts=("arr_0", "c", "0"),
        modified=datetime.now(timezone.utc),
        digest=Digest(algorithm=DigestType.md5, value="0" * 32),
        size=1,
    )
    asset.rmfiles([entry])
    assert _zarr_polls() == 1
    assert [
        r.levelno
        for r in caplog.records
        if r.getMessage()
        == f"Server deferred ingesting Zarr zarr-id, not before {deferred_until}"
    ] == [logging.INFO]
