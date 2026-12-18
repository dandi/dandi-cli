"""Public draft evidence for reused labels in organized NWB paths."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator
import os
from pathlib import Path
import re

import requests
from ruamel.yaml.error import YAMLError
from yarl import URL

from ..consts import DANDISET_ID_REGEX, EmbargoStatus, known_instances
from ..dandiset import Dandiset
from ..exceptions import OrganizeImpossibleError


class DraftInventoryError(OrganizeImpossibleError):
    """The draft listing could not establish which recording paths exist."""


def _require_public_instance() -> None:
    # get_instance() performs network discovery, even for known instances.
    production = known_instances["dandi"]
    selected = os.environ.get("DANDI_INSTANCE", production.name)
    if selected != production.name and selected.rstrip("/") not in production.urls():
        raise DraftInventoryError(
            "Public draft lookup requires the production DANDI Archive. "
            "Check DANDI_INSTANCE and set it to dandi only for a production draft. "
            "For other archives, use a complete Git checkout without --force-latest."
        )


def draft_identifier(root: Path) -> str:
    """Accept an ID alone, but never ignore evidence of another draft or archive."""
    _require_public_instance()
    try:
        md = Dandiset(root).metadata
    except (ValueError, OSError, YAMLError) as exc:
        raise DraftInventoryError(
            "Cannot read the draft identifier from dandiset.yaml at the destination."
        ) from exc
    if not isinstance(md, dict) or not isinstance(md.get("dandiset", {}), dict):
        raise DraftInventoryError("Invalid Dandiset metadata in dandiset.yaml.")

    # Dandiset.identifier strips arbitrary archive prefixes. Check both the
    # current and legacy locations, which can coexist after a metadata update.
    records = (md, md.get("dandiset", {}))
    ids = set()
    for record in records:
        if "identifier" in record:
            raw = record["identifier"]
            if not isinstance(raw, str) or not re.fullmatch(
                rf"(?:DANDI:)?{DANDISET_ID_REGEX}", raw
            ):
                raise DraftInventoryError("Invalid DANDI identifier in dandiset.yaml.")
            ids.add(raw.removeprefix("DANDI:"))
    if len(ids) != 1:
        raise DraftInventoryError(
            "A public draft lookup requires one consistent DANDI identifier in "
            "dandiset.yaml at the destination."
        )
    identifier = ids.pop()
    for record in records:
        _check_draft_metadata(record, identifier)
    return identifier


def _check_draft_metadata(md: dict, identifier: str) -> None:
    """Check local metadata without following links or querying the archive."""
    instance = known_instances["dandi"]
    draft = f"DANDI:{identifier}/draft"
    gui = instance.gui
    urls = (
        f"{gui}/dandiset/{identifier}/draft",
        f"{gui}/{identifier}/draft",  # Legacy public URLs
        f"{gui}/dandiset/{identifier}",
    )
    assets = f"{instance.api}/dandisets/{identifier}/versions/draft/assets"
    locations = md.get("manifestLocation", [])
    url = md.get("url", urls[0])
    repository = md.get("repository", gui)
    if (
        md.get("version", "draft") != "draft"
        or md.get("id", draft) != draft
        or not isinstance(url, str)
        or url.removesuffix("/") not in urls
        or not isinstance(repository, str)
        or repository.removesuffix("/") != gui
        or not isinstance(locations, list)
        or any(
            not isinstance(path, str) or path.removesuffix("/") != assets
            for path in locations
        )
    ):
        raise DraftInventoryError(
            "The archive, identifier or version in dandiset.yaml does not match "
            "a draft on the public DANDI Archive."
        )

    access = md.get("access", [])
    if isinstance(access, dict):
        access = [access]  # Older Dandisets used a single access record.
    if (
        not isinstance(access, list)
        or any(
            not isinstance(item, dict)
            or item.get("status") not in ("dandi:OpenAccess", "open")
            for item in access
        )
        or any(
            md.get(key, EmbargoStatus.OPEN.value) != EmbargoStatus.OPEN.value
            for key in ("embargoStatus", "embargo_status")
        )
        or md.get("embargoed", False) is not False
    ):
        raise DraftInventoryError(
            "Access in dandiset.yaml is restricted or unclear. "
            "Cannot request a public draft inventory."
        )


def _anonymous(request: requests.PreparedRequest) -> requests.PreparedRequest:
    """An explicit auth handler keeps Requests from using .netrc credentials."""
    return request


def draft_recordings(identifier: str, label: str) -> Iterator[tuple[str, dict | None]]:
    """List a subject's possible spellings without fetching individual assets."""
    _require_public_instance()
    url = (
        f"{known_instances['dandi'].api}/dandisets/{identifier}/versions/draft/assets/"
    )

    def fetch(params: dict[str, str]) -> requests.Response:
        return requests.get(
            url, params=params, timeout=10, allow_redirects=False, auth=_anonymous
        )

    for row in checked_draft_assets(url, identifier, label, fetch):
        yield row["path"], row.get("metadata")


def checked_draft_assets(
    url: str,
    identifier: str,
    label: str,
    fetch: Callable[[dict[str, str]], requests.Response],
) -> Iterator[dict]:
    """Check the count, paths and pagination of a subject listing.

    The caller chooses the transport. Organize uses a public endpoint only
    with explicit consent. Upload uses the authenticated target instance.
    """
    # The Archive glob is case-insensitive. Each '+' could have been a literal
    # plus, a hyphen, or punctuation retained by an older organizer.
    if not label.strip("+"):
        raise DraftInventoryError(
            f"Cannot narrow the draft search for sub-{label}. "
            "Use a more specific subject ID."
        )
    pattern = "sub-" + re.sub(r"\++", "*", label) + "/*.nwb"
    params = dict(glob=pattern, metadata="true", order="path", page_size="1000")
    seen: set[str] = set()
    page = 1
    try:
        while True:
            response = fetch(params)
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError(f"Unexpected response status {response.status_code}")
            data = response.json()
            # The Archive only supplies the total count on the first page.
            if page == 1:
                count = data["count"]
                if type(count) is not int or count < 0:
                    raise ValueError("Invalid asset count")
            rows = data["results"]
            if not isinstance(rows, list):
                raise ValueError("Invalid asset list")
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError("Invalid asset record")
                path = row["path"]
                if not isinstance(path, str) or path in seen:
                    raise ValueError("Invalid or duplicate asset path")
                seen.add(path)
                yield row
            if data["next"] is None:
                if len(seen) != count:
                    raise ValueError("Incomplete asset list")
                break
            page += 1
            params = dict(params, page=str(page))
            # Never follow a redirect or a next link to an unrelated endpoint.
            if not rows or len(seen) >= count or not isinstance(data["next"], str):
                raise ValueError("Invalid pagination")
            following = URL(data["next"])
            if following.with_query(None) != URL(url) or sorted(
                following.query.items()
            ) != sorted(params.items()):
                raise ValueError("Unexpected next page")
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        raise DraftInventoryError(
            f"Cannot check the draft of Dandiset {identifier} for sub-{label} "
            f"({exc})."
        ) from exc


def annex_sha256(root: Path, path: Path) -> str | None:
    """Return the digest from a SHA-256 link in this checkout's object store."""
    if not path.is_symlink():
        return None
    try:
        target = path.resolve()
        objects = (root / ".git" / "annex" / "objects").resolve()
    except (OSError, RuntimeError):
        return None
    if not target.is_relative_to(objects) or target.parent.name != target.name:
        return None
    key = re.fullmatch(r"SHA256E?-s[0-9]+--([0-9a-f]{64})(?:[.].*)?", target.name)
    return key[1] if key else None


def matches_annex_key(root: Path, path: Path, metadata: dict) -> bool:
    """Require a dropped SHA-256 annex link and its independently recorded digest."""
    key = annex_sha256(root, path)
    digest = metadata.get("digest")
    return bool(
        key and isinstance(digest, dict) and digest.get("dandi:sha2-256") == key
    )


def _records(md: dict, relation: str) -> list[dict]:
    records = md.get(relation)
    if records is None:
        return []
    if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
        raise OrganizeImpossibleError(f"Invalid {relation} in public draft metadata.")
    return records


def draft_identity(metadata: dict) -> dict[str, str]:
    """Read single unambiguous identifiers from the DANDI asset metadata."""
    fields: dict[str, list] = defaultdict(list)
    for field, relation, kind in (
        ("subject_id", "wasAttributedTo", "Participant"),
        ("session_id", "wasGeneratedBy", "Session"),
    ):
        for record in _records(metadata, relation):
            if record.get("schemaKey") == kind:
                fields[field].append(record.get("identifier"))

    # Reverse the nesting used by metadata.util.extract_wasDerivedFrom().
    samples = _records(metadata, "wasDerivedFrom").copy()
    while samples:
        sample = samples.pop()
        if sample.get("schemaKey") != "BioSample":
            continue
        sample_type = sample.get("sampleType", {})
        if not isinstance(sample_type, dict) or not isinstance(
            sample_type.get("name"), str
        ):
            raise OrganizeImpossibleError(
                "Invalid sample type in public draft metadata."
            )
        sample_field = {
            "tissuesample": "tissue_sample_id",
            "slice": "slice_id",
            "cell": "cell_id",
        }.get(sample_type["name"])
        if sample_field is not None:
            fields[sample_field].append(sample.get("identifier"))
        samples.extend(_records(sample, "wasDerivedFrom"))
    return {
        field: ids[0]
        for field, ids in fields.items()
        if len(ids) == 1 and isinstance(ids[0], str) and ids[0].strip()
    }
