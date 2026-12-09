"""
BIDS schemas requested for the validation of BIDS datasets

A BIDS schema requested (with the ``--bids-schema`` option of ``dandi validate``,
or in the :envvar:`BIDS_SCHEMA` environment variable) is fetched, cached, and
given to both bids-validator-deno and bidsschematools, so that they validate
against the same schema.

.. versionadded:: 0.86.0
"""

from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import re
from threading import Lock
from urllib.parse import urlparse
from urllib.request import url2pathname

import platformdirs
import requests

from .. import get_logger
from ..exceptions import BIDSSchemaUnavailableError

lgr = get_logger()

#: The environment variable from which the BIDS schema is taken when none is
#: requested explicitly; bids-validator-deno reads it too.
BIDS_SCHEMA_ENV = "BIDS_SCHEMA"

#: Seconds to wait for a response when fetching a BIDS schema
TIMEOUT = 60

# The tags that bids-validator-deno maps to the schema of a version of the BIDS
# specification (see loadSchema() in its src/setup/loadSchema.ts).  The schema of a
# release does not change, so a cached copy is not checked for a newer one.
_RELEASE_TAG = re.compile(r"v\d+\.\d+\.\d+")
_TAG_URL = "https://bids-specification.readthedocs.io/en/{}/schema.json"

# Keys that a BIDS schema has, and that the validators use
_SCHEMA_KEYS = ("schema_version", "objects", "rules")

# The local copy of each BIDS schema requested in this process, or why it could
# not be obtained, so that each is fetched (or found missing) only once
_obtained: dict[str, Path | str] = {}
_lock = Lock()


def get_bids_schema_path(bids_schema: str | None = None) -> Path | None:
    """
    Return the path to a local copy of the BIDS schema requested by
    ``bids_schema``, or, if that is `None` or empty, by the :envvar:`BIDS_SCHEMA`
    environment variable

    The schema is requested as a tag of a BIDS release (e.g., ``"v1.10.0"``),
    ``"stable"``, ``"latest"`` (the schema of that version of the BIDS
    specification, as bids-validator-deno takes these tags), or the URL of a JSON
    schema.  A ``file:`` URL is used in place; any other is fetched and cached
    in the user's cache directory.  Unless the schema is requested by the tag of
    a BIDS release, a cached copy is checked for a newer version (an
    ETag/Last-Modified revalidation); if that check fails (e.g., offline), the
    cached copy is used.  What a schema request comes to, a failure included,
    is remembered for the rest of the process.

    Returns
    -------
    Path | None
        The path to the schema's JSON file, or `None` if no schema is requested,
        i.e., the validators are to use the schemas they are bundled with

    Raises
    ------
    BIDSSchemaUnavailableError
        If the requested schema cannot be obtained, or is not a BIDS schema
    """
    spec = bids_schema or os.environ.get(BIDS_SCHEMA_ENV) or None
    if spec is None:
        return None
    with _lock:
        if spec not in _obtained:
            try:
                _obtained[spec] = _obtain(spec)
            except BIDSSchemaUnavailableError as e:
                _obtained[spec] = str(e)
        obtained = _obtained[spec]
    if isinstance(obtained, str):
        raise BIDSSchemaUnavailableError(obtained)
    return obtained


def _obtain(spec: str) -> Path:
    url = _TAG_URL.format(spec) if _is_tag(spec) else spec
    parsed = urlparse(url)
    if parsed.scheme == "file":
        if parsed.netloc not in ("", "localhost"):
            raise BIDSSchemaUnavailableError(
                f"BIDS schema {spec!r} names a host ({parsed.netloc!r}); a local "
                f"file is given as file:///<absolute path>"
            )
        # Absolute, as it is given to bids-validator-deno as a URL
        path = Path(url2pathname(parsed.path)).resolve()
        try:
            content = path.read_bytes()
        except OSError as e:
            raise BIDSSchemaUnavailableError(
                f"Cannot read BIDS schema {spec!r}: {e}"
            ) from e
        _check_schema(content, spec)
        return path
    if parsed.scheme in ("http", "https"):
        return _fetch(url, spec, revalidate=not _RELEASE_TAG.fullmatch(spec))
    raise BIDSSchemaUnavailableError(
        f"BIDS schema {spec!r} is neither a tag (e.g., 'v1.10.0', 'stable', "
        f"'latest') nor a URL (a local file is given as a file: URL)"
    )


def _is_tag(spec: str) -> bool:
    return spec in ("stable", "latest") or bool(_RELEASE_TAG.fullmatch(spec))


def _fetch(url: str, spec: str, revalidate: bool) -> Path:
    """
    Return the cached copy of the BIDS schema at ``url``, fetching it first if
    there is none or, if ``revalidate`` is true, if there is a newer one
    """
    cache_dir = _cache_dir()
    key = sha256(url.encode()).hexdigest()
    path = cache_dir / f"{key}.json"
    meta_path = cache_dir / f"{key}.meta.json"
    if path.exists() and not revalidate:
        return path
    headers = {}
    if path.exists():
        try:
            meta = json.loads(meta_path.read_text())
        except (OSError, ValueError):
            meta = {}
        if etag := meta.get("etag"):
            headers["If-None-Match"] = etag
        if last_modified := meta.get("last_modified"):
            headers["If-Modified-Since"] = last_modified
    try:
        r = requests.get(url, headers=headers, timeout=TIMEOUT)
        r.raise_for_status()
        if r.status_code != 304:
            _check_schema(r.content, spec)
    except (requests.RequestException, BIDSSchemaUnavailableError) as e:
        if path.exists():
            lgr.warning(
                "Cannot check %s for a newer BIDS schema (%s); using the copy cached "
                "at %s",
                url,
                e,
                path,
            )
            return path
        if isinstance(e, BIDSSchemaUnavailableError):
            raise
        src = "" if url == spec else f" from {url}"
        raise BIDSSchemaUnavailableError(
            f"Cannot fetch BIDS schema {spec!r}{src}: {e}"
        ) from e
    if r.status_code == 304:
        lgr.debug("BIDS schema at %s is unchanged; using %s", url, path)
        return path
    cache_dir.mkdir(parents=True, exist_ok=True)
    _write_atomically(path, r.content)
    meta = {
        "url": url,
        "etag": r.headers.get("ETag"),
        "last_modified": r.headers.get("Last-Modified"),
    }
    _write_atomically(meta_path, json.dumps(meta).encode())
    lgr.debug("Fetched BIDS schema from %s to %s", url, path)
    return path


def _cache_dir() -> Path:
    # TODO: use a shared helper for cached copies of remote files, once there is
    #  one; see https://github.com/dandi/dandi-schema/issues/448
    return Path(platformdirs.user_cache_dir("dandi-cli", "dandi")) / "bids-schemas"


def _check_schema(content: bytes, spec: str) -> None:
    try:
        schema = json.loads(content)
    except ValueError as e:
        raise BIDSSchemaUnavailableError(
            f"BIDS schema {spec!r} is not valid JSON: {e}"
        ) from e
    if not isinstance(schema, dict):
        raise BIDSSchemaUnavailableError(
            f"BIDS schema {spec!r} is not a BIDS schema: not a JSON object"
        )
    if missing := [k for k in _SCHEMA_KEYS if k not in schema]:
        raise BIDSSchemaUnavailableError(
            f"BIDS schema {spec!r} is not a BIDS schema: it has no "
            + ", ".join(map(repr, missing))
        )


def _write_atomically(path: Path, content: bytes) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(content)
    os.replace(tmp, path)
