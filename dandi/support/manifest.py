"""Download and cache a public draft's whole assets.jsonld for organization."""

from __future__ import annotations

from codecs import iterdecode
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from platformdirs import user_cache_path
import requests

from ..consts import DANDISET_ID_REGEX

lgr = logging.getLogger(__name__)

# The largest manifest in the December 2026 audit was 330 MB. Most of its
# entries were unrelated to organization. Discard those as we read the array.
_MAX_BYTES = 512 * 1024 * 1024
_MAX_ITEM_CHARS = 8 * 1024 * 1024
_CHUNK = 64 * 1024


@dataclass(frozen=True)
class Manifest:
    """Archive evidence for direct NWBs in one public Dandiset."""

    #: Metadata keyed by the path in the manifest.
    records: dict[str, dict]
    #: SHA-256 of the decoded response body. The draft can change independently.
    revision: str
    #: True for offline use or fallback after a failed refresh.
    cached: bool = False
    #: A conditional request can check whether the stored S3 object changed.
    etag: str | None = None


def cache_dir() -> Path:
    """Return the per-user directory for organization inventories."""
    return user_cache_path("dandi") / "organize"


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return record


def _assets(chunks: Iterable[bytes]) -> Iterator[dict]:
    """Read a single JSON array of objects, retaining at most one partial asset."""
    decoder = json.JSONDecoder(object_pairs_hook=_unique_fields)
    pending = ""
    expected = "["
    for chunk in iterdecode(chunks, "utf-8"):
        data = pending + chunk
        pos = 0
        while pos < len(data):
            char = data[pos]
            if char in " \t\r\n":
                pos += 1
                continue
            if char not in expected:
                raise ValueError("Invalid manifest array")
            if char == "{":
                try:
                    asset, end = decoder.raw_decode(data, pos)
                except json.JSONDecodeError:
                    # A record may span several network reads.
                    break
                if end - pos > _MAX_ITEM_CHARS:
                    raise ValueError("Manifest record too large")
                yield asset
                pos = end
                expected = ",]"
            else:
                expected = {"[": "{]", ",": "{", "]": ""}[char]
                pos += 1
        pending = data[pos:]
        if len(pending) > _MAX_ITEM_CHARS:
            raise ValueError("Manifest record too large")
    if expected:
        raise ValueError("Incomplete manifest array")


def project(metadata: dict) -> dict:
    """Keep archive identifiers and digest separately from locally extracted IDs."""
    record = {
        key: metadata[key]
        for key in ("path", "identifier", "digest", "wasDerivedFrom")
        if key in metadata
    }
    # Preserve ambiguity, including repeated IDs and entries with no ID.
    # A malformed relation cannot supply evidence for that field.
    for key, kind in (
        ("wasAttributedTo", "Participant"),
        ("wasGeneratedBy", "Session"),
    ):
        items = metadata.get(key)
        if isinstance(items, list) and all(isinstance(item, dict) for item in items):
            record[key] = [
                dict(schemaKey=kind, identifier=item.get("identifier"))
                for item in items
                if item.get("schemaKey") == kind
            ]
    return record


def _read(response: requests.Response) -> Manifest:
    length = response.headers.get("Content-Length")
    if length is not None and int(length) > _MAX_BYTES:
        raise ValueError("Manifest too large")
    digest = sha256()

    def chunks() -> Iterator[bytes]:
        size = 0
        for chunk in response.iter_content(_CHUNK):
            size += len(chunk)
            if size > _MAX_BYTES:
                raise ValueError("Manifest too large")
            digest.update(chunk)
            yield chunk
        # Content-Length describes the encoded bytes if compression was used.
        if (
            length is not None
            and response.headers.get("Content-Encoding", "identity") == "identity"
        ):
            if size != int(length):
                raise ValueError("Unexpected manifest length")

    paths: set[str] = set()
    ids: set[str] = set()
    records = {}
    for asset in _assets(chunks()):
        path = asset.get("path")
        uid = asset.get("identifier")
        if (
            not isinstance(path, str)
            or path in paths
            or "\\" in path
            or "\0" in path
            or any(part in ("", ".", "..") for part in path.split("/"))
            or not isinstance(uid, str)
            or not uid.strip()
            or uid in ids
        ):
            raise ValueError("Invalid or duplicate manifest path or asset ID")
        paths.add(path)
        ids.add(uid)
        if path.startswith("sub-") and path.count("/") == 1 and path.endswith(".nwb"):
            records[path] = project(asset)
    return Manifest(records, digest.hexdigest(), etag=response.headers.get("ETag"))


def read_json(path: Path) -> dict:
    """Read a private inventory, rejecting incomplete and damaged records."""
    with path.open("rb") as fp:
        checksum = fp.readline(66)
        if os.fstat(fp.fileno()).st_size > _MAX_BYTES + len(checksum):
            raise ValueError("Inventory cache too large")
        data = fp.read()
    if checksum != sha256(data).hexdigest().encode() + b"\n":
        raise ValueError("Damaged inventory cache")
    try:
        saved = json.loads(data)
    except RecursionError as exc:
        raise ValueError("Invalid inventory cache") from exc
    if not isinstance(saved, dict):
        raise ValueError("Invalid inventory cache")
    return saved


def write_json(path: Path, payload: dict) -> None:
    """Atomically replace one private inventory and its checksum together."""
    if not isinstance(payload, dict):
        raise ValueError("Expected an inventory object")
    data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    if len(data) > _MAX_BYTES:
        raise ValueError("Inventory cache too large")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fp = NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(fp.name)
    try:
        with fp:
            fp.write(sha256(data).hexdigest().encode() + b"\n")
            fp.write(data)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _saved(path: Path, url: str) -> Manifest:
    saved = read_json(path)
    records = saved.get("records")
    revision = saved.get("revision")
    etag = saved.get("etag")
    if (
        saved.get("url") != url
        or not isinstance(records, dict)
        or any(
            not isinstance(md, dict) or md.get("path") != key
            for key, md in records.items()
        )
        or not isinstance(revision, str)
        or not re.fullmatch("[0-9a-f]{64}", revision)
        or (etag is not None and not isinstance(etag, str))
    ):
        raise ValueError("Invalid manifest cache")
    return Manifest(records, revision, True, etag)


def load_manifest(identifier: str, *, offline: bool = False) -> Manifest | None:
    """Return the available public snapshot or None if coverage is unknown.

    Only the public Dandiset ID is sent. A successful conditional refresh
    establishes that S3 still serves the saved object. It cannot establish
    whether the Archive has incorporated all recent draft edits.
    """
    if not re.fullmatch(DANDISET_ID_REGEX, identifier):
        return None
    url = f"https://dandiarchive.s3.amazonaws.com/dandisets/{identifier}/draft/assets.jsonld"
    path = cache_dir() / f"manifest-v1-{identifier}.json"
    policy = os.getenv("DANDI_CACHE", os.getenv("FSCACHER_CACHE"))
    previous = None
    try:
        if policy == "clear":
            path.unlink(missing_ok=True)
        elif policy != "ignore":
            previous = _saved(path, url)
    except (OSError, ValueError) as exc:
        lgr.debug("Cannot read cached manifest for %s: %s", identifier, exc)
    if offline:
        return previous
    headers = {}
    if previous and previous.etag:
        headers["If-None-Match"] = previous.etag
    try:
        with requests.Session() as session:
            # Do not send credentials from .netrc, follow redirects, or
            # include paths, subject patterns or the authenticated API session.
            session.trust_env = False
            with session.get(
                url,
                headers=headers,
                stream=True,
                allow_redirects=False,
                timeout=(3, 10),
            ) as response:
                if response.status_code == 304 and previous and previous.etag:
                    return replace(previous, cached=False)
                if response.status_code != 200 or "Content-Range" in response.headers:
                    raise ValueError(
                        f"Unexpected manifest response {response.status_code}"
                    )
                result = _read(response)
    except (OSError, ValueError, RecursionError) as exc:
        lgr.debug("Cannot refresh public manifest for %s: %s", identifier, exc)
        return previous
    if policy != "ignore":
        try:
            write_json(
                path,
                dict(
                    url=url,
                    etag=result.etag,
                    revision=result.revision,
                    records=result.records,
                ),
            )
        except (OSError, ValueError, RecursionError) as exc:
            lgr.debug("Cannot save public manifest for %s: %s", identifier, exc)
    return result
