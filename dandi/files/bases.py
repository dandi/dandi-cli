from __future__ import annotations

from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from functools import cache
import os
from pathlib import Path
import re
from threading import Lock
import traceback
from typing import IO, Any, Generic, cast
from xml.etree.ElementTree import fromstring

import dandischema
from dandischema.consts import DANDI_SCHEMA_VERSION
from dandischema.digests.dandietag import DandiETag
from dandischema.models import BareAsset, CommonModel
from dandischema.models import Dandiset as DandisetMeta
from dandischema.models import StandardsType, get_schema_version, nwb_standard
from packaging.version import Version
from pydantic import ValidationError
from pydantic_core import ErrorDetails
import requests

import dandi
from dandi.dandiapi import (
    RemoteAsset,
    RemoteDandiset,
    RESTFullAPIClient,
    set_asset_schema_key,
)
from dandi.metadata.core import get_default_metadata
from dandi.misctypes import DUMMY_DANDI_ETAG, Digest, LocalReadableFile, P, Readable
from dandi.support.annex_stream import annex_fingerprint
from dandi.utils import post_upload_size_check, pre_upload_size_check, yaml_load
from dandi.validate._types import (
    ORIGIN_INTERNAL_DANDI,
    ORIGIN_VALIDATION_DANDI,
    MissingFileContent,
    Origin,
    OriginType,
    Scope,
    Severity,
    Standard,
    ValidationResult,
    Validator,
)

# True when the installed dandischema exposes the per-asset dataStandard field
# and related StandardsType enhancements (version, extensions) and
# hed_standard.  All of these ship together in DANDI schema 0.8.1, expected to
# be released in dandischema 0.15.0.
# TODO: remove this guard (and all branches that check it) once the minimum
# required dandischema version is >= 0.15.0.
_SCHEMA_BAREASSET_HAS_DATASTANDARD = "dataStandard" in BareAsset.model_fields
if not _SCHEMA_BAREASSET_HAS_DATASTANDARD and Version(
    dandischema.__version__
) >= Version("0.15.0"):
    raise RuntimeError(
        f"dandischema {dandischema.__version__} should have "
        f"'dataStandard' field on BareAsset"
    )

try:
    from dandischema.models import hed_standard  # type: ignore[attr-defined]
except ImportError:
    # TODO: import together with the above once min dandischema >= 0.15.0
    hed_standard = {}  # type: ignore[no-redef]

lgr = dandi.get_logger()


def _add_data_standard(metadata: BareAsset, standard: StandardsType) -> None:
    """Add ``standard`` to ``metadata.dataStandard`` unless already listed

    A no-op if the installed dandischema has no per-asset ``dataStandard``.
    """
    if not _SCHEMA_BAREASSET_HAS_DATASTANDARD:
        return
    # TODO: use metadata.dataStandard directly once min dandischema >= 0.15.0
    cur = getattr(metadata, "dataStandard", None)
    if cur is None:
        setattr(metadata, "dataStandard", [standard])
    elif standard not in cur:
        cur.append(standard)


def _get_nwb_data_standard(filepath: str | Path) -> StandardsType:
    """NWB ``StandardsType`` with the version and extensions (e.g. ``ndx-*``)
    used by the NWB file, as far as they could be determined"""
    # Avoid heavy import by importing within function:
    from dandi.pynwb_utils import get_nwb_extensions, get_nwb_version

    kwargs: dict[str, Any] = dict(nwb_standard)
    try:
        if version := get_nwb_version(filepath):
            kwargs["version"] = version
        if extensions := get_nwb_extensions(filepath):
            kwargs["extensions"] = [
                StandardsType(name=name, version=ver)  # type: ignore[call-arg]
                for name, ver in sorted(extensions.items())
            ]
    except Exception:
        lgr.debug(
            "Failed to extract NWB version or extensions from %s",
            filepath,
            exc_info=True,
        )
    return StandardsType(**kwargs)


def _get_hed_data_standard(hed_version: Any) -> StandardsType:
    """HED ``StandardsType`` for the declared HED schema version(s)

    ``hed_version`` (``HEDVersion`` of BIDS :file:`dataset_description.json`,
    or the versions declared by the ndx-hed NWB extension) is a string or a
    list of strings, each either ``[prefix:]version`` for the HED standard
    schema or
    ``[prefix:]library_version`` for a library schema (e.g. ``"8.2.0"``,
    ``"sc:score_1.0.0"``, ``"lang_1.1.0"``).  Library schemas are recorded as
    ``extensions``.  The dataset-specific namespace prefix is ignored.
    """
    kwargs: dict[str, Any] = dict(hed_standard)
    extensions: list[StandardsType] = []
    for entry in hed_version if isinstance(hed_version, list) else [hed_version]:
        if not isinstance(entry, str):
            continue
        library, _, version = entry.rpartition(":")[2].rpartition("_")
        if not version:
            continue
        if library:
            ext = StandardsType(name=library, version=version)  # type: ignore[call-arg]
            if ext not in extensions:
                extensions.append(ext)
        else:
            kwargs.setdefault("version", version)
    if extensions:
        kwargs["extensions"] = extensions
    return StandardsType(**kwargs)


def _get_nwb_hed_data_standard(filepath: str | Path) -> StandardsType | None:
    """HED ``StandardsType`` for the HED schema versions declared by the
    ndx-hed extension in the NWB file, or `None` if it declares none"""
    # Avoid heavy import by importing within function:
    from dandi.pynwb_utils import get_nwb_hed_versions

    try:
        hed_versions = get_nwb_hed_versions(filepath)
    except Exception:
        lgr.debug(
            "Failed to extract HED schema version from %s", filepath, exc_info=True
        )
        return None
    return _get_hed_data_standard(hed_versions) if hed_versions else None


# TODO -- should come from schema.  This is just a simplistic example for now
_required_dandiset_metadata_fields = ["identifier", "name", "description"]


NWBI_IMPORTANCE_TO_DANDI_SEVERITY: dict[str, Severity] = {
    "ERROR": Severity.ERROR,
    "PYNWB_VALIDATION": Severity.ERROR,
    "CRITICAL": Severity.ERROR,  # when using --config dandi
    "BEST_PRACTICE_VIOLATION": Severity.WARNING,
    "BEST_PRACTICE_SUGGESTION": Severity.HINT,
}


@dataclass  # type: ignore[misc]  # <https://github.com/python/mypy/issues/5374>
class DandiFile(ABC):
    """Abstract base class for local files & directories of interest to DANDI"""

    #: The path to the actual file or directory on disk
    filepath: Path

    #: The path to the root of the Dandiset, if there is one
    dandiset_path: Path | None

    @property
    def size(self) -> int:
        """The size of the file"""
        return os.path.getsize(self.filepath)

    @property
    def modified(self) -> datetime:
        """The time at which the file was last modified"""
        # TODO: Should this be overridden for LocalDirectoryAsset?
        return datetime.fromtimestamp(self.filepath.stat().st_mtime).astimezone()

    @abstractmethod
    def get_metadata(
        self,
        digest: Digest | None = None,
        ignore_errors: bool = True,
    ) -> CommonModel:
        """Return the DANDI metadata for the file"""
        ...

    @abstractmethod
    def get_validation_errors(
        self,
        schema_version: str | None = None,
        devel_debug: bool = False,
        missing_file_content: MissingFileContent | None = None,
    ) -> list[ValidationResult]:
        """
        Attempt to validate the file and return a list of errors encountered

        Parameters
        ----------
        missing_file_content : MissingFileContent | None
            When set (not None), the file's content is known to be unavailable
            (e.g. broken symlink).  Validators should adjust behaviour
            accordingly — for ``only-non-data`` they should skip
            content-dependent checks and emit a WARNING.
        """
        ...


class DandisetMetadataFile(DandiFile):
    """Representation of a :file:`dandiset.yaml` file"""

    def get_metadata(
        self,
        digest: Digest | None = None,
        ignore_errors: bool = True,
    ) -> DandisetMeta:
        """Return the Dandiset metadata inside the file"""
        with open(self.filepath) as f:
            meta = yaml_load(f, typ="safe")
        return DandisetMeta.model_construct(**meta)

    # TODO: @validate_cache.memoize_path
    def get_validation_errors(
        self,
        schema_version: str | None = None,
        devel_debug: bool = False,
        missing_file_content: MissingFileContent | None = None,
    ) -> list[ValidationResult]:
        with open(self.filepath) as f:
            meta = yaml_load(f, typ="safe")
        if schema_version is None:
            schema_version = meta.get("schemaVersion")
        if schema_version is None:
            return _check_required_fields(
                meta, _required_dandiset_metadata_fields, str(self.filepath)
            )
        else:
            current_version = get_schema_version()
            if schema_version != current_version:
                raise ValueError(
                    f"Unsupported schema version: {schema_version}; expected {current_version}"
                )
            try:
                DandisetMeta(**meta)
            except Exception as e:
                if devel_debug:
                    raise
                return _pydantic_errors_to_validation_results(
                    [e], self.filepath, scope=Scope.DANDISET
                )
            return []

    def as_readable(self) -> LocalReadableFile:
        """
        .. versionadded:: 0.50.0

        Returns a `Readable` instance wrapping the local file
        """
        return LocalReadableFile(self.filepath)


@dataclass  # type: ignore[misc]  # <https://github.com/python/mypy/issues/5374>
class LocalAsset(DandiFile):
    """
    Representation of a file or directory that can be uploaded to a DANDI
    Archive as an asset of a Dandiset
    """

    #: The forward-slash-separated path to the asset within its local Dandiset
    #: (i.e., relative to the Dandiset's root)
    path: str

    _DUMMY_DIGEST = DUMMY_DANDI_ETAG

    # What the asset is, whatever its class: false unless a subclass says so

    @property
    def is_nwb(self) -> bool:
        """
        Whether the asset is an NWB file, stored as HDF5 (`NWBAsset`) or as
        Zarr (a `ZarrAsset` named :file:`*.nwb.zarr`)
        """
        return False

    @property
    def is_bids(self) -> bool:
        """Whether the asset is part of a BIDS dataset"""
        return False

    @property
    def is_ome(self) -> bool:
        """Whether the asset is an OME file, stored as Zarr (a `ZarrAsset`
        named :file:`*.ome.zarr`)"""
        return False

    @abstractmethod
    def get_digest(self) -> Digest:
        """
        Calculate a DANDI etag digest for the asset using the appropriate
        algorithm for its type
        """
        ...

    @abstractmethod
    def get_metadata(
        self,
        digest: Digest | None = None,
        ignore_errors: bool = True,
    ) -> BareAsset:
        """Return the DANDI metadata for the asset"""
        ...

    # TODO: @validate_cache.memoize_path
    def get_validation_errors(
        self,
        schema_version: str | None = None,
        devel_debug: bool = False,
        missing_file_content: MissingFileContent | None = None,
    ) -> list[ValidationResult]:
        # When file content is unavailable and policy is only-non-data,
        # skip metadata extraction (which requires reading the file) and
        # only do path-based validation via subclass hooks.
        if missing_file_content == MissingFileContent.only_non_data:
            return []

        current_version = get_schema_version()
        if schema_version is None:
            schema_version = current_version
        if schema_version != current_version:
            raise ValueError(
                f"Unsupported schema version: {schema_version}; expected {current_version}"
            )
        try:
            asset = self.get_metadata(digest=self._DUMMY_DIGEST)
            BareAsset(**asset.model_dump())
        except ValidationError as e:
            if devel_debug:
                raise
            return _pydantic_errors_to_validation_results(
                e, self.filepath, scope=Scope.FILE
            )
        except Exception as e:
            if devel_debug:
                raise
            lgr.warning(
                "Unexpected validation error for %s: %s",
                self.filepath,
                e,
                extra={"validating": True},
            )
            return [
                ValidationResult(
                    origin=ORIGIN_INTERNAL_DANDI,
                    severity=Severity.ERROR,
                    id="dandi.SOFTWARE_ERROR",
                    scope=Scope.FILE,
                    origin_result=e,
                    # metadata=metadata,
                    path=self.filepath,  # note that it is not relative .path
                    message=f"Failed to read metadata: {e}",
                    # TODO? dataset_path=dataset_path,
                    dandiset_path=self.dandiset_path,
                )
            ]
        return []

    def upload(
        self,
        dandiset: RemoteDandiset,
        metadata: dict[str, Any],
        jobs: int | None = None,
        replacing: RemoteAsset | None = None,
    ) -> RemoteAsset:
        """
        Upload the file as an asset with the given metadata to the given
        Dandiset and return the resulting asset.  Blocks until the upload is
        complete.

        :param RemoteDandiset dandiset:
            the Dandiset to which the file will be uploaded
        :param dict metadata:
            Metadata for the uploaded asset.  The "path" field will be set to
            the value of the instance's ``path`` attribute if no such field is
            already present.
        :param int jobs: Number of threads to use for uploading; defaults to 5
        :param RemoteAsset replacing:
            If set, replace the given asset, which must have the same path as
            the new asset
        :rtype: RemoteAsset
        """
        for status in self.iter_upload(
            dandiset, metadata, jobs=jobs, replacing=replacing
        ):
            if status["status"] == "done":
                a = status["asset"]
                assert isinstance(a, RemoteAsset)
                return a
        raise AssertionError("iter_upload() finished without returning 'done'")

    @abstractmethod
    def iter_upload(
        self,
        dandiset: RemoteDandiset,
        metadata: dict[str, Any],
        jobs: int | None = None,
        replacing: RemoteAsset | None = None,
    ) -> Iterator[dict]:
        """
        Upload the asset with the given metadata to the given Dandiset,
        returning a generator of status `dict`\\s.

        :param RemoteDandiset dandiset:
            the Dandiset to which the asset will be uploaded
        :param dict metadata:
            Metadata for the uploaded asset.  The "path" field will be set to
            the value of the instance's ``path`` attribute if no such field is
            already present.
        :param int jobs: Number of threads to use for uploading; defaults to 5
        :param RemoteAsset replacing:
            If set, replace the given asset, which must have the same path as
            the new asset
        :returns:
            A generator of `dict`\\s containing at least a ``"status"`` key.
            Upon successful upload, the last `dict` will have a status of
            ``"done"`` and an ``"asset"`` key containing the resulting
            `RemoteAsset`.
        """
        ...


class LocalFileAsset(LocalAsset):
    """
    Representation of a regular file that can be uploaded to a DANDI Archive as
    an asset of a Dandiset
    """

    #: An alternative source for the asset's content, used instead of the file
    #: at `filepath` when set.  This is used to stream the content of an
    #: annexed file (e.g., in a DataLad dataset) that is not present locally;
    #: see `dandi.support.annex_stream`.
    content_source: Readable | None = None

    def _content(self) -> Path | Readable:
        """The source to read the asset's content from"""
        return self.content_source if self.content_source is not None else self.filepath

    def get_metadata(
        self,
        digest: Digest | None = None,
        ignore_errors: bool = True,
    ) -> BareAsset:
        metadata = get_default_metadata(self._content(), digest=digest)
        metadata.path = self.path
        return metadata

    def get_digest(self) -> Digest:
        """Calculate a dandi-etag digest for the asset"""
        # Avoid heavy import by importing within function:
        from dandi.support.digests import get_digest

        value = get_digest(self.filepath, digest="dandi-etag")
        return Digest.dandi_etag(value)

    def iter_upload(
        self,
        dandiset: RemoteDandiset,
        metadata: dict[str, Any],
        jobs: int | None = None,
        replacing: RemoteAsset | None = None,
    ) -> Iterator[dict]:
        """
        Upload the file as an asset with the given metadata to the given
        Dandiset, returning a generator of status `dict`\\s.

        :param RemoteDandiset dandiset:
            the Dandiset to which the file will be uploaded
        :param dict metadata:
            Metadata for the uploaded asset.  The "path" field will be set to
            the value of the instance's ``path`` attribute if no such field is
            already present.
        :param int jobs: Number of threads to use for uploading; defaults to 5
        :param RemoteAsset replacing:
            If set, replace the given asset, which must have the same path as
            the new asset
        :returns:
            A generator of `dict`\\s containing at least a ``"status"`` key.
            Upon successful upload, the last `dict` will have a status of
            ``"done"`` and an ``"asset"`` key containing the resulting
            `RemoteAsset`.
        """
        # Avoid heavy import by importing within function:
        from dandi.support.digests import get_dandietag

        asset_path = metadata.setdefault("path", self.path)
        set_asset_schema_key(metadata)
        client = dandiset.client
        yield {"status": "calculating etag"}
        etagger = get_dandietag(self.filepath)
        filetag = etagger.as_str()
        lgr.debug("Calculated dandi-etag of %s for %s", filetag, self.filepath)
        digest = metadata.get("digest", {})
        if "dandi:dandi-etag" in digest:
            if digest["dandi:dandi-etag"] != filetag:
                raise RuntimeError(
                    f"{self.filepath}: File etag changed; was originally"
                    f" {digest['dandi:dandi-etag']} but is now {filetag}"
                )
        yield {"status": "initiating upload"}
        lgr.debug("%s: Beginning upload", asset_path)
        total_size = pre_upload_size_check(self.filepath)
        init_json = {
            "contentSize": total_size,
            "digest": {
                "algorithm": "dandi:dandi-etag",
                "value": filetag,
            },
            "dandiset": dandiset.identifier,
        }
        try:
            resp = client.post("/uploads/initialize/", json=init_json)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 409:
                lgr.debug("%s: Blob already exists on server", asset_path)
                blob_id = e.response.headers["Location"]
            else:
                raise
        else:
            try:
                upload_id = resp["upload_id"]
                parts = resp["parts"]
                if len(parts) != etagger.part_qty:
                    raise RuntimeError(
                        f"Server and client disagree on number of parts for upload;"
                        f" server says {len(parts)}, client says {etagger.part_qty}"
                    )
                parts_out = []
                bytes_uploaded = 0
                lgr.debug("Uploading %s in %d parts", self.filepath, len(parts))
                with RESTFullAPIClient("http://nil.nil") as storage:
                    with self.filepath.open("rb") as fp:
                        with ThreadPoolExecutor(max_workers=jobs or 5) as executor:
                            lock = Lock()
                            futures = [
                                executor.submit(
                                    _upload_blob_part,
                                    storage_session=storage,
                                    fp=fp,
                                    lock=lock,
                                    etagger=etagger,
                                    asset_path=asset_path,
                                    part=part,
                                )
                                for part in parts
                            ]
                            for fut in as_completed(futures):
                                out_part = fut.result()
                                bytes_uploaded += out_part["size"]
                                yield {
                                    "status": "uploading",
                                    "progress": 100 * bytes_uploaded / total_size,
                                    "current": bytes_uploaded,
                                }
                                parts_out.append(out_part)
                    lgr.debug("%s: Completing upload", asset_path)
                    resp = client.post(
                        f"/uploads/{upload_id}/complete/",
                        json={"parts": parts_out},
                    )
                    lgr.debug(
                        "%s: Announcing completion to %s",
                        asset_path,
                        resp["complete_url"],
                    )
                    r = storage.post(
                        resp["complete_url"], data=resp["body"], json_resp=False
                    )
                    lgr.debug(
                        "%s: Upload completed. Response content: %s",
                        asset_path,
                        r.content,
                    )
                    rxml = fromstring(r.text)
                    m = re.match(r"\{.+?\}", rxml.tag)
                    ns = m.group(0) if m else ""
                    final_etag = rxml.findtext(f"{ns}ETag")
                    if final_etag is not None:
                        final_etag = final_etag.strip('"')
                        if final_etag != filetag:
                            raise RuntimeError(
                                "Server and client disagree on final ETag of"
                                f" uploaded file; server says {final_etag},"
                                f" client says {filetag}"
                            )
                    # else: Error? Warning?
                    try:
                        resp = client.post(f"/uploads/{upload_id}/validate/")
                    except requests.HTTPError as e:
                        if e.response is None or e.response.status_code != 409:
                            raise
                        # An identical blob was uploaded concurrently (e.g.,
                        # for another file with the same content), and the
                        # server does not provide its id here.
                        lgr.debug(
                            "%s: Identical blob was created concurrently;"
                            " looking up its id",
                            asset_path,
                        )
                        blob_id = e.response.headers.get(
                            "Location"
                        ) or _lookup_existing_blob_id(client, init_json)
                        if blob_id is None:
                            raise
                    else:
                        blob_id = resp["blob_id"]
            except Exception:
                post_upload_size_check(self.filepath, total_size, True)
                raise
            else:
                post_upload_size_check(self.filepath, total_size, False)
        lgr.debug("%s: Assigning asset blob to dandiset & version", asset_path)
        yield {"status": "producing asset"}
        if replacing is not None:
            lgr.debug("%s: Replacing pre-existing asset", asset_path)
            r = client.put(
                replacing.api_path,
                json={"metadata": metadata, "blob_id": blob_id},
            )
        else:
            r = client.post(
                f"{dandiset.version_api_path}assets/",
                json={"metadata": metadata, "blob_id": blob_id},
            )
        a = RemoteAsset.from_data(dandiset, r)
        lgr.info("%s: Asset successfully uploaded", asset_path)
        yield {"status": "done", "asset": a}

    def as_readable(self) -> LocalReadableFile:
        """
        .. versionadded:: 0.50.0

        Returns a `Readable` instance wrapping the local file
        """
        return LocalReadableFile(self.filepath)


class NWBAsset(LocalFileAsset):
    """
    Representation of a local NWB file (HDF5) or folder (Zarr)

    Its methods take any `LocalAsset` which `is_nwb` as ``self``, so that
    assets of other classes, e.g. NWB files stored as Zarr, can use them.
    """

    @property
    def is_nwb(self) -> bool:
        return True

    def get_metadata(
        self: LocalAsset,
        digest: Digest | None = None,
        ignore_errors: bool = True,
    ) -> BareAsset:
        # Avoid heavy import by importing within function:
        from dandi.metadata.nwb import nwb2asset

        try:
            metadata = nwb2asset(self._content(), digest=digest)
        except Exception as e:
            lgr.warning(
                "Failed to extract NWB metadata from %s: %s: %s",
                self.filepath,
                type(e).__name__,
                str(e),
            )
            if ignore_errors:
                metadata = get_default_metadata(self._content(), digest=digest)
            else:
                raise
        metadata.path = self.path
        if _SCHEMA_BAREASSET_HAS_DATASTANDARD:
            _add_data_standard(metadata, _get_nwb_data_standard(self.filepath))
            if hed := _get_nwb_hed_data_standard(self.filepath):
                _add_data_standard(metadata, hed)
        return metadata

    # TODO: @validate_cache.memoize_path
    def get_validation_errors(
        self: LocalAsset,
        schema_version: str | None = None,
        devel_debug: bool = False,
        missing_file_content: MissingFileContent | None = None,
    ) -> list[ValidationResult]:
        """
        Validate NWB asset

        If ``schema_version`` was provided, we only validate basic metadata,
        and completely skip validation using nwbinspector.inspect_nwbfile.

        If ``missing_file_content`` is ``only-non-data``, content-dependent
        validators (pynwb, nwbinspector) are skipped and only path-layout
        validation is performed.
        """
        errors: list[ValidationResult] = []

        if missing_file_content == MissingFileContent.only_non_data:
            # Skip content-dependent validators (pynwb, nwbinspector).
            # The warning for the user is emitted centrally in _core.validate().
            pass
        else:
            # Avoid heavy import by importing within function:
            from nwbinspector import Importance, load_config

            # Avoid heavy import by importing within function:
            from dandi.pynwb_utils import validate as pynwb_validate

            errors.extend(
                pynwb_validate(
                    self.filepath, devel_debug=devel_debug, readable=self.content_source
                )
            )
            if schema_version is not None:
                errors.extend(
                    LocalAsset.get_validation_errors(
                        self, schema_version=schema_version, devel_debug=devel_debug
                    )
                )
            else:
                # make sure that we have some basic metadata fields we require
                try:
                    origin_validation_nwbinspector = Origin(
                        type=OriginType.VALIDATION,
                        validator=Validator.nwbinspector,
                        validator_version=str(_get_nwb_inspector_version()),
                    )

                    for error in self._inspect_nwbfile(
                        config=load_config(filepath_or_keyword="dandi"),
                        importance_threshold=Importance.BEST_PRACTICE_VIOLATION,
                    ):
                        severity = NWBI_IMPORTANCE_TO_DANDI_SEVERITY[
                            error.importance.name
                        ]
                        kw: Any = {}
                        if error.location:
                            kw["within_asset_paths"] = {
                                error.file_path: error.location,
                            }
                        errors.append(
                            ValidationResult(
                                origin=origin_validation_nwbinspector,
                                severity=severity,
                                id=f"NWBI.{error.check_function_name}",
                                scope=Scope.FILE,
                                origin_result=error,
                                path=Path(error.file_path),
                                message=error.message,
                                dataset_path=Path(error.file_path).parent.parent,
                                dandiset_path=Path(error.file_path).parent,
                                **kw,
                            )
                        )
                except Exception as e:
                    if devel_debug:
                        raise
                    # TODO: might reraise instead of making it into an error
                    return _pydantic_errors_to_validation_results(
                        [e], self.filepath, scope=Scope.FILE
                    )

        # Avoid circular imports by importing within function:
        from ..organize import validate_organized_path

        # Path-layout validation always runs (doesn't need content)
        if not self.is_bids and self.dandiset_path is not None:
            errors.extend(
                validate_organized_path(self.path, self.filepath, self.dandiset_path)
            )
        return errors

    def _inspect_nwbfile(
        self, config: dict | None = None, importance_threshold: Any = None
    ) -> list[Any]:
        """
        Return the messages from inspecting the file with nwbinspector, reading
        the content from `content_source` if it is set (in which case what
        `nwbinspector.inspect_nwbfile()` does for a local file is replicated
        here for the streamed content)
        """
        # Avoid heavy import by importing within function:
        from importlib.metadata import version

        from nwbinspector import Importance, InspectorMessage

        if importance_threshold is None:
            importance_threshold = Importance.BEST_PRACTICE_SUGGESTION
        source = self.content_source
        try:
            return _cached_inspect_nwbfile()(
                source if source is not None else str(self.filepath),
                str(self.filepath),
                version("nwbinspector"),
                config,
                importance_threshold,
            )
        except _StreamedReadError as e:
            # Report the failure the same way inspect_nwbfile() does for a
            # local file that PyNWB cannot read
            exc = e.__cause__
            assert exc is not None
            return [
                InspectorMessage(
                    message="".join(traceback.format_exception(exc)),
                    importance=Importance.ERROR,
                    check_function_name=(
                        f"During io.read(), an error occurred: "
                        f"{type(exc).__module__}.{type(exc).__name__}. "
                        "This indicates that PyNWB was unable to read the file. "
                        "See the traceback message for more details."
                    ),
                    file_path=str(self.filepath),
                )
            ]


class _StreamedReadError(Exception):
    """
    Failure to read or inspect streamed content, which is not cached as a
    result of `_inspect_nwbfile()`, as it might be transient (e.g., a network
    error)
    """


def _inspect_nwbfile(
    source: str | Readable,
    filepath: str,
    nwbinspector_version: str,
    config: dict | None,
    importance_threshold: Any,
) -> list[Any]:
    """
    Inspect the NWB file with nwbinspector, reading its content from ``source``
    (its path or a `Readable`), and return the messages, reporting
    ``filepath`` as their file path

    The results are cached under ``source`` (see `annex_fingerprint`) and the
    version of nwbinspector (which the caller passes so that it is part of the
    key).
    """
    # Avoid heavy import by importing within function:
    from nwbinspector import inspect_nwbfile, inspect_nwbfile_object

    del nwbinspector_version
    kwargs = {"config": config, "importance_threshold": importance_threshold}
    if isinstance(source, str):
        return list(inspect_nwbfile(nwbfile_path=source, skip_validate=True, **kwargs))

    # Avoid heavy import by importing within function:
    import h5py
    from pynwb import NWBHDF5IO

    from dandi.pynwb_utils import open_readable

    messages = []
    try:
        with open_readable(source) as fp, h5py.File(fp, "r") as h5, NWBHDF5IO(
            file=h5, mode="r", load_namespaces=True
        ) as io:
            nwbfile = io.read()
            for message in inspect_nwbfile_object(nwbfile_object=nwbfile, **kwargs):
                if message is not None:
                    message.file_path = filepath
                    messages.append(message)
    except Exception as e:
        raise _StreamedReadError() from e
    return messages


@cache
def _cached_inspect_nwbfile() -> Callable[..., list[Any]]:
    """`_inspect_nwbfile()` memoized in the validation cache"""
    # Avoid heavy import by importing within function:
    from dandi.pynwb_utils import validate_cache

    return cast(
        "Callable[..., list[Any]]",
        validate_cache.memoize_path(custom_fingerprint=annex_fingerprint)(
            _inspect_nwbfile
        ),
    )


class VideoAsset(LocalFileAsset):
    pass


class ImageAsset(LocalFileAsset):
    """Representation of a local image file referenced by an NWB ``ExternalImage``"""

    pass


class GenericAsset(LocalFileAsset):
    """
    Representation of a generic regular file, one that is not of any known type
    """

    pass


class LocalDirectoryAsset(LocalAsset, Generic[P]):
    """
    Representation of a directory that can be uploaded to a DANDI Archive as
    a single asset of a Dandiset.  It is generic in ``P``, bound to
    `dandi.misctypes.BasePath`.
    """

    @property
    @abstractmethod
    def filetree(self) -> P:
        """
        The path object for the root of the hierarchy of files within the
        directory
        """
        ...

    def iterfiles(self, include_dirs: bool = False) -> Iterator[P]:
        """Yield all files within the directory"""
        dirs = deque([self.filetree])
        while dirs:
            for p in dirs.popleft().iterdir():
                if p.is_dir():
                    dirs.append(p)
                    if include_dirs:
                        yield p
                else:
                    yield p

    @property
    def size(self) -> int:
        """The total size of the files in the directory"""
        return sum(p.size for p in self.iterfiles())


def _lookup_existing_blob_id(
    client: RESTFullAPIClient, init_json: dict[str, Any]
) -> str | None:
    """
    Ask the server to initialize an upload for a blob and return the id of the
    identical blob if the server reports (via a 409 with a ``Location``
    header) that it already exists, or `None` if there is no such blob.  Note
    that if there is no such blob, the server starts a new upload, which is
    left uncompleted (and is expected to expire server-side).
    """
    try:
        client.post("/uploads/initialize/", json=init_json)
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 409:
            return e.response.headers.get("Location")
        raise
    return None


def _upload_blob_part(
    storage_session: RESTFullAPIClient,
    fp: IO[bytes],
    lock: Lock,
    etagger: DandiETag,
    asset_path: str,
    part: dict,
) -> dict:
    etag_part = etagger.get_part(part["part_number"])
    if part["size"] != etag_part.size:
        raise RuntimeError(
            f"Server and client disagree on size of upload part"
            f" {part['part_number']}; server says {part['size']},"
            f" client says {etag_part.size}"
        )
    with lock:
        fp.seek(etag_part.offset)
        chunk = fp.read(part["size"])
    if len(chunk) != part["size"]:
        raise RuntimeError(
            f"End of file {fp.name} reached unexpectedly early:"
            f" read {len(chunk)} bytes of out of an expected {part['size']}"
        )
    lgr.debug(
        "%s: Uploading part %d/%d (%d bytes)",
        asset_path,
        part["part_number"],
        etagger.part_qty,
        part["size"],
    )
    r = storage_session.put(
        part["upload_url"],
        data=chunk,
        json_resp=False,
        retry_statuses=[500],
    )
    server_etag = r.headers["ETag"].strip('"')
    lgr.debug(
        "%s: Part upload finished ETag=%s Content-Length=%s",
        asset_path,
        server_etag,
        r.headers.get("Content-Length"),
    )
    client_etag = etagger.get_part_etag(etag_part)
    if server_etag != client_etag:
        raise RuntimeError(
            f"Server and client disagree on ETag of upload part"
            f" {part['part_number']}; server says"
            f" {server_etag}, client says {client_etag}"
        )
    return {
        "part_number": part["part_number"],
        "size": part["size"],
        "etag": server_etag,
    }


def _check_required_fields(
    d: dict, required: list[str], file_path: str
) -> list[ValidationResult]:
    errors: list[ValidationResult] = []
    for f in required:
        v = d.get(f, None)
        if not v or (isinstance(v, str) and not v.strip()):
            message = f"Required field {f!r} has no value"
            errors.append(
                ValidationResult(
                    origin=ORIGIN_VALIDATION_DANDI,
                    severity=Severity.ERROR,
                    id="dandischema.requred_field",
                    scope=Scope.FILE,
                    path=Path(file_path),
                    message=message,
                )
            )
        if v in ("REQUIRED", "PLACEHOLDER"):
            message = f"Required field {f!r} has value {v!r}"
            errors.append(
                ValidationResult(
                    origin=ORIGIN_VALIDATION_DANDI,
                    severity=Severity.WARNING,
                    id="dandischema.placeholder_value",
                    scope=Scope.FILE,
                    path=Path(file_path),
                    message=message,
                )
            )
    return errors


_current_nwbinspector_version: Version | None = None
_nwbinspector_version_lock = Lock()


def _get_nwb_inspector_version() -> Version:
    # Avoid heavy import by importing within function:
    from nwbinspector.utils import get_package_version

    global _current_nwbinspector_version
    # Assets may be validated concurrently (e.g. by `dandi upload`), so lock to
    # look up the version (and warn if it is outdated) only once per process
    with _nwbinspector_version_lock:
        if _current_nwbinspector_version is not None:
            return _current_nwbinspector_version
        _current_nwbinspector_version = get_package_version(name="nwbinspector")
        # Ensure latest version of NWB Inspector is installed and used client-side
        try:
            max_version = _get_latest_nwb_inspector_version()
            if max_version is not None and _current_nwbinspector_version < max_version:
                lgr.warning(
                    "NWB Inspector version %s is installed - please "
                    "use the latest release of the NWB Inspector (%s) "
                    "when performing `dandi validate`. To update, run "
                    "`pip install -U nwbinspector` if you installed it with `pip`.",
                    _current_nwbinspector_version,
                    max_version,
                )

        except Exception as e:  # In case of no internet connection or other error
            lgr.warning(
                "Failed to retrieve NWB Inspector version due to %s: %s",
                type(e).__name__,
                str(e),
            )
        return _current_nwbinspector_version


def _get_latest_nwb_inspector_version() -> Version | None:
    """
    Return the latest released version of NWB Inspector according to
    etelemetry, or `None` if etelemetry checks are disabled via ``NO_ET``
    """
    from etelemetry import get_project

    if (project := get_project(repo="NeurodataWithoutBorders/nwbinspector")) is None:
        return None
    return Version(project["version"])


def _pydantic_errors_to_validation_results(
    errors: list[dict | Exception] | ValidationError,
    file_path: Path,
    scope: Scope,
) -> list[ValidationResult]:
    """Convert list of dict from pydantic into our custom object."""
    out = []
    errorlist: list[dict | Exception] | list[ErrorDetails]
    if isinstance(errors, ValidationError):
        errorlist = errors.errors()
    else:
        errorlist = errors

    for e in errorlist:
        if isinstance(e, Exception):
            message = getattr(e, "message", str(e))
            id_ = "exception"
            scope = Scope.FILE
        elif isinstance(e, dict):
            loc: Any = e.get("loc", [])
            loc_str = "+".join(str(x) for x in loc)
            id_ = ".".join(
                filter(
                    None,
                    (
                        "dandischema",
                        e.get("type", "UNKNOWN"),
                        loc_str,
                    ),
                )
            )
            message = e.get("message", e.get("msg", None))

        out.append(
            ValidationResult(
                origin=Origin(
                    type=OriginType.VALIDATION,
                    validator=Validator.dandischema,
                    validator_version=dandischema.__version__,  # type: ignore[attr-defined]
                    standard=Standard.DANDI_SCHEMA,
                    standard_version=DANDI_SCHEMA_VERSION,
                ),
                severity=Severity.ERROR,
                id=id_,
                scope=scope,
                origin_result=e,
                path=file_path,
                message=message,
                # TODO? dataset_path=dataset_path,
                # TODO? dandiset_path=dandiset_path,
            )
        )

    return out
