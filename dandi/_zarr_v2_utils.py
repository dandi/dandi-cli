"""Reading the groups of NWB files stored as Zarr v2

zarr-python, with which those stored as Zarr v3 are read, rejects the arrays
of the Zarr v2 NWB files written by hdmf-zarr < 0.14.  So the attributes of
the groups of a Zarr v2 are read here from their JSON metadata.

A Zarr is given by its root, a local directory (a `Path`) or the URL of a
remote one (a `str`), and a group in it by its path from there.  A remote
directory cannot be listed, so the groups of a remote Zarr are those of its
consolidated metadata (:file:`.zmetadata`), which hdmf-zarr writes by default.
"""

from __future__ import annotations

from collections.abc import Iterator
import json
from pathlib import Path, PurePosixPath
from typing import Any

import requests


def _consolidated_groups(url: str) -> dict[str, dict[str, Any]]:
    """The attributes of each group, by its path, of the Zarr v2 at ``url``;
    none if there is no Zarr v2 with consolidated metadata there"""
    r = requests.get(f"{url.rstrip('/')}/.zmetadata")
    # S3 answers 403 for a missing file in a bucket which cannot be listed
    if r.status_code in (403, 404):
        return {}
    r.raise_for_status()
    metadata = r.json()["metadata"]
    return {
        key.removesuffix(".zgroup").rstrip("/"): metadata.get(
            f"{key.removesuffix('.zgroup')}.zattrs", {}
        )
        for key in metadata
        if PurePosixPath(key).name == ".zgroup"
    }


def zarr_v2_group_attrs(root: Path | str, path: str = "") -> dict[str, Any] | None:
    """The attributes of the Zarr v2 group at ``path`` in the Zarr at
    ``root``, or `None` if there is no Zarr v2 group there"""
    if isinstance(root, str):
        return _consolidated_groups(root).get(path)
    dirpath = root / path
    if not (dirpath / ".zgroup").is_file():
        return None
    zattrs = dirpath / ".zattrs"
    return json.loads(zattrs.read_text(encoding="utf-8")) if zattrs.is_file() else {}


def iter_zarr_v2_subgroups(
    root: Path | str, path: str = "", recursive: bool = False
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield the path, from ``path``, and attributes of each Zarr v2 group in
    the group at ``path`` in the Zarr at ``root``, and of all groups below
    them if ``recursive``"""
    parent = PurePosixPath(path)
    if isinstance(root, str):
        for name, attrs in sorted(_consolidated_groups(root).items()):
            group = PurePosixPath(name)
            if name and (
                group.parent == parent or (recursive and parent in group.parents)
            ):
                yield group.relative_to(parent).as_posix(), attrs
        return
    for child in sorted((root / path).iterdir()):
        name = (parent / child.name).as_posix()
        if child.is_dir() and (found := zarr_v2_group_attrs(root, name)) is not None:
            yield child.name, found
            if recursive:
                for below, below_attrs in iter_zarr_v2_subgroups(root, name, True):
                    yield f"{child.name}/{below}", below_attrs
