from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
import json
from pathlib import Path
from threading import Lock
from typing import Any
import weakref

from dandischema.models import (
    BareAsset,
    StandardsType,
    bids_standard,
    ome_ngff_standard,
)

import dandi
from dandi.bids_validator_deno import bids_validate

from .bases import (
    _SCHEMA_BAREASSET_HAS_DATASTANDARD,
    DandiFile,
    GenericAsset,
    LocalFileAsset,
    NWBAsset,
    _add_data_standard,
)
from .zarr import ZarrAsset
from ..consts import ZARR_MIME_TYPE, dandiset_metadata_file
from ..metadata.core import add_common_metadata, prepare_metadata
from ..misctypes import Digest
from ..support.bids_schema import get_bids_schema_path
from ..validate._types import (
    ORIGIN_VALIDATION_DANDI_LAYOUT,
    MissingFileContent,
    Scope,
    Severity,
    Standard,
    ValidationResult,
)

try:
    from dandischema.models import hed_standard  # type: ignore[attr-defined]
except ImportError:
    # TODO: import together with the above once min dandischema >= 0.15.0
    hed_standard = {}  # type: ignore[no-redef]

lgr = dandi.get_logger()

BIDS_ASSET_ERRORS = ("BIDS.NON_BIDS_PATH_PLACEHOLDER",)
BIDS_DATASET_ERRORS = ("BIDS.MANDATORY_FILE_MISSING_PLACEHOLDER",)


def _load_dataset_description(filepath: Path) -> dict[str, Any] | None:
    """
    Return the content of a :file:`dataset_description.json` file, or `None` if
    it cannot be read or is not a JSON object
    """
    try:
        content = json.loads(filepath.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return content if isinstance(content, dict) else None


def bids_dataset_description_problem(filepath: Path) -> str | None:
    """
    Return why the :file:`dataset_description.json` file at ``filepath`` does
    not mark a BIDS dataset, or `None` if it does

    It marks one if it is a JSON object with a ``"BIDSVersion"`` field, which may
    still be invalid (e.g., empty), or if it is not valid JSON but contains
    ``"BIDSVersion"`` (e.g., a trailing comma), for the BIDS validator to report
    on.

    Parameters
    ----------
    filepath : Path
        The path to the :file:`dataset_description.json` file

    Returns
    -------
    str | None
        `None` if the file marks a BIDS dataset, the reason otherwise, e.g., that
        it cannot be read (as a symlink to annexed content which is not present)
    """
    try:
        raw = filepath.read_bytes()
    except OSError:
        return "cannot be read"
    try:
        content = json.loads(raw.decode("utf-8-sig"))
    except ValueError:
        return None if b"BIDSVersion" in raw else 'is not valid JSON with "BIDSVersion"'
    if isinstance(content, dict) and "BIDSVersion" in content:
        return None
    return 'has no "BIDSVersion" field'


def is_bids_dataset_description(filepath: Path) -> bool:
    """
    Whether there is a :file:`dataset_description.json` file at ``filepath``
    marking a BIDS dataset; see `bids_dataset_description_problem()`
    """
    return bids_dataset_description_problem(filepath) is None


def _get_hed_data_standard(hed_version: Any) -> StandardsType:
    """HED ``StandardsType`` for ``HEDVersion`` of ``dataset_description.json``

    ``HEDVersion`` is a string or a list of strings, each either
    ``[prefix:]version`` for the HED standard schema or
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


@dataclass
class BIDSDatasetDescriptionAsset(LocalFileAsset):
    """
    .. versionadded:: 0.46.0

    The :file:`dataset_description.json` file for a BIDS dataset, used to
    perform operations on the dataset as a whole
    """

    #: A list of all other assets in the dataset
    dataset_files: list[BIDSAsset] = field(default_factory=list)

    #: The BIDS schema to validate the dataset against and to extract the metadata
    #: of its assets by: a tag of a BIDS release (e.g., ``"v1.10.0"``),
    #: ``"stable"``, ``"latest"``, or the URL of a JSON schema.  It is fetched,
    #: cached, and given to both bids-validator-deno and bidsschematools (see
    #: `dandi.support.bids_schema.get_bids_schema_path()`).  If `None`, the
    #: schema in the :envvar:`BIDS_SCHEMA` environment variable, if any, else
    #: the schema each of them is bundled with.
    #:
    #: .. versionadded:: 0.86.0
    bids_schema: str | None = None

    #: A list of all the validation results pertaining to the containing dataset
    #: as a BIDS dataset populated by `_validate()`
    _dataset_errors: list[ValidationResult] | None = None

    #: A list of validation error messages for individual assets in the
    #: dataset, keyed by `bids_path` properties; populated by `_validate()`
    _asset_errors: defaultdict[str, list[ValidationResult]] | None = None

    #: Asset metadata for individual assets in the dataset, keyed by
    #: `bids_path` properties; populated by `_get_metadata()`
    _asset_metadata: defaultdict[str, BareAsset] | None = None

    #: Version of BIDS used in the validation, as given in the validation results
    #: (not necessarily the same as the value of the `"BIDSVersion"` field in the
    #: represented `dataset_description.json` file);
    #: populated by `_validate()`
    #: In future this might be removed and the information included in the
    #: BareAsset via dandischema.
    _validation_bids_version: str | None = None

    #: Threading lock needed in case multiple assets are validated in parallel
    #: during upload
    _lock: Lock = field(init=False, default_factory=Lock, repr=False, compare=False)

    @property
    def is_bids(self) -> bool:
        return True

    @property
    def bids_root(self) -> Path:
        """
        The directory on the filesystem in which the BIDS dataset is located
        """
        return self.filepath.parent

    @property
    def bids_version(self) -> str | None:
        """
        The version of BIDS the dataset declares, i.e., the value of the
        ``"BIDSVersion"`` field in the represented :file:`dataset_description.json`
        file; `None` if the file cannot be read or the field is missing, empty, or
        not a string

        Note
        ----
            This value is not necessarily the version of BIDS used in validation;
            see `get_validation_bids_version()`.

        .. versionchanged:: 0.83.0
            The declared version, rather than the version of BIDS used in
            validation, which was always `None` with the deno-compiled BIDS
            validator
        """
        content = _load_dataset_description(self.filepath) or {}
        v = content.get("BIDSVersion")
        return v if isinstance(v, str) and v else None

    def get_validation_bids_version(self) -> str | None:
        """
        The version of BIDS used in validation of the dataset

        The validator reports only the version of the BIDS schema it used, so the
        version of BIDS is looked up for it; see
        https://github.com/bids-standard/bids-validator/issues/10.  If that fails,
        or the validation produced no results to take it from, `bids_version`, the
        version the dataset declares, is assumed.
        """
        self._validate()
        return self._validation_bids_version or self.bids_version

    def _get_schema_path(self) -> Path | None:
        """
        The path to the local copy of the BIDS schema requested for the dataset, or
        `None` if none is requested

        Raises
        ------
        BIDSSchemaUnavailableError
            If the requested schema cannot be obtained
        """
        # TODO: unify the schema of both validators also when none is requested:
        #  the schemas they are bundled with may differ, and so may their results.
        return get_bids_schema_path(self.bids_schema)

    def _get_metadata(self) -> None:
        """
        Get metadata for all assets in the dataset

        This populates `self._asset_metadata`
        """
        with self._lock:
            if self._asset_metadata is None:
                # Import here to avoid circular import
                from dandi.validate._core import validate_bids

                # === Validate the dataset using bidsschematools ===
                #   This is done to obtain the metadata for each asset in the dataset
                results = validate_bids(
                    self.bids_root, schema_path=self._get_schema_path()
                )
                # Don't apply eta-reduction to the lambda, as mypy needs to be
                # assured that defaultdict's argument takes no parameters.
                self._asset_metadata = defaultdict(
                    lambda: BareAsset.model_construct()  # type: ignore[call-arg]
                )
                for result in results:
                    if result.id == "BIDS.MATCH":
                        assert result.path
                        bids_path = result.path.relative_to(self.bids_root).as_posix()
                        assert result.metadata is not None
                        self._asset_metadata[bids_path] = prepare_metadata(
                            result.metadata
                        )

    def _validate(self) -> None:
        with self._lock:
            if self._dataset_errors is None:

                # Obtain BIDS validation results of the entire dataset through the
                # deno-compiled BIDS validator
                schema_path = self._get_schema_path()
                v_results = bids_validate(
                    self.bids_root,
                    schema=schema_path.as_uri() if schema_path is not None else None,
                )

                # Validation results from the deno BIDS validator with an additional
                # hint, represented as a `ValidationResult` object, following
                # each `dandiset.yaml` error, suggesting to add the `dandiset.yaml` file
                # to `.bidsignore`.
                v_results_extended: list[ValidationResult] = []

                for result in v_results:
                    v_results_extended.append(result)
                    if (
                        result.path is not None
                        and result.dataset_path is not None
                        and result.path.relative_to(result.dataset_path).as_posix()
                        == dandiset_metadata_file
                    ):
                        hint = ValidationResult(
                            id="DANDI.BIDSIGNORE_DANDISET_YAML",
                            origin=ORIGIN_VALIDATION_DANDI_LAYOUT,
                            scope=Scope.DATASET,
                            origin_result=result,
                            severity=Severity.HINT,
                            dandiset_path=result.dandiset_path,
                            dataset_path=result.dataset_path,
                            path=result.path,
                            message=(
                                f"Consider creating or updating a `.bidsignore` file "
                                f"in the root of your BIDS dataset to ignore "
                                f"`{dandiset_metadata_file}`. "
                                f"Add the following line to `.bidsignore`:\n"
                                f"{dandiset_metadata_file}"
                            ),
                        )
                        v_results_extended.append(hint)

                self._dataset_errors = v_results_extended

                # Categorized validation results related to individual assets by the
                # path of the asset in the BIDS dataset
                self._asset_errors = defaultdict(list)
                for result in self._dataset_errors:
                    if result.path is not None:
                        self._asset_errors[
                            result.path.relative_to(self.bids_root).as_posix()
                        ].append(result)

                # Obtain BIDS standard version from the validation results
                self._validation_bids_version = next(
                    (
                        r.origin.standard_version
                        for r in v_results
                        if r.origin.standard is Standard.BIDS
                        and r.origin.standard_version
                    ),
                    None,
                )

    def get_asset_errors(self, asset: BIDSAsset) -> list[ValidationResult]:
        """:meta private:"""
        self._validate()
        assert self._asset_errors is not None
        return self._asset_errors[asset.bids_path].copy()

    def get_asset_metadata(self, asset: BIDSAsset) -> BareAsset:
        """:meta private:"""
        self._get_metadata()
        assert self._asset_metadata is not None
        return self._asset_metadata[asset.bids_path]

    def get_validation_errors(
        self,
        schema_version: str | None = None,
        devel_debug: bool = False,
        missing_file_content: MissingFileContent | None = None,
    ) -> list[ValidationResult]:
        """
        Return all validation results for the containing dataset per the BIDS standard
        """
        self._validate()
        assert self._dataset_errors is not None
        return self._dataset_errors.copy()

    @cached_property
    def data_standards(self) -> tuple[StandardsType, StandardsType | None]:
        """
        BIDS standard with ``BIDSVersion``, and HED standard if ``HEDVersion``
        is declared, as read from the :file:`dataset_description.json` file

        :meta private:
        """
        try:
            with open(self.filepath, encoding="utf-8") as f:
                desc = json.load(f)
            if not isinstance(desc, dict):
                raise ValueError(f"expected a JSON object, got {type(desc).__name__}")
        except (OSError, ValueError) as e:
            lgr.warning("Failed to read %s: %s", self.filepath, e)
            desc = {}
        bids = dict(bids_standard)
        if (bids_version := desc.get("BIDSVersion")) is not None:
            bids["version"] = str(bids_version)
        hed = None
        if hed_version := desc.get("HEDVersion"):
            hed = _get_hed_data_standard(hed_version)
        return StandardsType(**bids), hed

    def get_metadata(
        self,
        digest: Digest | None = None,
        ignore_errors: bool = True,
    ) -> BareAsset:
        metadata = super().get_metadata(digest=digest, ignore_errors=ignore_errors)
        if _SCHEMA_BAREASSET_HAS_DATASTANDARD:
            for standard in self.data_standards:
                if standard is not None:
                    _add_data_standard(metadata, standard)
        return metadata


def _bids_combined_validation_errors(
    self: "BIDSAsset",
    format_cls: type[DandiFile],
    schema_version: str | None,
    devel_debug: bool,
    missing_file_content: MissingFileContent | None,
) -> list[ValidationResult]:
    return format_cls.get_validation_errors(
        self,
        schema_version,
        devel_debug,
        missing_file_content=missing_file_content,
    ) + BIDSAsset.get_validation_errors(self)


@dataclass
class BIDSAsset(LocalFileAsset):
    """
    .. versionadded:: 0.46.0

    Base class for non-:file:`dataset_description.json` assets in BIDS datasets
    """

    #: A weak reference to the :file:`dataset_description.json` file for the
    #: containing dataset.
    #:
    #: Users are advised to use `bids_dataset_description` to access the
    #: :file:`dataset_description.json` file instead.
    bids_dataset_description_ref: weakref.ref[BIDSDatasetDescriptionAsset]

    @property
    def is_bids(self) -> bool:
        return True

    @property
    def bids_dataset_description(self) -> BIDSDatasetDescriptionAsset:
        """
        The :file:`dataset_description.json` file for the containing dataset
        """
        bdd = self.bids_dataset_description_ref()
        assert bdd is not None
        return bdd

    @property
    def bids_root(self) -> Path:
        """
        The directory on the filesystem in which the BIDS dataset is located
        """
        return self.bids_dataset_description.bids_root

    @property
    def bids_path(self) -> str:
        """
        ``/``-separated path to the asset from the root of the BIDS dataset
        """
        return self.filepath.relative_to(self.bids_root).as_posix()

    def get_validation_errors(
        self,
        schema_version: str | None = None,
        devel_debug: bool = False,
        missing_file_content: MissingFileContent | None = None,
    ) -> list[ValidationResult]:
        return self.bids_dataset_description.get_asset_errors(self)

    def get_metadata(
        self,
        digest: Digest | None = None,
        ignore_errors: bool = True,
    ) -> BareAsset:
        return self.get_bids_metadata(digest)

    def get_bids_metadata(self, digest: Digest | None = None) -> BareAsset:
        """
        Return the metadata of the asset that comes from the BIDS dataset (its
        path, files such as :file:`participants.tsv`, and the BIDS version in
        :file:`dataset_description.json` as ``dataStandard``) only.

        Unlike `get_metadata()`, which subclasses override to also extract
        metadata from the content of the asset (e.g., `NWBBIDSAsset` from the
        NWB file), this never reads the content, so that the extraction of
        metadata from the content can use it without recursing.
        """
        metadata = self.bids_dataset_description.get_asset_metadata(self)
        start_time = end_time = datetime.now().astimezone()
        add_common_metadata(metadata, self.filepath, start_time, end_time, digest)
        metadata.path = self.path
        self._add_bids_data_standard(metadata)
        return metadata

    def _add_bids_data_standard(self, metadata: BareAsset) -> None:
        if _SCHEMA_BAREASSET_HAS_DATASTANDARD:
            bids, _ = self.bids_dataset_description.data_standards
            _add_data_standard(metadata, bids)

    def get_validation_bids_version(self) -> str | None:
        return self.bids_dataset_description.get_validation_bids_version()


class NWBBIDSAsset(BIDSAsset, NWBAsset):
    """
    .. versionadded:: 0.46.0

    An NWB file in a BIDS dataset
    """

    def get_validation_errors(
        self,
        schema_version: str | None = None,
        devel_debug: bool = False,
        missing_file_content: MissingFileContent | None = None,
    ) -> list[ValidationResult]:
        return _bids_combined_validation_errors(
            self, NWBAsset, schema_version, devel_debug, missing_file_content
        )

    def get_metadata(
        self,
        digest: Digest | None = None,
        ignore_errors: bool = True,
    ) -> BareAsset:
        bids_metadata = self.get_bids_metadata(digest)
        nwb_metadata = NWBAsset.get_metadata(self, digest, ignore_errors)
        metadata = BareAsset(
            **{
                **bids_metadata.model_dump(),
                **nwb_metadata.model_dump(exclude_none=True),
            }
        )
        # The dataStandard of the NWB metadata replaced the BIDS one
        self._add_bids_data_standard(metadata)
        return metadata


class ZarrBIDSAsset(ZarrAsset, BIDSAsset):
    """
    .. versionadded:: 0.46.0

    A Zarr directory in a BIDS dataset
    """

    def get_validation_errors(
        self,
        schema_version: str | None = None,
        devel_debug: bool = False,
        missing_file_content: MissingFileContent | None = None,
    ) -> list[ValidationResult]:
        return _bids_combined_validation_errors(
            self, ZarrAsset, schema_version, devel_debug, missing_file_content
        )

    def get_metadata(
        self,
        digest: Digest | None = None,
        ignore_errors: bool = True,
    ) -> BareAsset:
        metadata = self.get_bids_metadata(digest)
        metadata.encodingFormat = ZARR_MIME_TYPE
        if self.is_ome:
            _add_data_standard(metadata, StandardsType(**ome_ngff_standard))
        return metadata


class GenericBIDSAsset(BIDSAsset, GenericAsset):
    """
    .. versionadded:: 0.46.0

    An asset in a BIDS dataset that is not an NWB file, a Zarr directory, or a
    :file:`dataset_description.json` file.  Note that, unlike the non-BIDS
    classes, this includes video files.
    """

    def get_validation_errors(
        self,
        schema_version: str | None = None,
        devel_debug: bool = False,
        missing_file_content: MissingFileContent | None = None,
    ) -> list[ValidationResult]:
        return GenericAsset.get_validation_errors(
            self,
            schema_version,
            devel_debug,
            missing_file_content=missing_file_content,
        ) + BIDSAsset.get_validation_errors(self)
