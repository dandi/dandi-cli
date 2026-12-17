"""End-to-end checks of public and local evidence used before placement."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import Mock

from click.testing import CliRunner, Result
import pytest
import requests
import responses

from .test_manifest import URL
from .test_organize_archive import API
from .test_organize_inventory import IDENTIFIED, WARN, add
from ..cli.cmd_organize import organize
from ..exceptions import OrganizeImpossibleError
from ..support import manifest
from ..support.git_inventory import GitInventory

pytestmark = pytest.mark.ai_generated

ALLOW = "--allow-archive-lookup"
FORCE = "--force-latest"
WARN_API = ("--identity-check", "archive", "inventory", "warn")
PRIOR = "sub-X+Y/sub-X+Y_ses-1.nwb"
TARGET = "sub-X+Y/sub-X+Y_ses-2.nwb"


def asset(subject: str = "X_Y", path: str = PRIOR) -> dict:
    return dict(
        path=path,
        identifier="one",
        digest={"dandi:sha2-256": "a" * 64},
        wasAttributedTo=[dict(schemaKey="Participant", identifier=subject)],
        wasGeneratedBy=[dict(schemaKey="Session", identifier="1")],
    )


def listing(*rows: dict, missing: int = 0) -> dict:
    return dict(
        next=None,
        count=len(rows) + missing,
        results=[dict(path=md["path"], metadata=md) for md in rows],
    )


def message(result: Result) -> str:
    return result.output + str(result.exception)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "dataset"
    root.mkdir()
    (root / "dandiset.yaml").write_text(IDENTIFIED)
    return root


def test_conditional_and_offline_additions(
    root: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
) -> None:
    manifest_server.get(URL, json=[asset()], headers={"ETag": '"one"'})
    manifest_server.get(URL, status=304)
    manifest_server.get(URL, body=requests.ConnectionError())
    for i, flags in enumerate([[], [ALLOW], []], start=2):
        result = add(root, simple1_nwb_metadata, *flags, session=str(i))
        assert result.exit_code == 0, message(result)
        assert (root / TARGET.replace("ses-2", f"ses-{i}")).exists()
    assert len(manifest_server.calls) == 3
    for i, call in enumerate(manifest_server.calls):
        assert call.request.url == URL
        assert "Authorization" not in call.request.headers
        assert call.request.headers.get("If-None-Match") == ('"one"' if i else None)
    (root / TARGET).unlink()
    result = add(root, simple1_nwb_metadata, FORCE, session="5")
    assert "[ambiguous inventory]" in message(result)
    assert TARGET in message(result)
    assert len(manifest_server.calls) == 3


@pytest.mark.parametrize(
    "metadata",
    [
        "embargoed: true",
        "version: 0.1.0",
        "repository: https://sandbox.dandiarchive.org",
    ],
)
def test_no_public_requests_for_other_destinations(
    root: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
    metadata: str,
) -> None:
    (root / "dandiset.yaml").write_text(IDENTIFIED + metadata)
    for flags in ([], [ALLOW], [FORCE]):
        assert add(root, simple1_nwb_metadata, *flags).exit_code != 0
    assert not manifest_server.calls


def test_saved_search_is_specific_to_subject_and_checkout(
    root: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
) -> None:
    manifest_server.get(URL, status=403)
    manifest_server.get(API, json=listing(asset()))
    assert add(root, simple1_nwb_metadata, ALLOW).exit_code == 0
    assert add(root, simple1_nwb_metadata, ALLOW, session="3").exit_code == 0
    assert "[ambiguous inventory]" in message(
        add(root, simple1_nwb_metadata, subject="A_B")
    )
    other = root.parent / "another"
    other.mkdir()
    (other / "dandiset.yaml").write_text(IDENTIFIED)
    assert "[ambiguous inventory]" in message(add(other, simple1_nwb_metadata))
    assert len(manifest_server.calls) == 5
    assert "glob=" in str(manifest_server.calls[1].request.url)


def test_complete_git_skips_optional_search_but_force_requires_it(
    root: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "dandi.organize.git_inventory", lambda root: GitInventory(set(), True)
    )
    manifest_server.get(URL, status=500)
    manifest_server.get(API, body=requests.Timeout())
    assert add(root, simple1_nwb_metadata, ALLOW).exit_code == 0
    result = add(root, simple1_nwb_metadata, ALLOW, FORCE, session="3")
    assert "[archive inventory]" in message(result)
    assert len(manifest_server.calls) == 2
    assert list(root.rglob("*.nwb")) == [root / TARGET]


def test_git_warning_cannot_skip_required_lookup(
    root: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "dandi.organize.git_inventory",
        Mock(side_effect=OrganizeImpossibleError("bad index")),
    )
    manifest_server.get(API, json=listing(asset("X-Y")))
    result = add(root, simple1_nwb_metadata, FORCE, *WARN)
    assert "[archive conflict]" in message(result)
    assert not (root / TARGET).exists()


@pytest.mark.parametrize("first,second", [("X-Y", "X_Y"), ("X_Y", "X-Y")])
@pytest.mark.parametrize("partial", [True, False])
def test_inventory_warning_preserves_same_path_conflicts(
    root: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
    first: str,
    second: str,
    partial: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    if partial:
        manifest_server.get(URL, json=[asset(first)])
        manifest_server.get(API, json=listing(asset(second), missing=1))
        initial, retry = [], [FORCE]
    else:
        manifest_server.get(API, json=listing(asset(first)))
        manifest_server.get(URL, json=[asset(second)])
        initial, retry = [FORCE], []
    result = add(root, simple1_nwb_metadata, *initial, mode="dry")
    assert result.exit_code == int(first != "X_Y")
    result = add(root, simple1_nwb_metadata, *retry, *WARN_API)
    assert "[archive inventory]" in caplog.text
    assert "[archive conflict]" in message(result) and PRIOR in message(result)
    assert not (root / TARGET).exists()
    if partial:
        assert not manifest.read_json(
            next(manifest.cache_dir().glob("checkout*.json"))
        )["searches"]
    else:
        manifest_server.get(API, json=listing(asset()))
        result = add(root, simple1_nwb_metadata, ALLOW)
        assert result.exit_code == 0, message(result)


def test_replacement_invalidates_a_saved_correction(
    root: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
) -> None:
    # A later asset can reuse the path, bytes and original participant ID.
    original = asset("X-Y")
    replacement = dict(original, identifier="replacement")
    manifest_server.get(URL, json=[original])
    manifest_server.get(API, json=listing(asset()))
    manifest_server.get(URL, json=[dict(original, datePublished="2026-12-17")])
    manifest_server.get(URL, json=[replacement])
    manifest_server.get(API, json=listing(replacement))

    def preview(*flags: str) -> Result:
        return add(root, simple1_nwb_metadata, *flags, mode="dry")

    assert "[archive conflict]" in message(preview())
    assert preview(FORCE).exit_code == 0
    assert preview(ALLOW).exit_code == 0
    assert len(manifest_server.calls) == 3
    result = preview()
    assert "[archive inventory]" in message(result)
    assert "[archive conflict]" in message(result)
    result = preview(ALLOW)
    assert "[archive conflict]" in message(result)
    assert "[archive inventory]" not in message(result)
    assert len(manifest_server.calls) == 6


def test_catching_up_retires_older_search(
    root: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
) -> None:
    for owner in ("X-Y", "X-Y", "X_Y", "X-Y"):
        manifest_server.get(URL, json=[asset(owner)])
    manifest_server.get(API, json=listing(asset()))
    assert "[archive conflict]" in message(add(root, simple1_nwb_metadata))
    assert add(root, simple1_nwb_metadata, FORCE).exit_code == 0
    for session in ("3", "4"):
        result = add(root, simple1_nwb_metadata, session=session)
        assert result.exit_code == 0, message(result)
    result = add(root, simple1_nwb_metadata, session="5")
    assert "[archive conflict]" in message(result)


@pytest.mark.parametrize("sessionless", [False, True])
def test_search_only_when_prior_id_is_needed(
    root: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
    sessionless: bool,
) -> None:
    prior = "sub-X+Y/sub-X+Y.nwb" if sessionless else PRIOR
    md = asset(path=prior)
    del md["wasGeneratedBy" if sessionless else "wasAttributedTo"]
    manifest_server.get(URL, json=[md])
    manifest_server.get(API, json=listing(asset(path=prior)))
    result = add(root, simple1_nwb_metadata, ALLOW, mode="dry")
    if sessionless:
        assert result.exit_code == 0 and len(manifest_server.calls) == 1
        source = root.parent / "incoming.nwb"
        result = CliRunner().invoke(
            organize, ["-d", str(root), "-f", "copy", ALLOW, str(source)]
        )
    else:
        assert result.exit_code == 0 and len(manifest_server.calls) == 2
        result = add(root, simple1_nwb_metadata)
    assert result.exit_code == 0, message(result)
    assert (root / TARGET).exists()
    assert sum("glob=" in str(call.request.url) for call in manifest_server.calls) == 1


@pytest.mark.parametrize(
    "case", ["matching", "wrong-key", "damaged", "local-conflict", "archive-conflict"]
)
def test_local_and_archive_evidence(
    root: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
    case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    earlier = root / PRIOR
    earlier.parent.mkdir()
    if case == "damaged":
        earlier.write_bytes(b"unreadable replacement")
    else:
        digest = ("b" if case == "wrong-key" else "a") * 64
        key = f"SHA256E-s123--{digest}.nwb"
        earlier.symlink_to(root / ".git/annex/objects/xx/yy" / key / key)
    if case in ("local-conflict", "archive-conflict"):
        cached = "X-Y" if case == "local-conflict" else "X_Y"
        monkeypatch.setattr(
            "dandi.metadata.nwb.get_cached_annex_ids", lambda _: {"subject_id": cached}
        )
    manifest_server.get(
        URL, json=[asset("X-Y" if case == "archive-conflict" else "X_Y")]
    )
    result = add(root, simple1_nwb_metadata)
    if case == "matching":
        assert result.exit_code == 0, message(result)
    else:
        category = {
            "local-conflict": "ambiguous conflict",
            "archive-conflict": "archive conflict",
        }.get(case, "ambiguous unverified")
        assert f"[{category}]" in message(result)
        assert not (root / TARGET).exists()


def test_damaged_local_record_cannot_be_replaced_by_archive(
    root: Path,
    manifest_server: responses.RequestsMock,
    simple1_nwb_metadata: dict[str, Any],
) -> None:
    manifest_server.get(URL, json=[])
    assert add(root, simple1_nwb_metadata).exit_code == 0
    path = next(manifest.cache_dir().glob("checkout*.json"))
    path.write_bytes(b"incomplete")
    result = add(root, simple1_nwb_metadata, FORCE, session="3")
    assert "[ambiguous inventory]" in message(result)
    assert path.read_bytes() == b"incomplete"
    assert len(manifest_server.calls) == 1
