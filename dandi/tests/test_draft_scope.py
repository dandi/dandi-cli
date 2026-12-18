"""Check the destination before making any anonymous archive requests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import requests
import responses

from .test_manifest import URL
from .test_organize_archive import API
from .test_organize_inventory import IDENTIFIED, add
from .test_organize_manifest import ALLOW, FORCE, asset, listing, message
from ..support.git_inventory import GitInventory
from ..support.organize import DraftInventoryError, draft_identifier, draft_recordings

pytestmark = pytest.mark.ai_generated

ASSETS = "https://api.dandiarchive.org/api/dandisets/001203/versions/draft/assets/"
PUBLIC = {
    "identifier": "DANDI:001203",
    "id": "DANDI:001203/draft",
    "version": "draft",
    "access": [{"status": "dandi:OpenAccess", "schemaKey": "AccessRequirements"}],
    "repository": "https://dandiarchive.org",
    "url": "https://dandiarchive.org/dandiset/001203/draft",
    "manifestLocation": [ASSETS],
}


@pytest.fixture(autouse=True)
def default_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DANDI_INSTANCE", raising=False)


@pytest.mark.parametrize(
    "record",
    [
        PUBLIC,
        {"identifier": "001203"},
        {"identifier": "DANDI:001203"},
        {"dandiset": {"identifier": "DANDI:001203"}},
        {**PUBLIC, "dandiset": {"identifier": "001203"}},
        {
            "identifier": "001203",
            "access": {"status": "open"},
            "url": "https://dandiarchive.org/001203/draft",
        },
    ],
)
def test_public_draft(tmp_path: Path, record: dict) -> None:
    (tmp_path / "dandiset.yaml").write_text(json.dumps(record))
    assert draft_identifier(tmp_path) == "001203"


@pytest.mark.parametrize(
    "change",
    [
        {"identifier": "OTHER:001203"},
        {"identifier": "DANDI:001203/draft"},
        {"identifier": 1203},
        {"identifier": "001203\n"},
        {"identifier": "１２３４５６"},
        {"dandiset": {"identifier": "DANDI:000001"}},
        {"dandiset": {"version": "0.231201.1234"}},
        {"dandiset": {"access": {"status": "embargoed"}}},
        {"version": "0.231201.1234"},
        {"id": "DANDI:000001/draft"},
        {"repository": "https://sandbox.dandiarchive.org"},
        {"url": "https://dandiarchive.org.example.org/dandiset/001203/draft"},
        {"url": "https://dandiarchive.org/dandiset/001204/draft"},
        {"url": "https://dandiarchive.org/dandiset/001203/0.231201.1234"},
        {"manifestLocation": [ASSETS, ASSETS.replace("api.", "api.sandbox.")]},
        {"manifestLocation": [ASSETS.replace("001203", "001204")]},
        {"access": [{"status": "dandi:EmbargoedAccess"}]},
        {"access": [{"status": "dandi:OpenAccess"}, {"status": "restricted"}]},
        {"access": [None]},
        {"embargoStatus": "EMBARGOED"},
        {"embargo_status": "UNEMBARGOING"},
        {"embargoed": True},
    ],
)
def test_reject_contradictory_metadata(tmp_path: Path, change: dict) -> None:
    (tmp_path / "dandiset.yaml").write_text(json.dumps({**PUBLIC, **change}))
    with pytest.raises(DraftInventoryError, match="dandiset.yaml"):
        draft_identifier(tmp_path)


@pytest.mark.parametrize(
    "text", [None, "{}", "identifier: [broken", "[]", "dandiset: not-a-record"]
)
def test_missing_or_invalid_metadata(tmp_path: Path, text: str | None) -> None:
    if text is not None:
        (tmp_path / "dandiset.yaml").write_text(text)
    with pytest.raises(DraftInventoryError, match="dandiset.yaml"):
        draft_identifier(tmp_path)


@pytest.mark.parametrize(
    "instance",
    ["dandi", "https://dandiarchive.org/", "https://api.dandiarchive.org/api"],
)
def test_production_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, instance: str
) -> None:
    monkeypatch.setenv("DANDI_INSTANCE", instance)
    (tmp_path / "dandiset.yaml").write_text(IDENTIFIED)
    assert draft_identifier(tmp_path) == "000001"


@pytest.mark.parametrize(
    "instance",
    [
        "dandi-sandbox",
        "unknown",
        "",
        "https://api.sandbox.dandiarchive.org/api",
        "https://dandiarchive.org.example.org",
        "https://api.dandiarchive.org/api?test",
    ],
)
def test_other_instance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manifest_server: responses.RequestsMock,
    instance: str,
) -> None:
    monkeypatch.setenv("DANDI_INSTANCE", instance)
    (tmp_path / "dandiset.yaml").write_text(IDENTIFIED)
    with pytest.raises(DraftInventoryError, match="DANDI_INSTANCE"):
        draft_identifier(tmp_path)
    with pytest.raises(DraftInventoryError, match="DANDI_INSTANCE"):
        list(draft_recordings("000001", "x+y"))
    assert not manifest_server.calls


def test_sandbox_does_not_reuse_public_inventory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
) -> None:
    root = tmp_path / "dataset"
    root.mkdir()
    (root / "dandiset.yaml").write_text(IDENTIFIED)
    monkeypatch.setenv("DANDI_INSTANCE", "dandi")
    manifest_server.get(URL, json=[asset()])
    manifest_server.get(API, json=listing(asset()))
    for flags in ([], [FORCE]):
        result = add(root, simple1_nwb_metadata, *flags, mode="dry")
        assert result.exit_code == 0, message(result)
    assert len(manifest_server.calls) == 2

    monkeypatch.setenv("DANDI_INSTANCE", "dandi-sandbox")
    for flags in ([], [ALLOW]):
        result = add(root, simple1_nwb_metadata, *flags)
        assert result.exit_code != 0 and "[ambiguous inventory]" in message(result)
    result = add(root, simple1_nwb_metadata, FORCE)
    assert result.exit_code != 0 and "DANDI_INSTANCE" in message(result)
    assert not list(root.rglob("*.nwb"))

    monkeypatch.setattr(
        "dandi.organize.git_inventory", lambda root: GitInventory(set(), True)
    )
    result = add(root, simple1_nwb_metadata, ALLOW)
    assert result.exit_code == 0, message(result)
    assert len(manifest_server.calls) == 2


def test_anonymous_search_across_pages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manifest_server: responses.RequestsMock,
) -> None:
    netrc = tmp_path / ".netrc"
    netrc.write_text("machine api.dandiarchive.org login example password dummy\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))
    with requests.Session() as session:
        control = session.prepare_request(requests.Request("GET", ASSETS))
        assert "Authorization" in control.headers

    following = (
        ASSETS + "?glob=sub-x*y/*.nwb&metadata=true&order=path&page_size=1000&page=2"
    )
    first, last = ("sub-X+Y/one.nwb", "sub-X+Y/two.nwb")
    manifest_server.get(
        ASSETS, json=dict(count=2, next=following, results=[dict(path=first)])
    )
    manifest_server.get(ASSETS, json=dict(next=None, results=[dict(path=last)]))
    assert list(draft_recordings("001203", "x+y")) == [(first, None), (last, None)]
    assert len(manifest_server.calls) == 2
    for call in manifest_server.calls:
        assert "Authorization" not in call.request.headers


def test_public_search_rejects_redirects(
    manifest_server: responses.RequestsMock,
) -> None:
    manifest_server.get(
        ASSETS, status=302, headers={"Location": "https://example.org/"}
    )
    with pytest.raises(DraftInventoryError, match="302"):
        list(draft_recordings("001203", "x+y"))
    assert len(manifest_server.calls) == 1
