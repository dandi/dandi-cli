from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import os.path
from pathlib import Path
import re
from stat import S_ISREG
import time
from typing import Any, NamedTuple

from dandischema import models

from .core import add_common_metadata, prepare_metadata
from .util import process_ndtypes
from .. import get_logger
from ..consts import metadata_all_fields
from ..files import bids, dandi_file, find_bids_dataset_description
from ..misctypes import DUMMY_DANDI_ETAG, Digest, LocalReadableFile, Readable
from ..pynwb_utils import (
    _get_pynwb_metadata,
    get_neurodata_types,
    get_nwb_version,
    ignore_benign_pynwb_warnings,
    metadata_cache,
    nwb_has_external_links,
)
from ..utils import find_parent_directory_containing

lgr = get_logger()


class _FileState(NamedTuple):
    device: int
    inode: int
    size: int
    modified: int
    changed: int


def _file_state(path: Path) -> _FileState | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    if not S_ISREG(st.st_mode):
        return None
    return _FileState(st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


# A seed applies only while populating a single entry through the ordinary
# memoized function. Its public signature and cache keys stay unchanged.
_seed: ContextVar[tuple[Path, _FileState, dict[str, Any]] | None] = ContextVar(
    "organized_nwb_metadata", default=None
)


class _OrganizeCache:
    """Transfer original metadata to unchanged recordings at their final paths."""

    def __init__(self) -> None:
        self.sources: dict[str, _FileState | None] = {}
        self.pending: list[tuple[Path, _FileState, dict[str, Any]]] = []

    def watch(self, paths: Iterable[str]) -> None:
        """Snapshot inputs before their metadata is read."""
        if os.getenv("DANDI_CACHE", os.getenv("FSCACHER_CACHE")) != "ignore":
            self.sources = {path: _file_state(Path(path)) for path in paths}

    @contextmanager
    def transfer(
        self, original: dict[str, Any], target: Path, *, copying: bool
    ) -> Iterator[None]:
        """Track a successful copy, same-filesystem move or hard link."""
        source = Path(original["path"])
        before = self.sources.get(original["path"])
        if not before or "bids_version" in original or _file_state(source) != before:
            yield
            return
        yield
        after = _file_state(target)
        if after is None or after.size != before.size:
            return
        if copying:
            # GNU cp may set a fresh destination mtime. Recheck the source,
            # including its change time, instead of relying on that timestamp.
            if _file_state(source) != before:
                return
        elif after != before._replace(changed=after.changed):
            # A rename or hard link can change ctime, but retains the inode.
            return
        self.pending.append((target, after, original))

    def prime(self) -> None:
        if not self.pending:
            return
        # fscacher skips files modified within 10 ms. Give a fresh batch a
        # single settling interval, then recheck each file inside the getter.
        now = time.time_ns()
        if any(0 <= now - state.modified < 10_000_000 for _, state, _ in self.pending):
            time.sleep(0.01)
        for target, state, original in self.pending:
            try:
                if find_bids_dataset_description(target):
                    continue
                token = _seed.set((target, state, original))
                try:
                    get_metadata(target)
                finally:
                    _seed.reset(token)
            except Exception as exc:
                lgr.debug("Cannot prime the metadata cache for %s: %s", target, exc)


@metadata_cache.memoize_path
def get_metadata(
    path: str | Path | Readable, digest: Digest | None = None
) -> dict[str, Any]:
    """
    Get "flatdata" from a .nwb file

    Parameters
    ----------
    path: str, Path, or Readable

    Returns
    -------
    dict
    """

    seed = _seed.get()
    if seed is not None and path == seed[0] and digest is None:
        target, state, original = seed
        if _file_state(target) != state:
            raise RuntimeError("Organized file changed before caching")
        # organize() adds the source path to the metadata it received.
        return {k: v for k, v in original.items() if k != "path"}

    # when we run in parallel, these annoying warnings appear
    ignore_benign_pynwb_warnings()

    if isinstance(path, Readable):
        r = path
    else:
        r = LocalReadableFile(os.path.abspath(path))

    meta: dict[str, Any] = {}

    if isinstance(r, LocalReadableFile):
        # Is the data BIDS (as defined by the presence of a BIDS dataset descriptor)
        bids_dataset_description = find_bids_dataset_description(r.filepath)
        if bids_dataset_description:
            dandiset_path = find_parent_directory_containing(
                "dandiset.yaml", r.filepath
            )
            df = dandi_file(
                r.filepath,
                dandiset_path,
                bids_dataset_description=bids_dataset_description,
            )
            assert isinstance(df, bids.BIDSAsset)
            if not digest:
                digest = DUMMY_DANDI_ETAG
            # Not `df.get_metadata()`, which for an NWB file would extract
            # its NWB metadata, i.e., call this function again
            path_metadata = df.get_bids_metadata(digest=digest)
            meta["bids_version"] = df.bids_dataset_description.bids_version
            # there might be a more elegant way to do this:
            if path_metadata.wasAttributedTo:
                attributed = path_metadata.wasAttributedTo[0]
                for key in metadata_all_fields:
                    try:
                        value = getattr(attributed, key)
                    except AttributeError:
                        pass
                    else:
                        meta[key] = value

    if r.get_filename().endswith((".NWB", ".nwb")):
        if nwb_has_external_links(r):
            raise NotImplementedError(
                f"NWB files with external links are not supported: {r}"
            )

        # First read out possibly available versions of specifications for NWB(:N)
        meta["nwb_version"] = get_nwb_version(r)

        # PyNWB might fail to load because of missing extensions.
        # There is a new initiative of establishing registry of such extensions.
        # Not yet sure if PyNWB is going to provide "native" support for needed
        # functionality: https://github.com/NeurodataWithoutBorders/pynwb/issues/1143
        # So meanwhile, hard-coded workaround for data types we care about
        ndtypes_registry = {
            "AIBS_ecephys": "allensdk.brain_observatory.ecephys.nwb",
            "ndx-labmetadata-abf": "ndx_dandi_icephys",
        }
        tried_imports = set()
        while True:
            try:
                meta.update(_get_pynwb_metadata(r))
                break
            except KeyError as exc:  # ATM there is
                lgr.debug("Failed to read %s: %s", r, exc)
                res = re.match(r"^['\"\\]+(\S+). not a namespace", str(exc))
                if not res:
                    raise
                ndtype = res.groups()[0]
                if ndtype not in ndtypes_registry:
                    raise ValueError(
                        "We do not know which extension provides %s. "
                        "Original exception was: %s. " % (ndtype, exc)
                    )
                import_mod = ndtypes_registry[ndtype]
                lgr.debug("Importing %r which should provide %r", import_mod, ndtype)
                if import_mod in tried_imports:
                    raise RuntimeError(
                        "We already tried importing %s to provide %s, but it seems it didn't help"
                        % (import_mod, ndtype)
                    )
                tried_imports.add(import_mod)
                __import__(import_mod)

        meta["nd_types"] = get_neurodata_types(r)
    if not meta:
        raise RuntimeError(
            f"Unable to get metadata from non-BIDS, non-NWB asset: `{path}`."
        )
    return meta


def nwb2asset(
    nwb_path: str | Path | Readable,
    digest: Digest | None = None,
    schema_version: str | None = None,
) -> models.BareAsset:
    if schema_version is not None:
        current_version = models.get_schema_version()
        if schema_version != current_version:
            raise ValueError(
                f"Unsupported schema version: {schema_version}; expected {current_version}"
            )
    start_time = datetime.now().astimezone()
    metadata = get_metadata(nwb_path)
    asset_md = prepare_metadata(metadata)
    process_ndtypes(asset_md, metadata["nd_types"])
    end_time = datetime.now().astimezone()
    add_common_metadata(asset_md, nwb_path, start_time, end_time, digest)
    asset_md.encodingFormat = "application/x-nwb"
    # This gets overwritten with a better value by the caller:
    if isinstance(nwb_path, Readable):
        asset_md.path = nwb_path.get_filename()
    else:
        asset_md.path = str(nwb_path)
    return asset_md
