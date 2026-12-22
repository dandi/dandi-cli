"""Reading the metadata of the groups of a Zarr in a local directory"""

from __future__ import annotations

from collections.abc import Iterator
import json
from pathlib import Path
from typing import Any


def zarr_group_attrs(dirpath: Path) -> dict[str, Any] | None:
    """The attributes of the Zarr (v2 or v3) group at ``dirpath``, or `None` if
    there is no group there

    They are read from the JSON metadata of the group, which needs neither a
    full read with pynwb nor zarr-python, which rejects the arrays of Zarr v2
    NWB files written by hdmf-zarr < 0.14.
    """
    if (zarr_json := dirpath / "zarr.json").is_file():
        metadata = json.loads(zarr_json.read_text(encoding="utf-8"))
        if metadata.get("node_type") != "group":
            return None
        return metadata.get("attributes") or {}
    if (dirpath / ".zgroup").is_file():
        zattrs = dirpath / ".zattrs"
        return (
            json.loads(zattrs.read_text(encoding="utf-8")) if zattrs.is_file() else {}
        )
    return None


def iter_zarr_subgroups(
    dirpath: Path, recursive: bool = False
) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Yield the path and attributes of each Zarr group in the directory
    ``dirpath`` (if there is one), and of all groups below them if
    ``recursive``"""
    if not dirpath.is_dir():
        return
    for p in sorted(dirpath.iterdir()):
        if p.is_dir() and (attrs := zarr_group_attrs(p)) is not None:
            yield p, attrs
            if recursive:
                yield from iter_zarr_subgroups(p, recursive=True)
