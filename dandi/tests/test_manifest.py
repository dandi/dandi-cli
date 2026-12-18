"""Anonymous refresh and offline reuse of a public draft manifest."""

from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests
import responses

from ..support import manifest
from ..support.organize import draft_identity

URL = "https://dandiarchive.s3.amazonaws.com/dandisets/000001/draft/assets.jsonld"
PATH = "sub-A+B/sub-A+B_ses-1.nwb"
ASSET = dict(
    path=PATH,
    identifier="one",
    digest={"dandi:sha2-256": "a" * 64},
    wasAttributedTo=[dict(schemaKey="Participant", identifier="A_B")],
    wasGeneratedBy=[dict(schemaKey="Session", identifier="1")],
    wasDerivedFrom=[
        dict(schemaKey="BioSample", sampleType=dict(name="cell"), identifier="é")
    ],
)
TAG = {"ETag": '"manifest-one"'}


@pytest.mark.ai_generated
def test_whole_manifest(
    monkeypatch: pytest.MonkeyPatch, manifest_server: responses.RequestsMock
) -> None:
    monkeypatch.setattr(
        requests.sessions, "get_netrc_auth", Mock(side_effect=AssertionError)
    )
    monkeypatch.setattr(manifest, "_CHUNK", 1)
    rows = [
        dict(ASSET, unrelated="omit"),
        dict(path="sub-A+B/nested/file.nwb", identifier="two"),
        dict(path="sub-A+B/frame.png", identifier="three"),
        dict(path="outside.nwb", identifier="four"),
        dict(path="sub-X/no-id.nwb", identifier="five"),
    ]
    body = json.dumps(rows, ensure_ascii=False, indent=1).encode()
    manifest_server.get(URL, body=body, headers=TAG)
    manifest_server.get(URL, status=304)
    manifest_server.get(URL, json=[], headers={"ETag": '"manifest-two"'})
    first = manifest.load_manifest("000001")
    assert first and not first.cached and first.revision == sha256(body).hexdigest()
    assert first.records == {PATH: ASSET, "sub-X/no-id.nwb": rows[-1]}
    assert draft_identity(first.records[PATH]) == {
        "subject_id": "A_B",
        "session_id": "1",
        "cell_id": "é",
    }
    assert manifest.load_manifest("000001") == first
    offline = manifest.load_manifest("000001", offline=True)
    assert offline and offline.cached and offline.records == first.records
    assert len(manifest_server.calls) == 2
    second = manifest.load_manifest("000001")
    assert second and not second.records and second.revision != first.revision
    offline = manifest.load_manifest("000001", offline=True)
    assert offline and offline.records == {} and offline.revision == second.revision
    assert len(manifest_server.calls) == 3
    for n, call in enumerate(manifest_server.calls):
        req = call.request
        assert req.url == URL and req.method == "GET" and not req.body
        assert {"Authorization", "Cookie", "Proxy-Authorization"}.isdisjoint(
            req.headers
        )
        assert req.headers.get("If-None-Match") == (TAG["ETag"] if n else None)
    if os.name != "nt":
        (cached,) = manifest.cache_dir().iterdir()
        assert cached.stat().st_mode & 0o077 == 0


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "identifier", ["000001/draft", "000001?label", "../001", "１２３４５６", "123"]
)
def test_invalid_id(manifest_server: responses.RequestsMock, identifier: str) -> None:
    assert manifest.load_manifest(identifier) is None
    assert not manifest_server.calls


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"{}",
        b"[false]",
        b"[{}]",
        b'[{"path":"p","identifier":"x","path":"q"}]',
        b'[{"path":"p","identifier":"x"},]',
        b'[{"path":"p","identifier":"x"}',
        b"[]{}",
        b"[,\xff]",
        json.dumps([ASSET, dict(ASSET, identifier="two")]).encode(),
        json.dumps([ASSET, dict(ASSET, path="new.nwb")]).encode(),
        json.dumps([dict(ASSET, identifier="")]).encode(),
        json.dumps([dict(ASSET, path="/etc/file")]).encode(),
        json.dumps([dict(ASSET, path="sub-A/../file.nwb")]).encode(),
        json.dumps([dict(ASSET, path="sub-A\\file.nwb")]).encode(),
        json.dumps([dict(ASSET, path="sub-A/\0.nwb")]).encode(),
    ],
)
def test_invalid_inventory(
    manifest_server: responses.RequestsMock, body: bytes
) -> None:
    manifest_server.get(URL, body=body)
    assert manifest.load_manifest("000001") is None
    assert manifest.load_manifest("000001", offline=True) is None
    assert not manifest.cache_dir().exists()


@pytest.mark.ai_generated
def test_failed_refresh(manifest_server: responses.RequestsMock) -> None:
    manifest_server.get(URL, body=requests.Timeout())
    manifest_server.get(URL, json=[ASSET], headers=TAG)
    manifest_server.get(URL, status=302, headers={"Location": "https://example.com/"})
    manifest_server.get(URL, status=206, json=[])
    manifest_server.get(URL, status=403)
    manifest_server.get(URL, body=requests.ConnectionError())
    manifest_server.get(URL, body=b"[")
    manifest_server.get(URL, body=b"[]", headers={"Content-Length": "12"})
    assert manifest.load_manifest("000001") is None
    saved = manifest.load_manifest("000001")
    assert saved
    for _ in range(6):
        fallback = manifest.load_manifest("000001")
        assert fallback and fallback.cached and fallback.records == saved.records
    assert len(manifest_server.calls) == 8
    assert all(call.request.url == URL for call in manifest_server.calls)


@pytest.mark.ai_generated
def test_cache_integrity(manifest_server: responses.RequestsMock) -> None:
    manifest_server.get(URL, json=[ASSET], headers=TAG)
    assert manifest.load_manifest("000001")
    (cache,) = manifest.cache_dir().iterdir()
    other = cache.with_name(cache.name.replace("000001", "000002"))
    other.write_bytes(cache.read_bytes())
    assert manifest.load_manifest("000002", offline=True) is None
    cache.write_bytes(cache.read_bytes().replace(b"A_B", b"A-B"))
    assert manifest.load_manifest("000001", offline=True) is None
    manifest_server.get(URL, status=304)
    assert manifest.load_manifest("000001") is None
    assert "If-None-Match" not in manifest_server.calls[-1].request.headers


@pytest.mark.ai_generated
def test_cache_unwritable(manifest_server: responses.RequestsMock) -> None:
    manifest.cache_dir().write_text("file obstructing the cache")
    manifest_server.get(URL, json=[ASSET])
    result = manifest.load_manifest("000001")
    assert result and result.records == {PATH: ASSET}
    assert manifest.load_manifest("000001", offline=True) is None


@pytest.mark.ai_generated
def test_cache_policy(
    monkeypatch: pytest.MonkeyPatch, manifest_server: responses.RequestsMock
) -> None:
    manifest_server.get(URL, json=[ASSET], headers=TAG)
    manifest_server.get(URL, json=[])
    assert manifest.load_manifest("000001")
    monkeypatch.setenv("DANDI_CACHE", "ignore")
    assert manifest.load_manifest("000001", offline=True) is None
    assert manifest.load_manifest("000001")
    assert "If-None-Match" not in manifest_server.calls[-1].request.headers
    monkeypatch.setenv("DANDI_CACHE", "")
    saved = manifest.load_manifest("000001", offline=True)
    assert saved and saved.records == {PATH: ASSET}
    monkeypatch.setenv("DANDI_CACHE", "clear")
    assert manifest.load_manifest("000001", offline=True) is None
    assert not list(manifest.cache_dir().iterdir())


@pytest.mark.ai_generated
def test_response_limits(
    monkeypatch: pytest.MonkeyPatch, manifest_server: responses.RequestsMock
) -> None:
    manifest_server.get(URL, json=[ASSET])
    manifest_server.get(URL, json=[ASSET])
    monkeypatch.setattr(manifest, "_MAX_ITEM_CHARS", 20)
    monkeypatch.setattr(manifest, "_CHUNK", 15)
    assert manifest.load_manifest("000001") is None
    monkeypatch.setattr(manifest, "_MAX_BYTES", 10)
    assert manifest.load_manifest("000001") is None
    assert not manifest.cache_dir().exists()


@pytest.mark.ai_generated
def test_compact_evidence() -> None:
    participant = dict(schemaKey="Participant", identifier="A_B", species="unused")
    record = manifest.project(
        dict(
            ASSET,
            wasAttributedTo=[participant, participant],
            wasGeneratedBy=[
                dict(schemaKey="Session", identifier="one", description="unused"),
                dict(schemaKey="Activity", identifier="other"),
            ],
        )
    )
    assert len(record["wasAttributedTo"]) == 2
    assert "species" not in record["wasAttributedTo"][0]
    assert record["wasGeneratedBy"] == [dict(schemaKey="Session", identifier="one")]
    assert draft_identity(record) == {"session_id": "one", "cell_id": "é"}
    record = manifest.project(dict(ASSET, wasGeneratedBy=["malformed"]))
    assert draft_identity(record) == {"subject_id": "A_B", "cell_id": "é"}


@pytest.mark.ai_generated
def test_atomic_replacement(
    monkeypatch: pytest.MonkeyPatch, manifest_server: responses.RequestsMock
) -> None:
    manifest_server.get(URL, json=[ASSET], headers=TAG)
    manifest_server.get(URL, json=[], headers={"ETag": '"newer"'})
    saved = manifest.load_manifest("000001")
    assert saved
    monkeypatch.setattr(Path, "replace", Mock(side_effect=OSError("disk full")))
    changed = manifest.load_manifest("000001")
    assert changed and changed.records == {}
    offline = manifest.load_manifest("000001", offline=True)
    assert offline and offline.records == saved.records
    assert offline.etag == TAG["ETag"]
    assert len(list(manifest.cache_dir().iterdir())) == 1


@pytest.mark.ai_generated
def test_cache_shape(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_bytes(sha256(b"[]").hexdigest().encode() + b"\n[]")
    with pytest.raises(ValueError, match="Invalid inventory"):
        manifest.read_json(path)
