"""Check the destination before making any anonymous archive requests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ..support.organize import DraftInventoryError, draft_identifier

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
