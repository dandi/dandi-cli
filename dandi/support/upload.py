"""Check the target draft before any upload workers can start writing."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from pathlib import Path
from typing import cast

import requests

from .identity import IdentityChecks, IdentityError, IdentityRules
from .organize import DraftInventoryError, checked_draft_assets, draft_identity
from .. import lgr
from ..consts import NWB_ID_FIELDS
from ..dandiapi import RemoteAsset, RemoteDandiset
from ..exceptions import NotFoundError, OrganizeImpossibleError, UploadValidationError
from ..files import BIDSAsset, LocalAsset, NWBAsset
from ..organize import LABEL_FIELDS, _get_entities, _sanitize_label


def _state(path: Path) -> tuple[int, ...]:
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@dataclass
class CheckedPath:
    """An exact path decision from the same listing used to compare IDs."""

    prior: RemoteAsset | None
    state: tuple[int, ...] | None

    def verify(self, path: Path) -> None:
        if self.state is None or _state(path) != self.state:
            raise UploadValidationError(
                f"{path} changed after the draft check. Review the file and retry upload."
            )


def _subject(path: str) -> str | None:
    folder, _, name = path.partition("/")
    if not folder.startswith("sub-") or "/" in name or not name.endswith(".nwb"):
        return None
    return _sanitize_label(folder[4:]).lower()


def _labels(path: str) -> Iterator[tuple[str, str]]:
    """Use the subject folder and ambiguous session or sample labels within it."""
    folder, _, name = path.partition("/")
    yield "subject_id", _sanitize_label(folder[4:]).lower()
    entities = _get_entities(name)
    for field in NWB_ID_FIELDS:
        if field == "subject_id":
            continue
        label = _sanitize_label(entities.get(LABEL_FIELDS[field], "")).lower()
        if "+" in label:
            yield field, label


def _ids(path: str, md: dict | None) -> dict:
    if not isinstance(md, dict) or md.get("path") != path:
        return {}
    try:
        return draft_identity(md)
    except OrganizeImpossibleError:
        # One malformed relation cannot invalidate a conflict in another.
        ids: dict[str, str] = {}
        for key in ("wasAttributedTo", "wasGeneratedBy", "wasDerivedFrom"):
            try:
                ids.update(draft_identity({key: md.get(key)}))
            except OrganizeImpossibleError:
                continue
        return ids


@dataclass
class _SubjectFolders:
    """Keep one reproducible example per folder for an exact participant ID."""

    proposed: dict[str, str] = dataclass_field(default_factory=dict)
    draft: dict[str, str] = dataclass_field(default_factory=dict)

    def add(self, path: str, *, archive: bool) -> None:
        examples = self.draft if archive else self.proposed
        folder = path.partition("/")[0]
        examples[folder] = min(path, examples.get(folder, path))

    def warn_if_split(self, subject_id: str) -> None:
        if not self.proposed or len(self.draft.keys() | self.proposed.keys()) < 2:
            return
        if len(self.draft) > 1:
            first, second = sorted(self.draft.values())[:2]
            detail = (
                f"Recordings for subject {subject_id!r} are already split across "
                f"draft folders. Examples include {first} and {second}."
            )
        elif self.draft:
            (first,) = self.draft.values()
            second = min(
                self.proposed[f] for f in self.proposed.keys() - self.draft.keys()
            )
            detail = (
                f"Subject {subject_id!r} has a draft recording at {first}. "
                f"Uploading {second} could split its recordings across folders."
            )
        else:
            first, second = sorted(self.proposed.values())[:2]
            detail = (
                f"Subject {subject_id!r} appears in both {first} and {second}. "
                "This upload could split its recordings across folders."
            )
        lgr.warning(
            "%s Use one folder spelling to keep the recordings together.",
            detail,
        )


def _compare(
    checks: IdentityChecks,
    incoming: dict[str, dict],
    earlier: dict[str, dict],
    folders: dict[str, _SubjectFolders],
) -> None:
    """Compare each distinct label once per recording, including within the batch."""
    expected: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
    # A newer draft can occupy the exact name chosen offline, even if
    # neither filename includes the session or sample ID.
    for path, ids in incoming.items():
        if path not in earlier:
            continue
        for field, old in earlier[path].items():
            new = ids.get(field)
            if (
                field != "subject_id"
                and isinstance(new, str)
                and new.strip()
                and old != new
            ):
                checks.record(
                    "archive",
                    "conflict",
                    Path(path),
                    field,
                    f"Conflicting {field} at the proposed replacement path {path}. "
                    f"The draft ID is {old!r}. The incoming ID is {new!r}. "
                    "Check the existing recording. To keep both, rerun "
                    f"dandi organize with --required-field {field}.",
                )
    for paths, archive in ((incoming, False), (earlier, True)):
        for path, ids in paths.items():
            for key in _labels(path):
                field, label = key
                if archive and key not in expected:
                    continue
                context = (
                    "archive" if archive else ("ambiguous" if "+" in label else "plain")
                )
                source = "the target draft" if archive else "the upload selection"
                examples = expected[key]
                value = ids.get(field)
                if not isinstance(value, str) or not value.strip():
                    checks.record(
                        context,
                        "unverified",
                        Path(path),
                        field,
                        f"Cannot verify {field} for {path} in {source}. "
                        "Check the recording and its metadata before uploading.",
                    )
                    continue
                if field == "subject_id":
                    folders[value].add(path, archive=archive)
                # Keep two distinct examples so a local warning cannot
                # mask an archive conflict with the second incoming ID.
                if not archive and len(examples) < 2:
                    examples.setdefault(value, path)
                for other, origin in examples.items():
                    if other == value:
                        continue
                    checks.record(
                        context,
                        "conflict",
                        Path(path),
                        field,
                        f"Conflicting {field} for {path} in {source}. "
                        f"Its ID is {value!r}. The incoming ID for {origin} is {other!r}. "
                        "Check both recordings and correct the IDs or paths before uploading.",
                    )


def check_upload_inventory(
    remote: RemoteDandiset,
    selected: Iterable[LocalAsset],
    rules: IdentityRules,
    will_replace: Callable[[NWBAsset, RemoteAsset], bool],
) -> dict[str, CheckedPath]:
    """Fetch one listing per subject, also replacing per-file existence queries."""
    checks = IdentityChecks(rules, None)
    plan: dict[str, CheckedPath] = {}
    groups: dict[str, dict[str, NWBAsset]] = defaultdict(dict)
    for asset in selected:
        if not isinstance(asset, NWBAsset) or isinstance(asset, BIDSAsset):
            continue
        subject = _subject(asset.path)
        if subject is None:
            continue
        if not asset.filepath.is_file():
            # A dropped link is not a proposed addition. If the content
            # reappears before its worker runs, require a fresh check.
            plan[asset.path] = CheckedPath(None, None)
            continue
        groups[subject][asset.path] = asset
    if not groups:
        return plan

    # Avoid importing the NWB stack for uploads of unrelated assets.
    from ..metadata.nwb import get_metadata

    url = remote.version_api_path + "assets/"

    def fetch(params: dict[str, str]) -> requests.Response:
        return cast(
            requests.Response,
            remote.client.get(
                url, params=params, json_resp=False, timeout=30, allow_redirects=False
            ),
        )

    folders: dict[str, _SubjectFolders] = defaultdict(_SubjectFolders)
    for subject, files in sorted(groups.items()):
        prior: dict[str, RemoteAsset] = {}
        earlier: dict[str, dict] = {}
        try:
            for row in checked_draft_assets(
                remote.client.get_url(url), remote.identifier, subject, fetch
            ):
                path = row["path"]
                if _subject(path) != subject:
                    continue
                md = row.get("metadata")
                if not isinstance(md, dict) or md.get("path") != path:
                    md = None
                earlier[path] = _ids(path, md)
                if path in files:
                    data = row.copy()
                    data.pop("metadata", None)
                    prior[path] = RemoteAsset.from_data(remote, data, md)
        except (DraftInventoryError, ValueError, TypeError) as exc:
            checks.record(
                "archive",
                "inventory",
                None,
                "paths",
                f"Insufficient inventory evidence for sub-{subject} in the target "
                f"draft of Dandiset {remote.identifier}. {exc} "
                "Check access to the draft and retry upload.",
            )
            # A partial listing cannot authorize an overwrite. Recover exact
            # paths now so the ordinary ID rules still apply before any writes.
            if not checks.blocked():
                for path in files.keys() - prior.keys():
                    try:
                        asset_at_path = remote.get_asset_by_path(path)
                    except NotFoundError:
                        continue
                    prior[path] = asset_at_path

        incoming: dict[str, dict] = {}
        for path, asset in files.items():
            extant = prior.get(path)
            plan[path] = CheckedPath(extant, _state(asset.filepath))
            if extant is not None:
                # Exact replacements already need the remote metadata. If
                # the listing omitted it, use the detail response for both
                # checks and keep it on this short-lived asset.
                metadata = extant.get_raw_metadata()
                if not isinstance(metadata, dict) or metadata.get("path") != path:
                    raise UploadValidationError(
                        f"Cannot verify the target draft metadata path for {path}. "
                        "Check the draft before replacing this asset."
                    )
                extant._metadata = metadata
                earlier[path] = _ids(path, metadata)
                if not will_replace(asset, extant):
                    continue
            try:
                incoming[path] = get_metadata(asset.filepath)
            except Exception:
                incoming[path] = {}
        _compare(checks, incoming, earlier, folders)

    for subject_id, examples in sorted(folders.items()):
        examples.warn_if_split(subject_id)
    try:
        checks.finish()
    except IdentityError as exc:
        raise UploadValidationError(str(exc)) from exc
    return plan
