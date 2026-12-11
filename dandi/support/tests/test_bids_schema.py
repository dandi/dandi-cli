from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
import requests
import responses

from .. import bids_schema
from ..bids_schema import get_bids_schema_path
from ...exceptions import BIDSSchemaUnavailableError

SCHEMA = {"schema_version": "1.2.3", "objects": {}, "rules": {}}
SCHEMA2 = {"schema_version": "1.2.4", "objects": {}, "rules": {}}
URL = "https://example.com/schema.json"


def tag_url(tag: str) -> str:
    return f"https://bids-specification.readthedocs.io/en/{tag}/schema.json"


@pytest.fixture(autouse=True)
def cache_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fresh cache, nothing obtained yet in this process, and no BIDS_SCHEMA"""
    d = tmp_path / "cache"
    monkeypatch.setattr(bids_schema, "_cache_dir", lambda: d)
    monkeypatch.setattr(bids_schema, "_obtained", {})
    monkeypatch.delenv("BIDS_SCHEMA", raising=False)
    return d


def new_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Forget the schemas obtained, as a new process would, but keep the cache"""
    monkeypatch.setattr(bids_schema, "_obtained", {})


@pytest.mark.ai_generated
@pytest.mark.parametrize("env", [None, ""])
def test_none_requested(monkeypatch: pytest.MonkeyPatch, env: str | None) -> None:
    if env is not None:
        monkeypatch.setenv("BIDS_SCHEMA", env)
    assert get_bids_schema_path() is None
    assert get_bids_schema_path("") is None


@pytest.mark.ai_generated
@responses.activate
def test_release_tag(cache_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A BIDS release is fetched from the BIDS website once and then taken from the
    cache without checking for a newer version
    """
    responses.get(tag_url("v1.10.0"), json=SCHEMA)
    path = get_bids_schema_path("v1.10.0")
    assert path is not None
    assert path.parent == cache_dir
    assert json.loads(path.read_text()) == SCHEMA
    assert get_bids_schema_path("v1.10.0") == path
    new_process(monkeypatch)
    assert get_bids_schema_path("v1.10.0") == path
    assert len(responses.calls) == 1


@pytest.mark.ai_generated
@responses.activate
def test_revalidated_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    The cached copy of any other schema is checked for a newer version once per
    process
    """
    responses.get(
        tag_url("stable"),
        json=SCHEMA,
        headers={"ETag": 'W/"abc"', "Last-Modified": "Mon, 07 Dec 2026 10:00:00 GMT"},
    )
    path = get_bids_schema_path("stable")
    assert get_bids_schema_path("stable") == path
    assert len(responses.calls) == 1

    new_process(monkeypatch)
    responses.replace(responses.GET, tag_url("stable"), status=304)
    assert get_bids_schema_path("stable") == path
    assert len(responses.calls) == 2
    headers = responses.calls[1].request.headers
    assert headers["If-None-Match"] == 'W/"abc"'
    assert headers["If-Modified-Since"] == "Mon, 07 Dec 2026 10:00:00 GMT"
    assert path is not None
    assert json.loads(path.read_text()) == SCHEMA


@pytest.mark.ai_generated
@responses.activate
def test_revalidated_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    responses.get(URL, json=SCHEMA, headers={"ETag": '"1"'})
    path = get_bids_schema_path(URL)
    new_process(monkeypatch)
    responses.replace(responses.GET, URL, json=SCHEMA2, headers={"ETag": '"2"'})
    assert get_bids_schema_path(URL) == path
    assert path is not None
    assert json.loads(path.read_text()) == SCHEMA2


@pytest.mark.ai_generated
@responses.activate
def test_offline_uses_cache(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    responses.get(URL, json=SCHEMA)
    path = get_bids_schema_path(URL)
    new_process(monkeypatch)
    responses.replace(responses.GET, URL, body=requests.ConnectionError("offline"))
    with caplog.at_level(logging.WARNING, logger="dandi"):
        assert get_bids_schema_path(URL) == path
    assert any(
        "offline" in r.getMessage() and str(path) in r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING
    )


@pytest.mark.ai_generated
@responses.activate
def test_not_schema_uses_cache(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """
    If the check for a newer version gets something other than a BIDS schema
    (e.g., a login page of a proxy), the cached copy is used
    """
    responses.get(URL, json=SCHEMA)
    path = get_bids_schema_path(URL)
    new_process(monkeypatch)
    responses.replace(responses.GET, URL, body="<html>Log in</html>")
    with caplog.at_level(logging.WARNING, logger="dandi"):
        assert get_bids_schema_path(URL) == path
    assert path is not None
    assert json.loads(path.read_text()) == SCHEMA
    assert any(
        "not valid JSON" in r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING
    )


@pytest.mark.ai_generated
@responses.activate
@pytest.mark.parametrize(
    "kwargs, match",
    [
        ({"body": requests.ConnectionError("offline")}, "Cannot fetch.*offline"),
        ({"status": 404}, "Cannot fetch.*404"),
        ({"body": "<html>"}, "not valid JSON"),
        ({"json": {"objects": {}}}, "has no 'schema_version', 'rules'$"),
        ({"json": ["schema_version"]}, "not a JSON object"),
    ],
)
def test_unavailable(cache_dir: Path, kwargs: dict, match: str) -> None:
    """
    A schema that cannot be fetched, or is not a BIDS schema, cannot be obtained,
    and nothing is cached
    """
    responses.get(URL, **kwargs)
    with pytest.raises(BIDSSchemaUnavailableError, match=match):
        get_bids_schema_path(URL)
    # The failure is remembered for the process
    with pytest.raises(BIDSSchemaUnavailableError, match=match):
        get_bids_schema_path(URL)
    assert len(responses.calls) == 1
    assert not cache_dir.exists() or not any(cache_dir.iterdir())


@pytest.mark.ai_generated
def test_file_url(tmp_path: Path, cache_dir: Path) -> None:
    """A ``file:`` URL is used in place"""
    schema_file = tmp_path / "my schema.json"
    schema_file.write_text(json.dumps(SCHEMA))
    assert get_bids_schema_path(schema_file.resolve().as_uri()) == schema_file.resolve()
    assert not cache_dir.exists()


@pytest.mark.ai_generated
def test_file_url_relative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A relative ``file:`` URL is taken relative to the current directory, and the
    path returned is absolute, as it is given to the BIDS validator as a URL
    """
    (tmp_path / "rel.json").write_text(json.dumps(SCHEMA))
    monkeypatch.chdir(tmp_path)
    path = get_bids_schema_path("file:rel.json")
    assert path == (tmp_path / "rel.json").resolve()
    assert path.is_absolute()
    assert path.as_uri()


@pytest.mark.ai_generated
@pytest.mark.parametrize("spec", ["file://rel.json", "file://server/share/s.json"])
def test_file_url_with_host(spec: str) -> None:
    with pytest.raises(BIDSSchemaUnavailableError, match="names a host"):
        get_bids_schema_path(spec)


@pytest.mark.ai_generated
def test_file_url_unavailable(tmp_path: Path) -> None:
    with pytest.raises(BIDSSchemaUnavailableError, match="Cannot read"):
        get_bids_schema_path((tmp_path / "missing.json").as_uri())
    not_schema = tmp_path / "not-schema.json"
    not_schema.write_text('{"schema_version": "1"}')
    with pytest.raises(BIDSSchemaUnavailableError, match="no 'objects', 'rules'$"):
        get_bids_schema_path(not_schema.as_uri())


@pytest.mark.ai_generated
@pytest.mark.parametrize("spec", ["no-such-schema", "v1.10", "/some/schema.json"])
def test_neither_tag_nor_url(spec: str) -> None:
    with pytest.raises(BIDSSchemaUnavailableError, match="neither a tag"):
        get_bids_schema_path(spec)


@pytest.mark.ai_generated
def test_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """BIDS_SCHEMA is used unless a schema is requested explicitly"""
    env_schema = tmp_path / "env.json"
    env_schema.write_text(json.dumps(SCHEMA))
    arg_schema = tmp_path / "arg.json"
    arg_schema.write_text(json.dumps(SCHEMA2))
    monkeypatch.setenv("BIDS_SCHEMA", env_schema.resolve().as_uri())
    assert get_bids_schema_path() == env_schema.resolve()
    assert get_bids_schema_path(arg_schema.resolve().as_uri()) == arg_schema.resolve()
