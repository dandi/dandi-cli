"""Reading the groups of NWB files stored as Zarr v2

zarr-python, with which those stored as Zarr v3 are read, rejects the arrays
of the Zarr v2 NWB files written by hdmf-zarr < 0.14.  So the attributes of
the groups of a Zarr v2 are read here from their JSON metadata.
"""

from __future__ import annotations

from collections.abc import Iterator
import json
from pathlib import Path
from typing import Any


def zarr_v2_group_attrs(dirpath: Path) -> dict[str, Any] | None:
    """The attributes of the Zarr v2 group at ``dirpath``, or `None` if there
    is no Zarr v2 group there"""
    if not (dirpath / ".zgroup").is_file():
        return None
    zattrs = dirpath / ".zattrs"
    return json.loads(zattrs.read_text(encoding="utf-8")) if zattrs.is_file() else {}


def iter_zarr_v2_subgroups(
    dirpath: Path, recursive: bool = False
) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Yield the path and attributes of each Zarr v2 group in the directory
    ``dirpath``, and of all groups below them if ``recursive``"""
    for p in sorted(dirpath.iterdir()):
        if p.is_dir() and (attrs := zarr_v2_group_attrs(p)) is not None:
            yield p, attrs
            if recursive:
                yield from iter_zarr_v2_subgroups(p, recursive=True)
