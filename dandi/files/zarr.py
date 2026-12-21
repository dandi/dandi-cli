from __future__ import annotations

from base64 import b64encode
from collections import Counter
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum
from importlib.util import find_spec
import json
import math
import os
import os.path
from pathlib import Path
import random
import sys
from time import sleep
from typing import TYPE_CHECKING, Any, NoReturn, Optional
import urllib.parse

if TYPE_CHECKING:
    from ..upload import ZarrMode

from dandischema.models import BareAsset, DigestType, StandardsType, ome_ngff_standard
from packaging.version import Version
import requests
from zarr_checksum.tree import ZarrChecksumTree

from dandi import __version__ as dandi_version
from dandi import get_logger
from dandi.consts import (
    MAX_ZARR_DEPTH,
    NWB_ZARR_EXTENSION,
    S3_MAX_SINGLE_PART_UPLOAD,
    ZARR_DELETE_BATCH_SIZE,
    ZARR_MIME_TYPE,
    ZARR_UPLOAD_BATCH_SIZE,
)
from dandi.dandiapi import (
    RemoteAsset,
    RemoteDandiset,
    RemoteZarrAsset,
    RemoteZarrEntry,
    RESTFullAPIClient,
    _zarr_ingestion_deferred_until,
    set_asset_schema_key,
)
from dandi.exceptions import UploadError
from dandi.metadata.core import get_default_metadata
from dandi.misctypes import DUMMY_DANDI_ZARR_CHECKSUM, BasePath, Digest
from dandi.support.pyout import naturalsize
from dandi.utils import (
    chunked,
    exclude_from_zarr,
    pluralize,
    post_upload_size_check,
    pre_upload_size_check,
)

from .bases import LocalDirectoryAsset, NWBAsset, _add_data_standard
from ..validate._types import (
    ORIGIN_VALIDATION_DANDI_ZARR,
    MissingFileContent,
    Origin,
    OriginType,
    Scope,
    Severity,
    Standard,
    ValidationResult,
    Validator,
)

lgr = get_logger()

#: The Python version that NWB files stored as Zarr need: hdmf-zarr 0.14, the
#: first release on zarr-python 3, requires it (dandi-cli#1920)
NWB_ZARR_MIN_PYTHON = (3, 12)


def get_zarr_format_version(path: Path) -> Optional[str]:
    """
    Get the Zarr format version from a Zarr object, a Zarr group or array

    Parameters
    ----------
    path : The path to the store of the Zarr object in the filesystem

    Returns
    -------
    str
        The Zarr format version, https://zarr-specs.readthedocs.io/en/latest/specs.html,
        the Zarr object conforms to if it can be determined, otherwise None

    Note
    ----
        Currently, this function can only handle Zarr objects that have a storage of
        `zarr.storage.LocalStore` in zarr-python 3.x or `zarr.storage.DirectoryStore`
        in zarr-python 2.x. For Zarr objects that have a different storage, this
        function will return None. Upgrading to zarr-python 3.x will eliminate this
        limitation.

        This function is currently implemented by "manually" reading the content
        of a Zarr store. Once, upgrade to zarr-python 3.x is done, we can use the
        zarr.open() method to obtain the Zarr object from its store that has an `info`
        attribute that contains the Zarr format version.
    """

    if not path.is_dir():
        return None

    if (path / "zarr.json").is_file():
        # Zarr format V3
        return "3"
    if (path / ".zgroup").is_file() or (path / ".zarray").is_file():
        # Zarr format V2
        return "2"

    return None


def _validate_zarr3(path: Path, devel_debug: bool = False) -> list[ValidationResult]:
    """
    Validate a Zarr format V3 LocalStore with zarr-metadata and zarr-python

    Parameters
    ----------
    path : The path to the Zarr format V3 LocalStore in the filesystem
    devel_debug : bool
        If True, re-raise an exception instead of returning it packaged in a
        `ValidationResult` object

    Returns
    -------
    list[ValidationResult]
        A list of validation results representing validation errors encountered

    Raises
    -------
    ValueError
        If the path is not a directory


    Note
    ----
        zarr-python can partially open a malformed Zarr format V3 store (e.g. valid
        root metadata, bad child metadata), so this function validates a Zarr format
        V3 LocalStore by opening all the contained arrays individually.
    """

    # zarr-metadata is an optional dependency (the `zarr` extra)
    import zarr_metadata
    from zarr_metadata.model import (
        ZarrV3ArrayMetadataReading,
        read_repaired_node_metadata_v3,
    )
    from zarr_metadata.problems import MetadataValidationError

    if not path.is_dir():
        raise ValueError(f"Path {path} is not a directory")

    meta_fname = "zarr.json"

    results: list[ValidationResult] = []

    root_meta_path = path / meta_fname
    if not root_meta_path.is_file():
        # meta file doesn't exist in the LocalStore
        results.append(
            ValidationResult(
                id="zarr.missing_zarr_json",
                origin=Origin(
                    type=OriginType.VALIDATION,
                    validator=Validator.dandi_zarr,
                    validator_version=dandi_version,
                    standard=Standard.ZARR,
                    standard_version="3",
                ),
                scope=Scope.FILE,
                severity=Severity.ERROR,
                message=f"Zarr format V3 LocalStore at {path} is missing the zarr.json "
                f"file",
                path=path,
            )
        )

    for root, dirs, files in os.walk(path):
        if meta_fname in files:
            meta_path = Path(root) / meta_fname
            try:
                meta = json.loads(meta_path.read_text())
            except (OSError, ValueError) as e:
                if devel_debug:
                    raise
                results.append(
                    ValidationResult(
                        id="zarr.invalid_zarr_json",
                        origin=Origin(
                            type=OriginType.VALIDATION,
                            validator=Validator.dandi_zarr,
                            validator_version=dandi_version,
                            standard=Standard.ZARR,
                            standard_version="3",
                        ),
                        scope=Scope.FILE,
                        origin_result=e,
                        severity=Severity.ERROR,
                        message="Invalid zarr.json file",
                        path=meta_path,
                    )
                )
                continue
            # Known writer bugs, such as the `"consolidated_metadata": null`
            # that zarr-python wrote before 3.1.4, are repaired, not reported
            reading = read_repaired_node_metadata_v3(meta).reading
            if reading.problems and devel_debug:
                raise MetadataValidationError(reading.problems)
            for problem in reading.problems:
                results.append(
                    ValidationResult(
                        id="zarr.invalid_zarr_json",
                        origin=Origin(
                            type=OriginType.VALIDATION,
                            validator=Validator.zarr_metadata,
                            validator_version=zarr_metadata.__version__,
                            standard=Standard.ZARR,
                            standard_version="3",
                        ),
                        scope=Scope.FILE,
                        severity=Severity.ERROR,
                        message=f"Invalid zarr.json file: {problem}",
                        path=meta_path,
                    )
                )
            # Check if the directory is a Zarr array
            if isinstance(reading, ZarrV3ArrayMetadataReading):
                results.extend(_validate_zarr3_array(Path(root), devel_debug))
                dirs.clear()  # Skip subdirectories

    return results


def _validate_zarr3_array(
    path: Path, devel_debug: bool = False
) -> list[ValidationResult]:
    """
    Validate a Zarr format V3 array in a LocalStore with zarr-python

    Parameters
    ----------
    path : The path to the Zarr format V3 array in the filesystem
    devel_debug : bool
        If True, re-raise an exception instead of returning it packaged in a
        `ValidationResult` object

    Returns
    -------
    list[ValidationResult]
        A list of validation results representing validation errors encountered
    """
    # Avoid heavy import by importing within function
    import zarr

    results: list[ValidationResult] = []

    try:
        zarr.open_array(path, mode="r", zarr_format=3)
    except Exception as e:
        if devel_debug:
            raise
        results.append(
            ValidationResult(
                id="zarr.cannot_open",
                origin=Origin(
                    type=OriginType.INTERNAL,
                    validator=Validator.zarr,
                    validator_version=zarr.__version__,
                    standard=Standard.ZARR,
                    standard_version="3",
                ),
                scope=Scope.FILE,
                origin_result=e,
                severity=Severity.ERROR,
                message="Error opening Zarr array",
                path=path,
            )
        )

    return results


def _validate_zarr2(path: Path, devel_debug: bool = False) -> list[ValidationResult]:
    """
    Validate the metadata of a Zarr format V2 store with zarr-metadata

    Parameters
    ----------
    path : The path to the Zarr format V2 store in the filesystem
    devel_debug : bool
        If True, re-raise an exception instead of returning it packaged in a
        `ValidationResult` object

    Returns
    -------
    list[ValidationResult]
        A list of validation results representing validation errors encountered
    """
    # zarr-metadata is an optional dependency (the `zarr` extra)
    from zarr_metadata.model import (
        read_repaired_consolidated_metadata_v2,
        read_repaired_node_metadata_v2,
    )

    results: list[ValidationResult] = []

    for root, dirs, files in os.walk(path):
        if Path(root) == path and ".zmetadata" in files:
            # Readers such as hdmf-zarr open stores through it
            zmetadata_path = path / ".zmetadata"
            results.extend(
                _validate_zarr2_metadata(
                    lambda: json.loads(zmetadata_path.read_text()),
                    read_repaired_consolidated_metadata_v2,
                    zmetadata_path,
                    "Zarr consolidated metadata",
                    devel_debug,
                )
            )
        node_files = [f for f in (".zarray", ".zgroup", ".zattrs") if f in files]
        if ".zarray" not in node_files and ".zgroup" not in node_files:
            continue
        results.extend(
            _validate_zarr2_metadata(
                lambda: {
                    f: json.loads((Path(root) / f).read_text()) for f in node_files
                },
                read_repaired_node_metadata_v2,
                Path(root),
                "Zarr metadata",
                devel_debug,
            )
        )
        if ".zarray" in node_files:
            dirs.clear()  # Skip the chunks

    return results


def _validate_zarr2_metadata(
    load: Callable[[], Any],
    read: Callable[[Any], Any],
    path: Path,
    label: str,
    devel_debug: bool = False,
) -> list[ValidationResult]:
    """
    Validate Zarr format V2 metadata with zarr-metadata

    Parameters
    ----------
    load : Loads the metadata from its JSON file or files
    read : The zarr-metadata function that reads and repairs the metadata
    path : The path reported in the validation results
    label : What the metadata is, used in the messages of the validation results
    devel_debug : bool
        If True, re-raise an exception instead of returning it packaged in a
        `ValidationResult` object

    Returns
    -------
    list[ValidationResult]
        A list of validation results representing validation errors encountered
    """
    # zarr-metadata is an optional dependency (the `zarr` extra)
    import zarr_metadata
    from zarr_metadata.problems import MetadataValidationError

    try:
        meta = load()
    except (OSError, ValueError) as e:
        if devel_debug:
            raise
        return [
            ValidationResult(
                id="zarr.invalid_metadata",
                origin=Origin(
                    type=OriginType.VALIDATION,
                    validator=Validator.dandi_zarr,
                    validator_version=dandi_version,
                    standard=Standard.ZARR,
                    standard_version="2",
                ),
                scope=Scope.FILE,
                origin_result=e,
                severity=Severity.ERROR,
                message=f"Invalid {label}",
                path=path,
            )
        ]
    # Known writer bugs are repaired, not reported
    reading = read(meta).reading
    if reading.problems and devel_debug:
        raise MetadataValidationError(reading.problems)
    return [
        ValidationResult(
            id="zarr.invalid_metadata",
            origin=Origin(
                type=OriginType.VALIDATION,
                validator=Validator.zarr_metadata,
                validator_version=zarr_metadata.__version__,
                standard=Standard.ZARR,
                standard_version="2",
            ),
            scope=Scope.FILE,
            severity=Severity.ERROR,
            message=f"Invalid {label}: {problem}",
            path=path,
        )
        for problem in reading.problems
    ]


#: The files of a Zarr group's own metadata, which do not make it non-empty
GROUP_METADATA_FILES = frozenset({".zgroup", ".zattrs", ".zmetadata", "zarr.json"})


def _is_empty_group(root: LocalZarrEntry) -> bool:
    """
    Whether the Zarr group at ``root`` holds nothing to upload but its own
    metadata.  Anything else is content, even if not a valid Zarr member.
    """
    # Not len(group), which skips (with a warning) members zarr does not recognize
    return not any(
        e.name not in GROUP_METADATA_FILES and (not e.is_dir() or _has_files(e))
        for e in root.iterdir()
    )


def _has_files(directory: LocalZarrEntry) -> bool:
    """Whether a directory in a Zarr file tree holds any file to upload"""
    return any(not e.is_dir() or _has_files(e) for e in directory.iterdir())


def _is_zarr_array_dir(path: Path) -> bool:
    """Whether the directory ``path`` holds a Zarr (v2 or v3) array"""
    if (path / ".zarray").is_file():
        return True
    try:
        with (path / "zarr.json").open(encoding="utf-8") as fp:
            metadata = json.load(fp)
    except (OSError, ValueError):
        # No (valid) Zarr v3 metadata, which validation reports otherwise
        return False
    return isinstance(metadata, dict) and metadata.get("node_type") == "array"


@dataclass
class LocalZarrEntry(BasePath):
    """A file or directory within a `ZarrAsset`"""

    #: The path to the root of the Zarr file tree
    zarr_basepath: Path

    @property
    def filepath(self) -> Path:
        """The path to the actual file or directory on disk"""
        return self.zarr_basepath.joinpath(*self.parts)

    def _get_subpath(self, name: str) -> LocalZarrEntry:
        if not name or "/" in name:
            raise ValueError(f"Invalid path component: {name!r}")
        elif name == ".":
            return self
        elif name == "..":
            return self.parent
        else:
            return replace(self, parts=self.parts + (name,))

    @property
    def parent(self) -> LocalZarrEntry:
        if self.is_root():
            return self
        else:
            return replace(self, parts=self.parts[:-1])

    def exists(self) -> bool:
        return os.path.lexists(self.filepath)

    def is_file(self) -> bool:
        return self.filepath.is_file()

    def is_dir(self) -> bool:
        return self.filepath.is_dir()

    def iterdir(self) -> Iterator[LocalZarrEntry]:
        for p in self.filepath.iterdir():
            if exclude_from_zarr(p):
                continue
            if p.is_dir() and not any(p.iterdir()):
                # Ignore empty directories
                continue
            yield self._get_subpath(p.name)

    def get_digest(self) -> Digest:
        """
        Calculate the DANDI etag digest for the entry.  If the entry is a
        directory, the algorithm will be the DANDI Zarr checksum algorithm; if
        it is a file, it will be MD5.
        """
        # Avoid heavy import by importing within function:
        from dandi.support.digests import get_digest, get_zarr_checksum

        if self.is_dir():
            return Digest.dandi_zarr(get_zarr_checksum(self.filepath))
        else:
            return Digest(
                algorithm=DigestType.md5, value=get_digest(self.filepath, "md5")
            )

    @property
    def size(self) -> int:
        """
        The size of the entry.  For a directory, this is the total size of all
        entries within it.
        """
        if self.is_dir():
            return sum(p.size for p in self.iterdir())
        else:
            return os.path.getsize(self.filepath)

    @property
    def modified(self) -> datetime:
        """The time at which the entry was last modified"""
        # TODO: Should this be overridden for directories?
        return datetime.fromtimestamp(self.filepath.stat().st_mtime).astimezone()


@dataclass
class ZarrStat:
    """Details about a Zarr asset"""

    #: The total size of the asset
    size: int
    #: The DANDI Zarr checksum of the asset
    digest: Digest
    #: A list of all files in the asset in unspecified order
    files: list[LocalZarrEntry]


class UploadStatus(Enum):
    SUCCESS = "success"
    RETRY_NEEDED = "retry_needed"  # 403 error - need new URL
    FAILED = "failed"  # Other error - don't retry


@dataclass
class UploadResult:
    """Result of a single file upload attempt"""

    item: UploadItem
    status: UploadStatus
    size: int = 0
    error: Exception | None = None


class ZarrAsset(LocalDirectoryAsset[LocalZarrEntry]):
    """Representation of a local Zarr directory"""

    _DUMMY_DIGEST = DUMMY_DANDI_ZARR_CHECKSUM

    @property
    def filetree(self) -> LocalZarrEntry:
        """
        The `LocalZarrEntry` for the root of the hierarchy of files within the
        Zarr asset
        """
        return LocalZarrEntry(zarr_basepath=self.filepath, parts=())

    def stat(self) -> ZarrStat:
        """Return various details about the Zarr asset"""

        def dirstat(dirpath: LocalZarrEntry) -> ZarrStat:
            # Avoid heavy import by importing within function:
            from dandi.support.digests import checksum_zarr_dir, md5file_nocache

            size = 0
            dir_info = {}
            file_info = {}
            files = []
            for p in dirpath.iterdir():
                if p.is_dir():
                    st = dirstat(p)
                    size += st.size
                    dir_info[p.name] = (st.digest.value, st.size)
                    files.extend(st.files)
                else:
                    size += p.size
                    file_info[p.name] = (md5file_nocache(p.filepath), p.size)
                    files.append(p)
            return ZarrStat(
                size=size,
                digest=Digest.dandi_zarr(checksum_zarr_dir(file_info, dir_info)),
                files=files,
            )

        return dirstat(self.filetree)

    def get_digest(self) -> Digest:
        """Calculate a dandi-zarr-checksum digest for the asset"""
        # Avoid heavy import by importing within function:
        from dandi.support.digests import get_zarr_checksum

        return Digest.dandi_zarr(get_zarr_checksum(self.filepath))

    def get_metadata(
        self,
        digest: Digest | None = None,
        ignore_errors: bool = True,
    ) -> BareAsset:
        if (metadata := self._get_nwb_metadata(digest, ignore_errors)) is not None:
            return metadata
        metadata = get_default_metadata(self.filepath, digest=digest)
        metadata.encodingFormat = ZARR_MIME_TYPE
        metadata.path = self.path
        if self.is_ome:
            _add_data_standard(metadata, StandardsType(**ome_ngff_standard))
        return metadata

    def _get_nwb_metadata(
        self, digest: Digest | None, ignore_errors: bool
    ) -> BareAsset | None:
        """
        The metadata of the NWB file which the Zarr is, extracted from it as
        for any NWB file, or `None` if it is not one, or is not read as one
        (when it cannot be, with a warning saying why)
        """
        if not self._read_as_nwb:
            return None
        # Avoid heavy import by importing within function:
        from dandi.pynwb_utils import get_nwb_zarr_reading_problem

        if (problem := get_nwb_zarr_reading_problem(self.filepath)) is not None:
            lgr.warning("%s: not extracting NWB metadata: %s", self.filepath, problem)
            return None
        metadata = NWBAsset.get_metadata(self, digest, ignore_errors)
        metadata.encodingFormat = ZARR_MIME_TYPE
        return metadata

    @property
    def is_nwb(self) -> bool:
        return self.filepath.name.endswith(NWB_ZARR_EXTENSION)

    @property
    def is_ome(self) -> bool:
        return self.filepath.name.endswith(".ome.zarr")

    @property
    def _read_as_nwb(self) -> bool:
        """
        Whether the Zarr is an NWB file, which is read as one (its metadata
        extracted from it, and validated as any NWB file is): with hdmf-zarr,
        which needs Python `NWB_ZARR_MIN_PYTHON`
        """
        return self.is_nwb and sys.version_info >= NWB_ZARR_MIN_PYTHON

    def get_validation_errors(
        self,
        schema_version: str | None = None,
        devel_debug: bool = False,
        missing_file_content: MissingFileContent | None = None,
    ) -> list[ValidationResult]:
        errors: list[ValidationResult] = []
        # The depth check needs neither zarr-python nor zarr-metadata
        if self._is_too_deep():
            msg = f"Zarr directory tree more than {MAX_ZARR_DEPTH} directories deep"
            if devel_debug:
                raise ValueError(msg)
            errors.append(
                ValidationResult(
                    origin=ORIGIN_VALIDATION_DANDI_ZARR,
                    severity=Severity.ERROR,
                    id="dandi_zarr.tree_depth_exceeded",
                    scope=Scope.FILE,
                    path=self.filepath,
                    message=msg,
                )
            )

        if self.is_nwb and sys.version_info < NWB_ZARR_MIN_PYTHON:
            errors.append(
                ValidationResult(
                    origin=ORIGIN_VALIDATION_DANDI_ZARR,
                    severity=Severity.WARNING,
                    id="dandi_zarr.nwb_zarr_python_version",
                    scope=Scope.FILE,
                    path=self.filepath,
                    message=(
                        "NWB files stored as Zarr need Python "
                        f"{'.'.join(map(str, NWB_ZARR_MIN_PYTHON))} or newer to be "
                        "validated as NWB. On Python "
                        f"{sys.version_info.major}.{sys.version_info.minor} "
                        "this file is validated only as a Zarr store."
                    ),
                )
            )

        # zarr-python and zarr-metadata are optional dependencies (the `zarr`
        # extra), and only zarr-python 3.x can read Zarr format V3.
        zarr_version: str | None
        try:
            # Avoid heavy import by importing within function:
            import zarr
        except ImportError:
            zarr_version = None
        else:
            zarr_version = zarr.__version__
        if (
            zarr_version is None
            or Version(zarr_version).major < 3
            or find_spec("zarr_metadata") is None
        ):
            found = (
                "it is not installed"
                if zarr_version is None
                else f"found {zarr_version}"
            )
            message = (
                f"Validating Zarr assets requires zarr-python 3.x ({found}) "
                "and zarr-metadata. Install them with "
                "`pip install 'dandi[zarr]'`."
            )
            if zarr_version is not None and Version(zarr_version).major < 3:
                # Most likely kept by hdmf-zarr before 0.14, which requires zarr < 3
                message += (
                    " Zarr format 2 data is still supported. Installing them "
                    "replaces zarr-python 2, so if another package in this "
                    "environment needs it, such as hdmf-zarr before 0.14, validate "
                    "and upload from a separate environment."
                )
            errors.append(
                ValidationResult(
                    origin=ORIGIN_VALIDATION_DANDI_ZARR,
                    severity=Severity.ERROR,
                    id="dandi_zarr.zarr_python_required",
                    scope=Scope.FILE,
                    path=self.filepath,
                    message=message,
                )
            )
            return errors + self._get_content_validation_errors(
                schema_version=schema_version,
                devel_debug=devel_debug,
                missing_file_content=missing_file_content,
            )

        origin_internal_zarr: Origin = Origin(
            type=OriginType.INTERNAL,
            validator=Validator.zarr,
            validator_version=zarr.__version__,
            standard=Standard.ZARR,
        )

        # Zarr V3 stores are validated by `_validate_zarr3`, which opens every
        # array individually: `zarr.open()` can sometimes partially open
        # malformed V3 stores (e.g. valid root metadata, bad child metadata),
        # which would cause us to miss errors.
        format_version = get_zarr_format_version(self.filepath)
        if format_version == "3":
            errors.extend(_validate_zarr3(self.filepath, devel_debug))
            data = None
        else:
            if format_version == "2":
                errors.extend(_validate_zarr2(self.filepath, devel_debug))
            try:
                # Consolidated metadata is skipped because zarr-python 3.x
                # cannot parse some V2 array metadata written by zarr-python
                # 2.x, such as object arrays with a fill value of 0 or the
                # `json2` codec, both found in NWB files written by hdmf-zarr.
                data = zarr.open(str(self.filepath), mode="r", use_consolidated=False)
            except Exception as e:
                if devel_debug:
                    raise
                message = (
                    "Error opening file and Zarr format cannot be determined"
                    if format_version is None
                    else "Error opening file."
                )
                errors.append(
                    ValidationResult(
                        id="zarr.cannot_open",
                        origin=origin_internal_zarr,
                        scope=Scope.FILE,
                        origin_result=e,
                        severity=Severity.ERROR,
                        message=message,
                        path=self.filepath,
                    )
                )
                data = None
            if isinstance(data, zarr.Group) and _is_empty_group(self.filetree):
                errors.append(
                    ValidationResult(
                        origin=ORIGIN_VALIDATION_DANDI_ZARR,
                        severity=Severity.ERROR,
                        id="dandi_zarr.empty_group",
                        scope=Scope.FILE,
                        path=self.filepath,
                        message="Zarr group is empty.",
                    )
                )
        return errors + self._get_content_validation_errors(
            schema_version=schema_version,
            devel_debug=devel_debug,
            missing_file_content=missing_file_content,
        )

    def _get_content_validation_errors(
        self,
        schema_version: str | None,
        devel_debug: bool,
        missing_file_content: MissingFileContent | None,
    ) -> list[ValidationResult]:
        """
        Validate the asset's metadata, or, if the Zarr is an NWB file, the NWB
        file, as `NWBAsset` does
        """
        kwargs: dict[str, Any] = {
            "schema_version": schema_version,
            "devel_debug": devel_debug,
        }
        problem: str | None = None
        if self._read_as_nwb:
            if missing_file_content != MissingFileContent.only_non_data:
                # Avoid heavy import by importing within function:
                from dandi.pynwb_utils import get_nwb_zarr_reading_problem

                problem = get_nwb_zarr_reading_problem(self.filepath)
            if problem is None:
                return NWBAsset.get_validation_errors(
                    self, missing_file_content=missing_file_content, **kwargs
                )
        errors = super().get_validation_errors(
            missing_file_content=missing_file_content, **kwargs
        )
        if problem is not None:
            errors.append(
                ValidationResult(
                    origin=ORIGIN_VALIDATION_DANDI_ZARR,
                    severity=Severity.ERROR,
                    id="dandi_zarr.nwb_unreadable",
                    scope=Scope.FILE,
                    path=self.filepath,
                    message=f"Cannot validate NWB file stored as Zarr: {problem}",
                )
            )
        return errors

    def _is_too_deep(self) -> bool:
        """
        Whether a file in the Zarr is more than `MAX_ZARR_DEPTH` directories
        deep, counting all chunks of an array as files directly in its
        directory

        The chunk keys of an array span as many directories as it has
        dimensions (plus one, ``c``) with Zarr v3's default encoding (e.g.
        ``data/c/1/0``), or with ``"/"`` as dimension separator in Zarr v2,
        and so do not tell how deep the Zarr hierarchy is.  Hence the depth of
        an array's chunks is not counted, and arrays are not even listed
        (which spares listing their chunks).
        """
        dirs = [self.filetree]
        while dirs:
            d = dirs.pop()
            # A file in d has len(d.parts) + 1 parts
            too_deep = len(d.parts) >= MAX_ZARR_DEPTH
            if _is_zarr_array_dir(d.filepath):
                # Holds its metadata file, and its chunks count as files in it
                if too_deep:
                    return True
                continue
            entries = list(d.iterdir())
            subdirs = [e for e in entries if e.is_dir()]
            if too_deep and len(subdirs) < len(entries):
                return True
            dirs.extend(subdirs)
        return False

    def iter_upload(
        self,
        dandiset: RemoteDandiset,
        metadata: dict[str, Any],
        jobs: int | None = None,
        replacing: RemoteAsset | None = None,
        zarr_mode: ZarrMode = "full",  # type: ignore[assignment]
    ) -> Iterator[dict]:
        """
        Upload the Zarr directory as an asset with the given metadata to the
        given Dandiset, returning a generator of status `dict`\\s.

        :param RemoteDandiset dandiset:
            the Dandiset to which the Zarr will be uploaded
        :param dict metadata:
            Metadata for the uploaded asset.  The "path" field will be set to
            the value of the instance's ``path`` attribute if no such field is
            already present.
        :param int jobs: Number of threads to use for uploading; defaults to 5
        :param RemoteAsset replacing:
            If set, replace the given asset, which must have the same path as
            the new asset; if the old asset is a Zarr, the Zarr will be updated
            & reused for the new asset, unless the local Zarr differs from it
            and it is published and thus immutable, in which case a new Zarr
            with the same name is created for the new asset
        :returns:
            A generator of `dict`\\s containing at least a ``"status"`` key.
            Upon successful upload, the last `dict` will have a status of
            ``"done"`` and an ``"asset"`` key containing the resulting
            `RemoteAsset`.  If the local Zarr is bit-identical to the remote
            (nothing to upload or delete), the terminal status is instead
            ``"skipped"`` with a ``"message"`` of ``"identical"`` and the same
            ``"asset"`` key.  If the server deferred ingestion, the terminal
            ``"message"`` says so.
        """
        asset_path = metadata.setdefault("path", self.path)
        set_asset_schema_key(metadata)
        client = dandiset.client
        lgr.debug("%s: Producing asset", asset_path)
        yield {"status": "producing asset"}

        def mkzarr() -> str:
            try:
                r = client.post(
                    "/zarr/",
                    json={"name": asset_path, "dandiset": dandiset.identifier},
                )
            except requests.HTTPError as e:
                # dandi-archive >= 1.0.0 rejects a duplicate with the DRF
                # "unique set" error
                # (https://github.com/dandi/dandi-archive/pull/2589), but still
                # answers "Zarr already exists" if it loses a race to a
                # concurrent creation, as older versions always do; both must
                # stay.
                if e.response is not None and (
                    "Zarr already exists" in e.response.text
                    or "dandiset, name must make a unique set" in e.response.text
                ):
                    lgr.warning(
                        "%s: Found pre-existing Zarr at same path not"
                        " associated with any asset; reusing",
                        asset_path,
                    )
                    # Published Zarrs are immutable and, on servers which
                    # allow publishing Dandisets with Zarrs
                    # (https://github.com/dandi/dandi-archive/pull/3006), any
                    # number of them may share the name with the one
                    # unpublished Zarr, which is the one to reuse.  Servers
                    # without that feature ignore the "published" parameter
                    # and have at most one Zarr of a given name.
                    (old_zarr,) = client.paginate(
                        "/zarr/",
                        params={
                            "dandiset": dandiset.identifier,
                            "name": asset_path,
                            "published": "false",
                        },
                    )
                    zarr_id = old_zarr["zarr_id"]
                else:
                    raise
            else:
                zarr_id = r["zarr_id"]
            assert isinstance(zarr_id, str)
            return zarr_id

        # Whether the Zarr of the asset being replaced is used for the upload,
        # in which case it could turn out to be published, i.e. immutable
        reusing_zarr = False
        if replacing is not None:
            lgr.debug("%s: Replacing pre-existing asset", asset_path)
            if isinstance(replacing, RemoteZarrAsset):
                lgr.debug(
                    "%s: Pre-existing asset is a Zarr; reusing & updating", asset_path
                )
                zarr_id = replacing.zarr
                reusing_zarr = True
            else:
                lgr.debug(
                    "%s: Pre-existing asset is not a Zarr; minting new Zarr", asset_path
                )
                zarr_id = mkzarr()
            r = client.put(
                replacing.api_path,
                json={"metadata": metadata, "zarr_id": zarr_id},
            )
        else:
            lgr.debug("%s: Minting new Zarr", asset_path)
            zarr_id = mkzarr()
            r = client.post(
                f"{dandiset.version_api_path}assets/",
                json={"metadata": metadata, "zarr_id": zarr_id},
            )
        a = RemoteAsset.from_data(dandiset, r)
        assert isinstance(a, RemoteZarrAsset)

        def replace_published_zarr() -> Generator[dict, None, bool]:
            """
            If the Zarr about to be modified is published, mint a new Zarr
            with the same name, point the asset at it, report that, and
            return true.  Return false if the Zarr can be modified in place.
            Only the first call checks.  In patch mode, a published Zarr is an
            `UploadError`.
            """
            nonlocal a, zarr_id, reusing_zarr
            if not reusing_zarr:
                # Freshly minted, or found unpublished by mkzarr()
                return False
            reusing_zarr = False
            if not _is_published_zarr(client, zarr_id):
                return False
            if zarr_mode == "patch":
                raise UploadError(
                    f"{asset_path}: Zarr {zarr_id} is published and can no"
                    " longer be modified.  Changes must be uploaded as a new"
                    " Zarr, which requires the full local copy: rerun without"
                    " --zarr-mode=patch."
                )
            lgr.info(
                "%s: Zarr %s is published and can no longer be modified;"
                " uploading as a new Zarr",
                asset_path,
                zarr_id,
            )
            zarr_id = mkzarr()
            a = RemoteAsset.from_data(
                dandiset,
                client.put(a.api_path, json={"metadata": metadata, "zarr_id": zarr_id}),
            )
            assert isinstance(a, RemoteZarrAsset)
            yield {
                "status": "producing asset",
                "message": "remote Zarr is published; uploading as new",
            }
            return True

        mismatched = True
        first_run = True
        unchanged = False
        # Until when the server deferred ingesting the Zarr, if it did
        deferred_until: str | None = None
        # Whether the server had yet to ingest a Zarr with nothing to upload
        ingestion_pending = False

        def ingest(finalize: bool) -> Generator[dict, None, bool]:
            """
            Wait for the server to ingest the Zarr, after finalizing it if
            ``finalize`` is true, and verify its checksum against the local
            one.  Returns whether they mismatch.
            """
            nonlocal deferred_until
            # `a` is replaced upon finding its Zarr published
            assert isinstance(a, RemoteZarrAsset)
            lgr.debug("%s: Waiting for server to calculate Zarr checksum", asset_path)
            yield {"status": "server calculating checksum"}
            if finalize:
                client.post(f"/zarr/{zarr_id}/finalize/")
            r = a.wait_for_ingestion()
            deferred_until = _zarr_ingestion_deferred_until(r)
            if zarr_mode == "patch":
                lgr.info(
                    "%s: Skipping local checksum verification (patch mode)",
                    asset_path,
                )
                return False
            our_checksum = str(zcc.process())
            if deferred_until is not None:
                lgr.debug(
                    "%s: Computing Zarr checksum from remote file listing", asset_path
                )
                remote_checksum = _remote_zarr_checksum(a)
                source = "remote file listing"
            else:
                remote_checksum = r["checksum"]
                source = "server"
            if our_checksum == remote_checksum:
                return False
            lgr.info(
                "%s: Asset checksum mismatch (local: %s; %s: %s); redoing upload",
                asset_path,
                our_checksum,
                source,
                remote_checksum,
            )
            yield {"status": "Checksum mismatch"}
            return True

        while mismatched:
            zcc = ZarrChecksumTree()
            old_zarr_entries: dict[str, RemoteZarrEntry] = {
                str(e): e for e in a.iterfiles()
            }
            total_size = 0
            to_upload = EntryUploadTracker()
            if old_zarr_entries:
                to_delete: list[RemoteZarrEntry] = []
                digesting: list[Future[tuple[LocalZarrEntry, str, bool]]] = []
                yield {"status": "comparing against remote Zarr"}
                with ThreadPoolExecutor(max_workers=jobs or 5) as executor:
                    for local_entry in self.iterfiles():
                        total_size += local_entry.size
                        try:
                            remote_entry = old_zarr_entries.pop(str(local_entry))
                        except KeyError:
                            for pp in local_entry.parents:
                                pps = str(pp)
                                if pps in old_zarr_entries:
                                    lgr.debug(
                                        "%s: Parent path %s of file %s"
                                        " corresponds to a remote file;"
                                        " deleting remote",
                                        asset_path,
                                        pps,
                                        local_entry,
                                    )
                                    to_delete.append(old_zarr_entries.pop(pps))
                                    break
                            else:
                                eprefix = str(local_entry) + "/"
                                sub_e = [
                                    (k, v)
                                    for k, v in old_zarr_entries.items()
                                    if k.startswith(eprefix)
                                ]
                                if sub_e:
                                    lgr.debug(
                                        "%s: Path %s of local file is a directory"
                                        " in remote Zarr; deleting remote",
                                        asset_path,
                                        local_entry,
                                    )
                                    for k, v in sub_e:
                                        old_zarr_entries.pop(k)
                                        to_delete.append(v)
                            lgr.debug(
                                "%s: Path %s not present in remote Zarr; uploading",
                                asset_path,
                                local_entry,
                            )
                            to_upload.register(local_entry)
                        else:
                            digesting.append(
                                executor.submit(
                                    _cmp_digests,
                                    asset_path,
                                    local_entry,
                                    remote_entry.digest.value,
                                )
                            )
                    for dgstfut in as_completed(digesting):
                        try:
                            item = dgstfut.result()
                        except Exception:
                            for d in digesting:
                                d.cancel()
                            raise
                        else:
                            local_entry, local_digest, differs = item
                            if differs:
                                to_upload.register(local_entry, local_digest)
                            else:
                                zcc.add_leaf(
                                    Path(str(local_entry)),
                                    local_entry.size,
                                    local_digest,
                                )
                # Refine the "exists - checking" message set by
                # check_replace_asset (see #1893): describe what will actually
                # change, or short-circuit to a "skipped" terminal state when
                # nothing will.
                n_add = len(to_upload.fresh_entries)
                n_modify = len(to_upload.digested_entries)
                n_delete = len(to_delete) + (
                    len(old_zarr_entries) if zarr_mode == "full" else 0
                )
                if n_add == 0 and n_modify == 0 and n_delete == 0:
                    if not first_run:
                        # The previous pass ended in a checksum mismatch, yet
                        # no entry differs, so another pass would not change
                        # anything either
                        _raise_unresolvable_checksum_mismatch(asset_path)
                    zarr_info = client.get(f"/zarr/{zarr_id}/")
                    status = zarr_info["status"]
                    deferred_until = _zarr_ingestion_deferred_until(zarr_info)
                    if status not in ("Complete", "Pending") and deferred_until is None:
                        # An earlier upload was finalized, but the server has
                        # not ingested the Zarr yet.  This run did not start
                        # that ingestion and cannot restart it, so do not wait
                        # for it: the task doing it may have been lost.
                        lgr.warning(
                            "%s: Remote Zarr matches local, but the server has"
                            " not finished ingesting it (status: %s)",
                            asset_path,
                            status,
                        )
                        ingestion_pending = True
                    if status != "Pending":
                        mismatched = False
                        unchanged = True
                        break
                    # The remote entries match, but an earlier upload ended
                    # before finalizing the Zarr
                    lgr.info(
                        "%s: Remote Zarr matches local but was not finalized;"
                        " finalizing",
                        asset_path,
                    )
                    mismatched = yield from ingest(finalize=True)
                    first_run = False
                    continue
                if (yield from replace_published_zarr()):
                    # Start over, now against the new, empty Zarr
                    continue
                bytes_add = sum(e.size for e in to_upload.fresh_entries)
                bytes_modify = sum(it.size for it in to_upload.digested_entries)
                clauses = []
                if n_add:
                    clauses.append(
                        f"adding {pluralize(n_add, 'file')}"
                        f" ({naturalsize(bytes_add)})"
                    )
                if n_modify:
                    clauses.append(
                        f"modifying {pluralize(n_modify, 'file')}"
                        f" ({naturalsize(bytes_modify)})"
                    )
                if n_delete:
                    clauses.append(f"deleting {pluralize(n_delete, 'file')}")
                yield {"status": "planning upload", "message": ", ".join(clauses)}
                if to_delete:
                    yield from _rmfiles(
                        asset=a,
                        entries=to_delete,
                        status="deleting conflicting remote files",
                    )
            else:
                yield from replace_published_zarr()
                yield {"status": "traversing local Zarr"}
                for local_entry in self.iterfiles():
                    total_size += local_entry.size
                    to_upload.register(local_entry)
            yield {"status": "initiating upload", "size": total_size}
            lgr.debug("%s: Beginning upload", asset_path)
            changed = False
            with (
                RESTFullAPIClient("http://nil.nil") as storage,
                closing(to_upload.get_items()) as upload_items,
            ):
                bytes_uploaded = 0
                for i, items in enumerate(
                    chunked(upload_items, ZARR_UPLOAD_BATCH_SIZE), start=1
                ):
                    # Items to upload in this batch (may be retried e.g. due to
                    # 403 errors because of timed-out upload URLs)
                    items_to_upload = list(items)
                    max_retries = 5
                    retry_count = 0
                    current_jobs = jobs or 5
                    # Add all items to checksum tree (only done once)
                    for it in items_to_upload:
                        zcc.add_leaf(Path(it.entry_path), it.size, it.digest)

                    while items_to_upload and retry_count <= max_retries:
                        # Prepare upload requests for current items
                        uploading = [it.upload_request() for it in items_to_upload]

                        if retry_count == 0:
                            lgr.debug(
                                "%s: Uploading Zarr file batch #%d (%s)",
                                asset_path,
                                i,
                                pluralize(len(uploading), "file"),
                            )
                        else:
                            lgr.debug(
                                "%s: Retrying %s from batch #%d (attempt %d/%d)",
                                asset_path,
                                pluralize(len(uploading), "file"),
                                i,
                                retry_count,
                                max_retries,
                            )

                        # Get signed URLs for items
                        r = client.post(f"/zarr/{zarr_id}/files/", json=uploading)

                        # Upload files in parallel
                        with ThreadPoolExecutor(max_workers=current_jobs) as executor:
                            futures = [
                                executor.submit(
                                    _upload_zarr_file,
                                    storage_session=storage,
                                    dandiset=dandiset,
                                    upload_url=signed_url,
                                    item=it,
                                )
                                for (signed_url, it) in zip(r, items_to_upload)
                            ]

                            changed = True
                            retry_items = []
                            failed_items = []

                            for fut in as_completed(futures):
                                result = fut.result()

                                if result.status == UploadStatus.SUCCESS:
                                    bytes_uploaded += result.size
                                    yield {
                                        "status": "uploading",
                                        "progress": 100
                                        * bytes_uploaded
                                        / to_upload.total_size,
                                        "current": bytes_uploaded,
                                    }
                                elif result.status == UploadStatus.RETRY_NEEDED:
                                    retry_items.append(result.item)
                                else:
                                    assert result.status == UploadStatus.FAILED
                                    failed_items.append((result.item, result.error))

                            # Handle failed items (non-403 errors)
                            if failed_items:
                                _handle_failed_items_and_raise(
                                    executor, failed_items, futures
                                )

                            # Prepare for next iteration with retry items
                            if items_to_upload := retry_items:
                                retry_count += 1
                                current_jobs = max(1, math.ceil(current_jobs / 2))
                                if retry_count <= max_retries:
                                    lgr.info(
                                        "%s: %s got 403 errors, requesting new URLs"
                                        " (attempt %d/%d, workers: %d)",
                                        asset_path,
                                        pluralize(len(items_to_upload), "file"),
                                        retry_count,
                                        max_retries,
                                        current_jobs,
                                    )
                                    # Exponential backoff with jitter before retry
                                    sleep(
                                        min(2**retry_count * 5, 120)
                                        + random.uniform(0, 5)
                                    )

                    # Check if we exhausted retries
                    if items_to_upload:
                        nfiles_str = pluralize(len(items_to_upload), "file")
                        raise UploadError(
                            f"{asset_path}: failed to upload {nfiles_str} "
                            f"after {max_retries} retries due to repeated 403 errors"
                        )
                    lgr.debug("%s: Completing upload of batch #%d", asset_path, i)
            lgr.debug("%s: All files uploaded", asset_path)
            if zarr_mode == "full":
                old_zarr_files = list(old_zarr_entries.values())
                if old_zarr_files:
                    lgr.debug(
                        "%s: Deleting %s in remote Zarr not present locally",
                        asset_path,
                        pluralize(len(old_zarr_files), "file"),
                    )
                    yield from _rmfiles(
                        asset=a,
                        entries=old_zarr_files,
                        status="deleting extra remote files",
                    )
                    changed = True
            else:
                n_remote_only = len(old_zarr_entries)
                if n_remote_only:
                    lgr.info(
                        "%s: Skipping deletion of %s remote-only" " %s (patch mode)",
                        asset_path,
                        n_remote_only,
                        "file" if n_remote_only == 1 else "files",
                    )
            if changed:
                mismatched = yield from ingest(finalize=True)
            elif mismatched and not first_run:
                _raise_unresolvable_checksum_mismatch(asset_path)
            else:
                mismatched = False
                lgr.info("%s: No changes made to Zarr", asset_path)
            first_run = False
        lgr.debug(
            "%s: Out of the loop with mismatched=%r unchanged=%r first_run=%r",
            asset_path,
            mismatched,
            unchanged,
            first_run,
        )
        if deferred_until is not None:
            # The time is when the server retries at the earliest, and varies
            # between runs, so it is logged rather than put in the status
            # message, which the end-of-run summary aggregates
            lgr.info(
                "%s: Server deferred ingesting the Zarr, not before %s, as some"
                " of its upload URLs could still change it; no action is"
                " needed, the server ingests it on its own",
                asset_path,
                deferred_until,
            )
            deferral: str | None = "server ingestion deferred"
        elif ingestion_pending:
            deferral = "server ingestion pending"
        else:
            deferral = None
        if unchanged:
            lgr.info("%s: Zarr already matches remote; nothing to upload", asset_path)
            message = "identical" if deferral is None else f"identical; {deferral}"
            yield {"status": "skipped", "message": message, "asset": a}
        else:
            lgr.info("%s: Asset successfully uploaded", asset_path)
            done: dict[str, Any] = {"status": "done", "asset": a}
            if deferral is not None:
                done["message"] = deferral
            yield done


def _raise_unresolvable_checksum_mismatch(asset_path: str) -> NoReturn:
    """
    Fail an upload pass with nothing left to upload or delete, although the
    previous pass ended in a checksum mismatch.
    """
    lgr.error(
        "%s: Previous upload loop resulted in checksum mismatch,"
        " and no discrepancies between local and remote Zarr were found",
        asset_path,
    )
    raise RuntimeError("Unresolvable Zarr checksum mismatch")


def _remote_zarr_checksum(asset: RemoteZarrAsset) -> str:
    """Compute the DANDI Zarr checksum of a remote Zarr from its file listing."""
    tree = ZarrChecksumTree()
    for entry in asset.iterfiles():
        tree.add_leaf(Path(str(entry)), entry.size, entry.digest.value)
    return str(tree.process())


def _is_published_zarr(client: RESTFullAPIClient, zarr_id: str) -> bool:
    """
    Return whether the Zarr with the given ID is published, and hence can no
    longer be modified.

    dandi-archive instances which allow publishing Dandisets containing Zarrs
    (https://github.com/dandi/dandi-archive/pull/3006) report a ``published``
    flag for each Zarr.  Instances without that feature do not, and all their
    Zarrs are modifiable.  The absence of the flag need not be accounted for
    once all supported instances deploy that feature.
    """
    published = client.get(f"/zarr/{zarr_id}/").get("published")
    if published is None:
        lgr.debug(
            "Server does not report whether Zarr %s is published;"
            " assuming it is modifiable",
            zarr_id,
        )
    return bool(published)


def _handle_failed_items_and_raise(
    executor: ThreadPoolExecutor, failed_items: list, futures: list
) -> None:
    # Cancel any remaining futures
    for f in futures:
        f.cancel()
    executor.shutdown()

    # Log all failures
    for item, error in failed_items:
        lgr.error("Failed to upload %s (%d bytes): %s", item.filepath, item.size, error)

    # Summary diagnostics
    exc_counts = Counter(type(error).__name__ for _, error in failed_items)
    exc_summary = ", ".join(f"{k}: {v}" for k, v in exc_counts.most_common())
    lgr.error(
        "Upload failure summary: %d/%d files failed; exception types: {%s}%s",
        len(failed_items),
        len(futures),
        exc_summary,
        " (systematic — all same exception type)" if len(exc_counts) == 1 else "",
    )

    # Raise the first error
    raise failed_items[0][1]


def _upload_zarr_file(
    storage_session: RESTFullAPIClient,
    dandiset: RemoteDandiset,
    upload_url: str,
    item: UploadItem,
) -> UploadResult:
    """Upload a single Zarr file and return the result status."""
    try:
        headers = {"Content-MD5": item.base64_digest}
        if item.content_type is not None:
            headers["Content-Type"] = item.content_type

        # TODO: Replace below implementation with this once LINC signs the
        # header for embargoed Zarrs, as dandi-archive >= 0.12.14 does
        # (https://github.com/dandi/dandi-archive/pull/2503).  DANDI and EMBER
        # do; LINC (a fork of dandi-archive 0.3.115) does not, and accepts
        # embargoed Zarrs without it.
        # if dandiset.embargo_status == EmbargoStatus.EMBARGOED:
        #     # Technically, a header can be specified more than once.
        #     # Join all together just in case.
        #     signed_headers = ";".join(
        #         urllib.parse.parse_qs(upload_url).get("X-Amz-SignedHeaders", [])
        #     ).split(";")
        #     # Check that the tagging header is present, and error if not. If not present, it will
        #     # error either way, but error from AWS would be much less specific
        #     # and hard to decipher
        #     if "x-amz-tagging" not in signed_headers:
        #         raise ValueError(
        #             "'x-amz-tagging' header not included in embargoed pre-signed URL"
        #         )

        # Technically, a header can be specified more than once. Join all together just in case.
        signed_headers = ";".join(
            urllib.parse.parse_qs(upload_url).get("X-Amz-SignedHeaders", [])
        ).split(";")
        if "x-amz-tagging" in signed_headers:
            headers["x-amz-tagging"] = "embargoed=true"

        with item.filepath.open("rb") as fp:
            storage_session.put(
                upload_url,
                data=fp,
                json_resp=False,
                retry_if=_retry_zarr_file,
                headers=headers,
                timeout=(60, 7200),
            )
    except requests.HTTPError as e:
        post_upload_size_check(item.filepath, item.size, True)
        # Check if this is a 403 error that we should retry with a new URL
        if e.response is not None and e.response.status_code == 403:
            lgr.debug(
                "Got 403 error uploading %s (%d bytes), will retry with new URL: %s",
                item.filepath,
                item.size,
                str(e),
            )
            return UploadResult(item=item, status=UploadStatus.RETRY_NEEDED, error=e)
        else:
            lgr.warning(
                "HTTP error uploading %s (%d bytes): %s",
                item.filepath,
                item.size,
                e,
            )
            return UploadResult(item=item, status=UploadStatus.FAILED, error=e)
    except Exception as e:
        post_upload_size_check(item.filepath, item.size, True)
        lgr.warning(
            "Error uploading %s (%d bytes): %s: %s",
            item.filepath,
            item.size,
            type(e).__name__,
            e,
        )
        return UploadResult(item=item, status=UploadStatus.FAILED, error=e)
    else:
        post_upload_size_check(item.filepath, item.size, False)
        return UploadResult(item=item, status=UploadStatus.SUCCESS, size=item.size)


def _retry_zarr_file(r: requests.Response) -> bool:
    return (
        # Some sort of filesystem hiccup can cause requests to be unable to get the
        # filesize, leading to it falling back to "chunked" transfer encoding,
        # which S3 doesn't support.
        r.status_code == 501
        and "header you provided implies functionality that is not implemented"
        in r.text
    ) or (
        # Network issue or rate limiting can cause a timeout, which results in a 400.
        # Case: https://github.com/dandi/dandi-cli/issues/1662
        r.status_code == 400
        and "was not read from or written to within the timeout period" in r.text
    )


@dataclass
class EntryUploadTracker:
    """
    Class for keeping track of `LocalZarrEntry` instances to upload

    :meta private:
    """

    total_size: int = 0
    digested_entries: list[UploadItem] = field(default_factory=list)
    fresh_entries: list[LocalZarrEntry] = field(default_factory=list)

    def register(self, e: LocalZarrEntry, digest: str | None = None) -> None:
        if digest is not None:
            self.digested_entries.append(UploadItem.from_entry(e, digest))
        else:
            self.fresh_entries.append(e)
        self.total_size += e.size

    @staticmethod
    def _mkitem(e: LocalZarrEntry) -> UploadItem:
        # Avoid heavy import by importing within function:
        from dandi.support.digests import md5file_nocache

        digest = md5file_nocache(e.filepath)
        return UploadItem.from_entry(e, digest)

    def get_items(self, jobs: int = 5) -> Generator[UploadItem, None, None]:
        # Note: In order for the ThreadPoolExecutor to be closed if an error
        # occurs during upload, the method must be used like this:
        #
        #     with contextlib.closing(to_upload.get_items()) as upload_items:
        #         for item in upload_items:
        #             ...
        yield from self.digested_entries
        if not self.fresh_entries:
            return
        with ThreadPoolExecutor(max_workers=jobs) as executor:
            futures = [executor.submit(self._mkitem, e) for e in self.fresh_entries]
            for fut in as_completed(futures):
                try:
                    yield fut.result()
                # Use BaseException to also catch GeneratorExit thrown by
                # closing()
                except BaseException:
                    for f in futures:
                        f.cancel()
                    raise


@dataclass
class UploadItem:
    """:meta private:"""

    entry_path: str
    filepath: Path
    digest: str
    size: int
    content_type: str | None

    @classmethod
    def from_entry(cls, e: LocalZarrEntry, digest: str) -> UploadItem:
        # JSON metadata files. ``.zarray`` / ``.zattrs`` / ``.zgroup`` /
        # ``.zmetadata`` are the V2 names; ``zarr.json`` is the V3 name (a
        # single file per group/array containing all metadata).
        if e.name in {".zarray", ".zattrs", ".zgroup", ".zmetadata", "zarr.json"}:
            try:
                with e.filepath.open("rb") as fp:
                    json.load(fp)
            except Exception:
                content_type = None
            else:
                content_type = "application/json"
        else:
            content_type = None
        size = pre_upload_size_check(e.filepath)
        if size > S3_MAX_SINGLE_PART_UPLOAD:
            raise ValueError(
                f"Zarr chunk {e.filepath} is {size / 1024**3:.2f} GiB,"
                f" exceeding the S3 single-part upload limit of"
                f" {S3_MAX_SINGLE_PART_UPLOAD / 1024**3:.0f} GiB."
                f" Multipart upload for zarr chunks is not yet supported."
            )
        return cls(
            entry_path=str(e),
            filepath=e.filepath,
            digest=digest,
            size=size,
            content_type=content_type,
        )

    @property
    def base64_digest(self) -> str:
        return b64encode(bytes.fromhex(self.digest)).decode("us-ascii")

    def upload_request(self) -> dict[str, str | None]:
        return {"path": self.entry_path, "base64md5": self.base64_digest}


def _cmp_digests(
    asset_path: str, local_entry: LocalZarrEntry, remote_digest: str
) -> tuple[LocalZarrEntry, str, bool]:
    # Avoid heavy import by importing within function:
    from dandi.support.digests import md5file_nocache

    local_digest = md5file_nocache(local_entry.filepath)
    if local_digest != remote_digest:
        lgr.debug(
            "%s: Path %s in Zarr differs from local file; re-uploading",
            asset_path,
            local_entry,
        )
        return (local_entry, local_digest, True)
    else:
        lgr.debug("%s: File %s already on server; skipping", asset_path, local_entry)
        return (local_entry, local_digest, False)


def _rmfiles(
    asset: RemoteZarrAsset, entries: list[RemoteZarrEntry], status: str
) -> Iterator[dict]:
    # Do the batching outside of the rmfiles() method so that we can report
    # progress on the completion of each batch
    yield {
        "status": status,
        "progress": 0,
        "current": 0,
    }
    deleted = 0
    for ents in chunked(entries, ZARR_DELETE_BATCH_SIZE):
        asset.rmfiles(ents, reingest=False)
        deleted += len(ents)
        yield {
            "status": status,
            "progress": deleted / len(entries) * 100,
            "current": deleted,
        }
