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


def is_remote_zarr(path: object) -> TypeGuard[str]:
    """Whether ``path`` is the URL of a remote Zarr"""
    return isinstance(path, str) and "://" in path


def is_nwb_zarr(path: str | Path | Readable) -> TypeGuard[str | Path]:
    """Whether ``path`` is an NWB file stored as Zarr: a local directory, or
    the URL of a remote Zarr

    NWB files stored in HDF5 are regular files where they are local, and
    `Readable` objects where they are remote; those stored as Zarr
    (:file:`*.nwb.zarr`) are directories.
    """
    return not isinstance(path, Readable) and (is_remote_zarr(path) or op.isdir(path))


def memoize_path_unless_dir(cache: PersistentCache) -> Callable[[F], F]:
    """Like ``cache.memoize_path``, but not memoizing calls on a directory (an
    NWB file stored as Zarr) or on the URL of a remote one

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


def _zarr_root(root: str | Path) -> str | Path:
    """``root`` as zarr-python and `dandi._zarr_v2_utils` take it: a `Path`
    if it is a local directory, and a `str` if it is a URL"""
    return root if is_remote_zarr(root) else Path(root)


def zarr_group_attrs(root: str | Path) -> dict[str, Any]:
    """The attributes of the root group of the Zarr at ``root``, a local
    directory or a URL"""
    root = _zarr_root(root)
    if (attrs := zarr_v2_group_attrs(root)) is not None:
        return attrs
    # Avoid heavy import by importing within function:
    import zarr

    return dict(zarr.open_group(root, mode="r").attrs)


def iter_zarr_subgroups(
    root: str | Path, path: str = "", recursive: bool = False
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield the path, from ``path``, and attributes of each group in the
    group at ``path`` in the Zarr at ``root``, a local directory or a URL (if
    there is such a group), and of all groups below them if ``recursive``"""
    root = _zarr_root(root)
    if isinstance(root, Path) and not (root / path).is_dir():
        return
    if zarr_v2_group_attrs(root) is not None:
        yield from iter_zarr_v2_subgroups(root, path, recursive)
        return
    # Avoid heavy import by importing within function:
    import zarr

    group = zarr.open_group(root, mode="r")
    node = group.get(path) if path else group
    if isinstance(node, zarr.Group):
        members = node.members(max_depth=None if recursive else 0)
        for name, member in sorted(members, key=lambda member: member[0]):
            if isinstance(member, zarr.Group):
                yield name, dict(member.attrs)
