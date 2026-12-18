"""Upload assets to DANDI Archive.

This module handles uploading NWB files and other assets to DANDI Archive
instances. Features include:
- Validation of files before upload
- Progress tracking with resume capability
- Metadata extraction and assignment
- BIDS validation integration
- Concurrent uploads with thread pool
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import ExitStack
from enum import StrEnum
from functools import cache
import io
import os.path
from pathlib import Path, PurePosixPath
import re
import time
from time import sleep
from typing import Any, TypedDict, cast
from unittest.mock import patch

import click
from packaging.version import Version
from ruamel.yaml.error import YAMLError

from . import __version__, lgr
from .consts import (
    DANDISET_ID_REGEX,
    DOWNLOAD_SUFFIX,
    DRAFT,
    DandiInstance,
    SyncMode,
    dandiset_metadata_file,
)
from .dandiapi import DandiAPIClient, RemoteAsset
from .dandiset import AssetView, Dandiset
from .exceptions import NotFoundError, UploadError, UploadValidationError
from .files import (
    DandiFile,
    DandisetMetadataFile,
    GenericAsset,
    LocalAsset,
    LocalDirectoryAsset,
    LocalZarrEntry,
    NWBAsset,
    ZarrAsset,
)
from .misctypes import Digest
from .support import pyout as pyouts
from .support.identity import IdentityRules
from .support.inventory import project_evidence
from .support.pyout import naturalsize
from .support.upload import check_upload_inventory
from .utils import ensure_datetime, path_is_subpath, pluralize
from .validate._io import write_validation_jsonl
from .validate._types import Severity


def _partition_upload_assets(
    assets: AssetView, roots: Sequence[PurePosixPath], allow_any_path: bool
) -> tuple[list[LocalAsset], list[PurePosixPath]]:
    """Select uploads and collapse omitted paths using the existing discovery."""
    root_set = set(roots)
    # This pruning is required: under_paths() can otherwise let a nested root
    # narrow the selection when it is supplied alongside its parent.
    roots = [p for p in root_set if not any(a in root_set for a in p.parents)]
    selected = []
    omitted = []
    for asset in assets.under_paths(roots):
        if type(asset) is GenericAsset and not allow_any_path:
            omitted.append(PurePosixPath(asset.path))
        else:
            selected.append(asset)
    keep = {
        ancestor
        for asset in selected
        for ancestor in (PurePosixPath(asset.path), *PurePosixPath(asset.path).parents)
    }
    boundaries = set(roots) | {PurePosixPath(".")}
    collapsed = set()
    for path in omitted:
        candidate = path
        if path in boundaries:
            collapsed.add(path)
            continue
        for ancestor in path.parents:
            if ancestor in boundaries or ancestor in keep:
                break
            candidate = ancestor
        collapsed.add(candidate)
    return selected, sorted(collapsed)


def _check_zarr_directory(entry: LocalZarrEntry) -> None:
    """A Zarr store is one asset. Omitting a subtree would change the store."""
    if project_evidence(entry.filepath) is not None:
        raise UploadValidationError(
            f"Zarr store {entry.zarr_basepath} contains a nested Dandiset at "
            f"{entry.filepath}. Move the project outside the store before uploading."
        )


def _check_upload_paths(dfile: DandiFile) -> None:
    """Reject interrupted downloads and projects embedded in directory assets."""
    # Check the main file path
    if DOWNLOAD_SUFFIX in str(dfile.filepath):
        raise UploadError(
            f"Asset contains {DOWNLOAD_SUFFIX} path which indicates incomplete "
            f"download: {dfile.filepath}"
        )

    # For Zarr assets, check all internal paths
    if isinstance(dfile, ZarrAsset):
        for entry in dfile.iterfiles(check_directory=_check_zarr_directory):
            if DOWNLOAD_SUFFIX in str(entry):
                raise UploadError(
                    f"Zarr asset contains {DOWNLOAD_SUFFIX} path which indicates "
                    f"incomplete download: {entry}"
                )


class Uploaded(TypedDict):
    size: int
    errors: list[str]


class UploadExisting(StrEnum):
    ERROR = "error"
    SKIP = "skip"
    FORCE = "force"
    OVERWRITE = "overwrite"
    REFRESH = "refresh"


class UploadValidation(StrEnum):
    REQUIRE = "require"
    SKIP = "skip"
    IGNORE = "ignore"


class ZarrMode(StrEnum):
    FULL = "full"
    PATCH = "patch"


def _registered_dandiset(root: Path) -> tuple[Dandiset, str]:
    """Require a single destination in the project's own metadata."""
    metadata_file = root / dandiset_metadata_file
    try:
        dandiset = Dandiset(root)
    except (ValueError, OSError, YAMLError) as exc:
        raise UploadValidationError(
            f"Cannot read {metadata_file}. Register this project or restore "
            "its own dandiset.yaml before uploading."
        ) from exc
    md = dandiset.metadata
    if not isinstance(md, dict) or not isinstance(md.get("dandiset", {}), dict):
        raise UploadValidationError(f"Invalid Dandiset metadata in {metadata_file}.")

    # Older metadata can retain a nested identifier after an update. Do not
    # silently prefer it over a different top-level identifier.
    identifiers = set()
    prefixes = set()
    for record in (md, md.get("dandiset", {})):
        if "identifier" in record:
            raw = record["identifier"]
            match = isinstance(raw, str) and re.fullmatch(
                rf"(?:([^:\s]+):)?({DANDISET_ID_REGEX})", raw
            )
            if not match:
                raise UploadValidationError(f"Invalid identifier in {metadata_file}.")
            prefix, number = match.groups()
            if prefix:
                prefixes.add(prefix)
            identifiers.add(number)
    if not identifiers:
        raise UploadValidationError(
            f"No identifier in {metadata_file}. Register this project or "
            "restore its own dandiset.yaml before uploading."
        )
    if len(identifiers) != 1 or len(prefixes) > 1:
        raise UploadValidationError(
            f"Conflicting Dandiset identifiers in {metadata_file}. "
            "Check the registration and restore the correct identifier."
        )
    return dandiset, identifiers.pop()


def _upload_destination(
    paths: Sequence[str | Path] | None,
) -> tuple[Dandiset, str, list[Path]]:
    """Resolve every input before collapsing overlapping paths or authenticating."""

    @cache
    def owner(directory: Path) -> Path:
        try:
            if directory.is_symlink():
                raise UploadValidationError(
                    f"Cannot select an upload through the directory link {directory}. "
                    "Select the destination directory directly."
                )
            if project_evidence(directory) is not None:
                return directory
        except FileNotFoundError:
            # A user may name a missing directory to sync deleted files.
            pass
        except OSError as exc:
            raise UploadValidationError(
                f"Cannot determine which Dandiset contains {directory} ({exc})."
            ) from exc
        if directory.parent == directory:
            raise UploadValidationError(
                f"Found no {dandiset_metadata_file} for the upload. "
                "Select paths within a registered Dandiset."
            )
        return owner(directory.parent)

    resolve = cache(Path.resolve)
    selected = []
    roots = set()
    for item in paths or [Path.cwd()]:
        path = Path(item).absolute()
        # Check directory links before resolution can redirect the upload.
        # Preserve the leaf of a git-annex link as the logical asset path.
        directory = path if path.is_dir() else path.parent
        root = resolve(owner(directory))
        resolved = resolve(directory)
        if resolved != directory and owner(resolved) != root:
            raise UploadValidationError(
                f"Cannot determine which Dandiset contains {path}. "
                "Select a path directly within one Dandiset."
            )
        roots.add(root)
        selected.append(resolved if directory == path else resolved / path.name)
    if len(roots) != 1:
        names = ", ".join(map(str, sorted(roots)))
        raise UploadValidationError(
            f"Selected paths belong to different Dandisets ({names}). "
            "Upload each Dandiset separately."
        )
    (root,) = roots
    metadata_file = root / dandiset_metadata_file
    if metadata_file.is_symlink():
        try:
            target = metadata_file.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise UploadValidationError(
                f"Cannot follow {metadata_file}. Restore the project's own dandiset.yaml."
            ) from exc
        if not target.is_relative_to(root) or owner(target.parent) != root:
            raise UploadValidationError(
                f"{metadata_file} links outside this project. "
                "Restore its own registration metadata before uploading."
            )
    dandiset, identifier = _registered_dandiset(root)
    return dandiset, identifier, selected if paths else [root]


def upload(
    paths: Sequence[str | Path] | None = None,
    existing: UploadExisting = UploadExisting.REFRESH,
    validation: UploadValidation = UploadValidation.REQUIRE,
    dandi_instance: str | DandiInstance = "dandi",
    allow_any_path: bool = False,
    upload_dandiset_metadata: bool = False,
    devel_debug: bool = False,
    jobs: int | None = None,
    jobs_per_file: int | None = None,
    sync: bool | SyncMode | None = False,
    zarr_mode: ZarrMode = ZarrMode.FULL,
    validation_log_path: str | Path | None = None,
    identity_checks: IdentityRules = (),
) -> None:
    dandiset, ds_identifier, paths = _upload_destination(paths)
    roots = {PurePosixPath(p.relative_to(dandiset.path)) for p in paths}
    nested: set[PurePosixPath] = set()

    def exclude_project(directory: Path) -> bool:
        relative = PurePosixPath(directory.relative_to(dandiset.path))
        try:
            if project_evidence(directory) is None:
                return False
        except OSError as exc:
            raise UploadValidationError(
                f"Cannot check {directory} for a nested Dandiset ({exc})."
            ) from exc
        nested.add(relative)
        if any(p in roots for p in relative.parents):
            lgr.warning(
                "Skipping nested Dandiset %s for upload and sync. "
                "Upload it separately after registration.",
                directory,
            )
        return True

    # Keep the full AssetView alive for BIDS dataset descriptions. Exclude
    # nested projects before their files can become assets of this Dandiset.
    assets = dandiset.assets(allow_all=True, exclude_directory=exclude_project)
    selected, omitted_paths = _partition_upload_assets(
        assets, list(roots), allow_any_path
    )

    with ExitStack() as stack:
        # We need to use the client as a context manager in order to ensure the
        # session gets properly closed.  Otherwise, pytest sometimes complains
        # under obscure conditions.
        client = stack.enter_context(DandiAPIClient.for_dandi_instance(dandi_instance))
        client.check_schema_version()
        client.dandi_authenticate()

        if os.environ.get("DANDI_DEVEL_INSTRUMENT_REQUESTS_SUPERLEN"):
            from requests.utils import super_len

            def check_len(obj: io.IOBase, name: Any) -> None:
                first = True
                for i in range(10):
                    if first:
                        first = False
                    else:
                        lgr.debug("- Will sleep and then stat %r again", name)
                        sleep(1)
                    try:
                        st = os.stat(name)
                    except OSError as e:
                        lgr.debug(
                            "- Attempt to stat %r failed with %s: %s",
                            name,
                            type(e).__name__,
                            e,
                        )
                        stat_size = None
                    else:
                        lgr.debug("- stat(%r) = %r", name, st)
                        stat_size = st.st_size
                    try:
                        fileno = obj.fileno()
                    except Exception:
                        lgr.debug(
                            "- I/O object for %r has no fileno; cannot fstat", name
                        )
                        fstat_size = None
                    else:
                        try:
                            st = os.fstat(fileno)
                        except OSError as e:
                            lgr.debug(
                                "- Attempt to fstat %r failed with %s: %s",
                                name,
                                type(e).__name__,
                                e,
                            )
                            fstat_size = None
                        else:
                            lgr.debug("- fstat(%r) = %r", name, st)
                            fstat_size = st.st_size
                    if stat_size not in (None, 0):
                        raise RuntimeError(
                            f"requests.utils.super_len() reported size of 0 for"
                            f" {name!r}, but os.stat() reported size"
                            f" {stat_size} bytes {i + 1} tries later"
                        )
                    if fstat_size not in (None, 0):
                        raise RuntimeError(
                            f"requests.utils.super_len() reported size of 0 for"
                            f" {name!r}, but os.fstat() reported size"
                            f" {fstat_size} bytes {i + 1} tries later"
                        )
                lgr.debug(
                    "- Size of %r still appears to be 0 after 10 rounds of"
                    " stat'ing; returning size 0",
                    name,
                )

            def new_super_len(o: Any) -> int:
                try:
                    n = super_len(o)
                except Exception:
                    lgr.debug(
                        "requests.utils.super_len() failed on %r:", o, exc_info=True
                    )
                    raise
                else:
                    lgr.debug("requests.utils.super_len() reported %d for %r", n, o)
                    if (
                        n == 0
                        and isinstance(o, io.IOBase)
                        and (name := getattr(o, "name", None)) not in (None, "")
                    ):
                        lgr.debug(
                            "- Size of 0 is suspicious; double-checking that NFS isn't lying"
                        )
                        check_len(o, name)
                    return cast(int, n)

            stack.enter_context(patch("requests.models.super_len", new_super_len))

        remote_dandiset = client.get_dandiset(ds_identifier, DRAFT)

        # Avoid heavy import by importing within function:
        from .pynwb_utils import ignore_benign_pynwb_warnings

        ignore_benign_pynwb_warnings()  # so validate doesn't whine

        # Check all selected subject folders before even the Dandiset metadata
        # can be written. Reuse exact matches and digests in the workers.
        prior_digests: dict[str, Digest] = {}

        def will_replace(asset: NWBAsset, prior: RemoteAsset) -> bool:
            if existing in (UploadExisting.SKIP, UploadExisting.ERROR):
                return False
            if existing is UploadExisting.FORCE:
                return True
            etag = prior_digests[asset.path] = asset.get_digest()
            replace, _ = check_replace_asset(asset, prior, existing, etag)
            return replace

        checked = check_upload_inventory(
            remote_dandiset, selected, identity_checks, will_replace
        )

        dandi_files: list[DandiFile] = []
        # Build the list step by step so as not to confuse mypy
        dandi_files.append(dandiset.metadata_file())
        dandi_files.extend(selected)
        lgr.info(f"Found {len(dandi_files)} files to consider")

        # We will keep a shared set of "being processed" paths so
        # we could limit the number of them until
        #   https://github.com/pyout/pyout/issues/87
        # properly addressed
        process_paths: set[str] = set()

        uploaded_paths: dict[str, Uploaded] = defaultdict(
            lambda: {"size": 0, "errors": []}
        )

        upload_err: Exception | None = None
        validate_ok = True

        # TODO: we might want to always yield a full record so no field is not
        # provided to pyout to cause it to halt
        def process_path(dfile: DandiFile) -> Iterator[dict]:
            """

            Parameters
            ----------
            dfile: DandiFile

            Yields
            ------
            dict
              Records for pyout
            """
            nonlocal upload_err, validate_ok
            strpath = str(dfile.filepath)
            try:
                if not isinstance(dfile, LocalDirectoryAsset):
                    try:
                        yield {"size": dfile.size}
                    except FileNotFoundError:
                        raise UploadError(
                            f"File not found: {strpath}. "
                            "Verify the file exists and the path is correct."
                        )
                    except Exception as exc:
                        # without limiting [:50] it might cause some pyout indigestion
                        raise UploadError(str(exc)[:50])

                _check_upload_paths(dfile)

                #
                # Validate first, so we do not bother server at all if not kosher
                #
                # TODO: enable back validation of dandiset.yaml
                if (
                    isinstance(dfile, LocalAsset)
                    and validation != UploadValidation.SKIP
                ):
                    yield {"status": "pre-validating"}
                    validation_statuses = dfile.get_validation_errors()
                    if validation_log_path is not None and validation_statuses:
                        write_validation_jsonl(
                            validation_statuses, validation_log_path, append=True
                        )
                    validation_errors = [
                        s
                        for s in validation_statuses
                        if s.severity is not None and s.severity >= Severity.ERROR
                    ]
                    yield {"errors": len(validation_errors)}
                    # TODO: split for dandi, pynwb errors
                    if validation_errors:
                        if validation is UploadValidation.REQUIRE:
                            lgr.warning(
                                "%r had %d validation errors preventing its upload:",
                                strpath,
                                len(validation_errors),
                            )
                            for i, e in enumerate(validation_errors, start=1):
                                lgr.warning(" Error %d: %s", i, e)
                            validate_ok = False
                            raise UploadValidationError(
                                "File failed validation. "
                                "Check log or run "
                                f"'dandi validate {strpath}' to see detailed validation errors."
                            )
                    else:
                        yield {"status": "validated"}
                else:
                    # yielding empty causes pyout to get stuck or crash
                    # https://github.com/pyout/pyout/issues/91
                    # yield {"errors": '',}
                    pass

                #
                # Special handling for dandiset.yaml
                # Yarik hates it but that is life for now. TODO
                #
                if isinstance(dfile, DandisetMetadataFile):
                    # TODO This is a temporary measure to avoid breaking web UI
                    # dandiset metadata schema assumptions.  All edits should happen
                    # online.
                    if upload_dandiset_metadata:
                        yield {"status": "updating metadata"}
                        assert dandiset is not None
                        assert dandiset.metadata is not None
                        remote_dandiset.set_raw_metadata(dandiset.metadata)
                        yield {"status": "updated metadata"}
                    else:
                        yield skip_file("should be edited online")
                    return
                assert isinstance(dfile, LocalAsset)

                #
                # Compute checksums
                #
                file_etag: Digest | None
                if isinstance(dfile, ZarrAsset):
                    file_etag = None
                else:
                    yield {"status": "digesting"}
                    try:
                        if dfile.path in checked:
                            checked[dfile.path].verify(dfile.filepath)
                        file_etag = prior_digests.get(dfile.path) or dfile.get_digest()
                    except Exception as exc:
                        raise UploadError(
                            f"Failed to compute digest: {exc}. "
                            "Verify the file is readable and not corrupted."
                        )

                if dfile.path in checked:
                    extant = checked[dfile.path].prior
                else:
                    try:
                        extant = remote_dandiset.get_asset_by_path(dfile.path)
                    except NotFoundError:
                        extant = None
                if extant is not None:
                    replace, out = check_replace_asset(
                        local_asset=dfile,
                        remote_asset=extant,
                        existing=existing,
                        local_etag=file_etag,
                    )
                    yield out
                    if not replace:
                        return

                #
                # Extract metadata - delayed since takes time, but is done before
                # actual upload, so we could skip if this fails
                #
                # Extract metadata before actual upload and skip if fails
                # TODO: allow for for non-nwb files to skip this step
                # ad-hoc for dandiset.yaml for now
                yield {"status": "extracting metadata"}
                try:
                    metadata = dfile.get_metadata(
                        digest=file_etag, ignore_errors=allow_any_path
                    ).model_dump(mode="json", exclude_none=True)
                except Exception as e:
                    raise UploadError(
                        f"Failed to extract metadata: {e}. "
                        "Verify the file format is correct and supported."
                    )

                #
                # Upload file
                #
                yield {"status": "uploading"}
                validating = False
                # For Zarr, the "skip this asset?" decision requires walking
                # the tree to diff local vs remote, which only iter_upload
                # can do (check_replace_asset can't decide upfront).
                # iter_upload signals "actually skip" by finishing with
                # status="skipped"; when that happens, suppress the outer
                # "done" yield so pyout's final row shows STATUS=skipped.
                # See #1893.
                last_status: str | None = None
                upload_kwargs: dict = {}
                if isinstance(dfile, ZarrAsset):
                    upload_kwargs["zarr_mode"] = zarr_mode
                if dfile.path in checked:
                    checked[dfile.path].verify(dfile.filepath)
                for r in dfile.iter_upload(
                    remote_dandiset,
                    metadata,
                    jobs=jobs_per_file,
                    replacing=extant,
                    **upload_kwargs,
                ):
                    r.pop("asset", None)  # to keep pyout from choking
                    last_status = r.get("status", last_status)
                    if r["status"] == "uploading":
                        uploaded_paths[strpath]["size"] = r.pop("current")
                        yield r
                    elif r["status"] == "post-validating":
                        # Only yield the first "post-validating" status
                        if not validating:
                            yield r
                            validating = True
                    else:
                        yield r
                if last_status != "skipped":
                    yield {"status": "done"}

            except Exception as exc:
                if upload_err is None:
                    upload_err = exc
                if devel_debug:
                    raise
                lgr.exception("Error uploading %s:", strpath)
                # Custom formatting for some exceptions we know to extract
                # user-meaningful message
                message = str(exc)
                uploaded_paths[strpath]["errors"].append(message)
                yield error_file(message)
            finally:
                process_paths.remove(strpath)

        # We will again use pyout to provide a neat table summarizing our progress
        # with upload etc

        # for the upload speeds we need to provide a custom  aggregate
        t0 = time.time()

        def upload_agg(*ignored: Any) -> str:
            dt = time.time() - t0
            # to help avoiding dict length changes during upload
            # might be not a proper solution
            # see https://github.com/dandi/dandi-cli/issues/502 for more info
            uploaded_recs = list(uploaded_paths.values())
            total = sum(v["size"] for v in uploaded_recs)
            if not total:
                return ""
            speed = total / dt if dt else 0
            return "%s/s" % naturalsize(speed)

        pyout_style = pyouts.get_style(hide_if_missing=False)
        pyout_style["progress"]["aggregate"] = upload_agg

        rec_fields = ["path", "size", "errors", "progress", "status", "message"]
        out = pyouts.LogSafeTabular(
            style=pyout_style, columns=rec_fields, max_workers=jobs or 5
        )

        def report_validation_failure() -> None:
            if not validate_ok:
                msg = "One or more assets failed validation."
                if validation_log_path is not None:
                    msg += (
                        f" Use `dandi validate --load {validation_log_path}`"
                        " to review the saved results."
                    )
                lgr.warning(msg)

        def report_omitted_paths() -> None:
            if not omitted_paths:
                return

            relpaths = [path.as_posix() for path in omitted_paths]
            lgr.warning(
                "%s not uploaded (not recognized as DANDI assets): %s. "
                "Review the paths or use --allow-any-path if intentional.",
                pluralize(len(relpaths), "path"),
                ", ".join(relpaths[:10]) + (", ..." if len(relpaths) > 10 else ""),
            )
            lgr.debug("Complete list of paths not uploaded: %s", ", ".join(relpaths))

        with ExitStack() as warning_stack, out:
            warning_stack.callback(report_validation_failure)
            warning_stack.callback(report_omitted_paths)
            for dfile in dandi_files:
                while len(process_paths) >= 10:
                    lgr.log(2, "Sleep waiting for some paths to finish processing")
                    time.sleep(0.5)

                process_paths.add(str(dfile.filepath))

                rec: dict[Any, Any]
                if isinstance(dfile, DandisetMetadataFile):
                    rec = {"path": dandiset_metadata_file}
                else:
                    assert isinstance(dfile, LocalAsset)
                    rec = {"path": dfile.path}

                try:
                    if devel_debug:
                        # DEBUG: do serially
                        for v in process_path(dfile):
                            print(str(v), flush=True)
                    else:
                        rec[tuple(rec_fields[1:])] = process_path(dfile)
                except ValueError as exc:
                    rec.update(error_file(exc))
                out(rec)
        if upload_err is not None:
            try:
                import etelemetry

                latest_version = etelemetry.get_project("dandi/dandi-cli")["version"]
            except Exception:
                pass
            else:
                if Version(latest_version) > Version(__version__):
                    lgr.warning(
                        "Upload failed, and you are not using the latest"
                        " version of dandi.  We suggest upgrading dandi to v%s"
                        " and trying again.",
                        latest_version,
                    )
            raise upload_err

        if sync:

            @cache
            def protected(directory: PurePosixPath) -> bool:
                # Discovery skips hidden folders and directory links. Check
                # deletion candidates there too, before following any links.
                if directory == PurePosixPath("."):
                    return False
                if directory in nested or protected(directory.parent):
                    return True
                local = dandiset.path_obj / directory
                return local.is_symlink() or (
                    local.is_dir() and project_evidence(local) is not None
                )

            # Normalize legacy bool True to SyncMode.ASK
            if sync is True:
                sync = SyncMode.ASK
            relpaths: list[str] = []
            for p in paths:
                rp = os.path.relpath(p, dandiset.path)
                relpaths.append("" if rp == "." else rp)
            path_prefix = os.path.commonprefix(relpaths)
            to_delete = []
            for asset in remote_dandiset.get_assets_with_path_prefix(path_prefix):
                if not any(p == "" or path_is_subpath(asset.path, p) for p in relpaths):
                    continue
                remote_path = PurePosixPath(asset.path)
                if remote_path.is_absolute() or ".." in remote_path.parts:
                    raise UploadValidationError(
                        f"Invalid draft asset path {asset.path!r}."
                    )
                if remote_path in nested or protected(remote_path.parent):
                    continue
                if not os.path.lexists(dandiset.path_obj / remote_path):
                    to_delete.append(asset)
            if to_delete and (
                sync is SyncMode.DO
                or click.confirm(
                    f"Delete {pluralize(len(to_delete), 'asset')} on server?"
                )
            ):
                # Assets that have already disappeared from the server need no
                # deletion, so skip them rather than failing
                result = remote_dandiset.delete_assets(to_delete, skip_missing=True)
                lgr.info(
                    "Deleted %s on server", pluralize(len(result.deleted), "asset")
                )
                if result.absent:
                    lgr.info(
                        "Skipped %s already absent from server",
                        pluralize(len(result.absent), "asset"),
                    )


def check_replace_asset(
    local_asset: LocalAsset,
    remote_asset: RemoteAsset,
    existing: UploadExisting,
    local_etag: Digest | None,
) -> tuple[bool, dict[str, str]]:
    # Returns a (replace asset, message to yield) tuple
    if isinstance(local_asset, ZarrAsset):
        # For Zarr, the actual add/modify/delete breakdown is only known after
        # iter_upload walks the tree; it will refine this message (or downgrade
        # STATUS to "skipped") once the diff is computed.  See #1893.
        return (True, {"message": "exists - checking"})
    assert local_etag is not None
    metadata = remote_asset.get_raw_metadata()
    local_mtime = local_asset.modified
    remote_mtime_str = metadata.get("blobDateModified")
    # TODO: Should this error if the digest is missing?
    remote_etag = metadata.get("digest", {}).get(local_etag.algorithm.value)
    if remote_mtime_str is not None:
        remote_mtime = ensure_datetime(remote_mtime_str)
        remote_file_status = (
            "same"
            if remote_etag == local_etag.value and remote_mtime == local_mtime
            else (
                "newer"
                if remote_mtime > local_mtime
                else ("older" if remote_mtime < local_mtime else "diff")
            )
        )
    else:
        remote_mtime = None
        remote_file_status = "no mtime"
    exists_msg = f"exists ({remote_file_status})"
    if existing is UploadExisting.ERROR:
        # as promised -- not gentle at all!
        raise FileExistsError(exists_msg)
    if existing is UploadExisting.SKIP:
        return (False, skip_file(exists_msg))
    # Logic below only for overwrite and reupload
    if existing is UploadExisting.OVERWRITE:
        if remote_etag == local_etag.value:
            return (False, skip_file(exists_msg))
    elif existing is UploadExisting.REFRESH:
        if remote_etag == local_etag.value:
            return (False, skip_file("file exists"))
        elif remote_mtime is not None and remote_mtime >= local_mtime:
            return (False, skip_file(exists_msg))
    elif existing is UploadExisting.FORCE:
        pass
    else:
        raise AssertionError(f"Unhandled UploadExisting member: {existing!r}")
    return (True, {"message": f"{exists_msg} - reuploading"})


def skip_file(msg: Any) -> dict[str, str]:
    return {"status": "skipped", "message": str(msg)}


def error_file(msg: Any) -> dict[str, str]:
    return {"status": "ERROR", "message": str(msg)}
