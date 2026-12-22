"""Utilities for NWB files stored as Zarr (:file:`*.nwb.zarr` directories)

What only Zarr v2 needs is in `dandi._zarr_v2_utils`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from functools import wraps
import os.path as op
from pathlib import Path
from typing import Any, TypeGuard, TypeVar, cast

from fscacher import PersistentCache

from ._zarr_v2_utils import iter_zarr_v2_subgroups, zarr_v2_group_attrs
from .misctypes import Readable

F = TypeVar("F", bound=Callable[..., Any])


def is_nwb_zarr(path: str | Path | Readable) -> TypeGuard[str | Path]:
    """Whether ``path`` is an NWB file stored as Zarr, i.e. a local directory

    NWB files stored in HDF5 are regular files; those stored as Zarr
    (:file:`*.nwb.zarr`) are directories.
    """
    return not isinstance(path, Readable) and op.isdir(path)


def memoize_path_unless_dir(cache: PersistentCache) -> Callable[[F], F]:
    """Like ``cache.memoize_path``, but not memoizing calls on a directory (an
    NWB file stored as Zarr)

    fscacher fingerprints a directory by stat-ing every file below it, i.e.
    every chunk of every array of a Zarr, which takes longer than the calls it
    would spare.

    TODO: replace with fscacher's own handling of directories once a release
    with https://github.com/con/fscacher/pull/119 can be required.
    """

    def decorator(f: F) -> F:
        memoized = cache.memoize_path(f)

        @wraps(f)
        def wrapper(path: Any, *args: Any, **kwargs: Any) -> Any:
            if is_nwb_zarr(path):
                return f(path, *args, **kwargs)
            return memoized(path, *args, **kwargs)

        return cast(F, wrapper)

    return decorator


def zarr_group_attrs(dirpath: Path) -> dict[str, Any]:
    """The attributes of the Zarr group at ``dirpath``"""
    if (attrs := zarr_v2_group_attrs(dirpath)) is not None:
        return attrs
    # Avoid heavy import by importing within function:
    import zarr

    return dict(zarr.open_group(dirpath, mode="r").attrs)


def iter_zarr_subgroups(
    dirpath: Path, recursive: bool = False
) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Yield the path and attributes of each group in the Zarr group at
    ``dirpath`` (if there is such a directory), and of all groups below them
    if ``recursive``"""
    if not dirpath.is_dir():
        return
    if zarr_v2_group_attrs(dirpath) is not None:
        yield from iter_zarr_v2_subgroups(dirpath, recursive)
        return
    # Avoid heavy import by importing within function:
    import zarr

    members = zarr.open_group(dirpath, mode="r").members(
        max_depth=None if recursive else 0
    )
    for name, node in sorted(members, key=lambda member: member[0]):
        if isinstance(node, zarr.Group):
            yield dirpath / name, dict(node.attrs)
