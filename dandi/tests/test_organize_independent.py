"""Check every recording when a local file and draft versions share a path."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import Mock

from click.testing import CliRunner
from pynwb.file import Subject
import pytest
import responses

from .test_manifest import URL
from .test_organize_archive import API
from .test_organize_inventory import IDENTIFIED, add
from .test_organize_manifest import (
    ALLOW,
    FORCE,
    PRIOR,
    TARGET,
    WARN_API,
    asset,
    listing,
    message,
)
from ..cli.cmd_organize import organize
from ..metadata.nwb import get_cached_annex_ids, get_metadata
from ..pynwb_utils import make_nwb_file
from ..support import digests

pytestmark = pytest.mark.ai_generated

WARN_ID = ("--identity-check", "archive", "unverified", "warn")


@pytest.fixture
def checkout(tmp_path: Path, simple1_nwb_metadata: dict[str, Any]) -> Path:
    root = tmp_path / "dataset"
    path = root / PRIOR
    path.parent.mkdir(parents=True)
    (root / "dandiset.yaml").write_text(IDENTIFIED)
    make_nwb_file(
        path,
        subject=Subject(subject_id="X_Y"),
        **dict[str, Any](simple1_nwb_metadata, session_id="1"),
    )
    return root


def unidentified() -> dict:
    row = asset()
    del row["wasAttributedTo"]
    return row


@pytest.mark.parametrize("case", ["unknown", "matching", "live"])
def test_distinguishing_sessions_requires_the_earlier_recordings(
    checkout: Path,
    simple1_nwb_metadata: dict[str, Any],
    manifest_server: responses.RequestsMock,
    case: str,
) -> None:
    prior = "sub-X+Y/sub-X+Y.nwb"
    existing = (checkout / PRIOR).rename(checkout / prior)
    row = asset(path=prior)
    del row["wasGeneratedBy"]
    if case == "matching":
        row["digest"]["dandi:sha2-256"] = sha256(existing.read_bytes()).hexdigest()
    manifest_server.get(URL, json=[row])
    if case == "live":
        manifest_server.get(API, json=listing(asset(path=prior)))
    source = checkout.parent / "session2.nwb"
    make_nwb_file(
        source,
        subject=Subject(subject_id="X_Y"),
        **dict[str, Any](simple1_nwb_metadata, session_id="2"),
    )
    flags = [] if case == "unknown" else [ALLOW]
    result = CliRunner().invoke(
        organize, ["-d", str(checkout), "-f", "copy", *flags, str(source)]
    )
    assert len(manifest_server.calls) == 1 + int(case == "live")
    if case == "unknown":
        assert result.exit_code == 1 and "distinguish sessions" in message(result)
    else:
        assert result.exit_code == 0, message(result)
    assert (checkout / TARGET).exists() == (case != "unknown")


@pytest.mark.parametrize("force", [False, True])
def test_local_id_cannot_cover_a_different_recording(
    checkout: Path,
    simple1_nwb_metadata: dict[str, Any],
    manifest_server: responses.RequestsMock,
    caplog: pytest.LogCaptureFixture,
    force: bool,
) -> None:
    row = unidentified()
    if force:
        manifest_server.get(API, json=listing(row))
    else:
        manifest_server.get(URL, json=[row])
    flags = [FORCE] if force else []
    result = add(checkout, simple1_nwb_metadata, *flags)
    assert result.exit_code == 1 and "[archive unverified]" in message(result)
    assert PRIOR in message(result) and "subject_id" in message(result)
    assert not (checkout / TARGET).exists()

    result = add(checkout, simple1_nwb_metadata, *flags, *WARN_ID)
    assert result.exit_code == 0, message(result)
    assert "[archive unverified]" in caplog.text
    assert (checkout / TARGET).is_file()


@pytest.mark.parametrize(
    "current,problem",
    [("X_Y", None), ("X-Y", "archive conflict"), (None, "archive unverified")],
)
def test_live_check_fills_only_the_missing_archive_id(
    checkout: Path,
    simple1_nwb_metadata: dict[str, Any],
    manifest_server: responses.RequestsMock,
    current: str | None,
    problem: str | None,
) -> None:
    manifest_server.get(URL, json=[unidentified()])
    manifest_server.get(
        API, json=listing(asset(current) if current else unidentified())
    )
    result = add(checkout, simple1_nwb_metadata, ALLOW)
    assert len(manifest_server.calls) == 2
    if problem:
        assert result.exit_code == 1 and f"[{problem}]" in message(result)
        assert not (checkout / TARGET).exists()
    else:
        assert result.exit_code == 0, message(result)
        assert (checkout / TARGET).is_file()


@pytest.mark.parametrize("case", ["known", "same", "unreadable", "absent", "conflict"])
def test_digest_is_used_only_to_resolve_a_missing_id(
    checkout: Path,
    simple1_nwb_metadata: dict[str, Any],
    manifest_server: responses.RequestsMock,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    path = checkout / PRIOR
    row = {"known": asset(), "conflict": asset("X-Y")}.get(case, unidentified())
    if case == "absent":
        del row["digest"]
    else:
        row["digest"]["dandi:sha2-256"] = sha256(path.read_bytes()).hexdigest()
    digest = Mock(wraps=digests.get_digest)
    if case == "unreadable":
        digest.side_effect = OSError("cannot read checksum")
    monkeypatch.setattr(digests, "get_digest", digest)
    manifest_server.get(URL, json=[row])
    allowed = case in ("known", "same")
    result = add(checkout, simple1_nwb_metadata, *([ALLOW] if allowed else []))
    assert len(manifest_server.calls) == 1
    assert digest.call_count == int(case in ("same", "unreadable"))
    if allowed:
        assert result.exit_code == 0, message(result)
    else:
        issue = "conflict" if case == "conflict" else "unverified"
        assert result.exit_code == 1 and f"[archive {issue}]" in message(result)
    assert (checkout / TARGET).exists() == allowed


@pytest.mark.parametrize("known_first", [True, False])
@pytest.mark.parametrize("local", ["absent", "readable", "dropped"])
def test_disagreeing_archives_retain_missing_ids(
    checkout: Path,
    simple1_nwb_metadata: dict[str, Any],
    manifest_server: responses.RequestsMock,
    caplog: pytest.LogCaptureFixture,
    local: str,
    known_first: bool,
) -> None:
    path = checkout / PRIOR
    if local != "readable":
        path.unlink()
    if local == "dropped":
        key = f"SHA256E-s123--{'a' * 64}.nwb"
        path.symlink_to(checkout / ".git/annex/objects/aa/bb" / key / key)
    unknown = unidentified()
    unknown["digest"]["dandi:sha2-256"] = "b" * 64
    first, second = (asset(), unknown) if known_first else (unknown, asset())
    manifest_server.get(API, json=listing(first))
    manifest_server.get(URL, json=[second])
    initial = add(checkout, simple1_nwb_metadata, FORCE, mode="dry")
    assert initial.exit_code == int(not known_first), message(initial)

    result = add(checkout, simple1_nwb_metadata, *WARN_API)
    assert "[archive inventory]" in caplog.text
    assert result.exit_code == 1 and "[archive unverified]" in message(result)
    assert "[ambiguous unverified]" not in message(result)
    assert PRIOR in message(result) and not (checkout / TARGET).exists()


@pytest.mark.parametrize("same_content", [True, False])
def test_cached_annex_ids_cover_only_their_own_key(
    checkout: Path,
    simple1_nwb_metadata: dict[str, Any],
    manifest_server: responses.RequestsMock,
    same_content: bool,
) -> None:
    path = checkout / PRIOR
    digest = sha256(path.read_bytes()).hexdigest()
    key = f"SHA256E-s{path.stat().st_size}--{digest}.nwb"
    target = checkout / ".git/annex/objects/aa/bb" / key / key
    target.parent.mkdir(parents=True)
    path.rename(target)
    path.symlink_to(target)
    get_metadata(path)
    target.unlink()
    assert get_cached_annex_ids(path)["subject_id"] == "X_Y"

    row = unidentified()
    if same_content:
        row["digest"]["dandi:sha2-256"] = digest
    manifest_server.get(URL, json=[row])
    result = add(checkout, simple1_nwb_metadata, *([ALLOW] if same_content else []))
    assert len(manifest_server.calls) == 1
    assert result.exit_code == int(not same_content), message(result)
    if not same_content:
        assert "[archive unverified]" in message(result)
    assert (checkout / TARGET).exists() == same_content


def test_archive_warning_does_not_excuse_an_unreadable_local_file(
    checkout: Path,
    simple1_nwb_metadata: dict[str, Any],
    manifest_server: responses.RequestsMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    (checkout / PRIOR).write_bytes(b"unreadable replacement")
    manifest_server.get(URL, json=[unidentified()])
    result = add(checkout, simple1_nwb_metadata, *WARN_ID)
    assert "[archive unverified]" in caplog.text
    assert result.exit_code == 1 and "[ambiguous unverified]" in message(result)
    assert not (checkout / TARGET).exists()


def test_missing_subject_and_session_share_one_digest_check(
    checkout: Path,
    simple1_nwb_metadata: dict[str, Any],
    manifest_server: responses.RequestsMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    relative = "sub-X+Y/sub-X+Y_ses-day+1_ecephys.nwb"
    path = checkout / relative
    make_nwb_file(
        path,
        subject=Subject(subject_id="X_Y"),
        **dict[str, Any](simple1_nwb_metadata, session_id="day_1"),
    )
    row = dict(
        path=relative,
        identifier="two",
        digest={"dandi:sha2-256": sha256(path.read_bytes()).hexdigest()},
    )
    digest = Mock(wraps=digests.get_digest)
    monkeypatch.setattr(digests, "get_digest", digest)
    manifest_server.get(URL, json=[row])
    result = add(checkout, simple1_nwb_metadata, ALLOW, session="day_1")
    assert result.exit_code == 0, message(result)
    digest.assert_called_once_with(path, "sha256")
    assert len(manifest_server.calls) == 1
