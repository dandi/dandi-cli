"""Organize and structure NWB files according to DANDI conventions.

This module provides functionality for organizing neuroscience data files
according to DANDI's file organization schema. Features include:
- Automatic path generation from metadata
- BIDS-like subject/session organization
- Metadata-driven file naming
- Validation of organized paths
- Support for videos and generic files
"""

from __future__ import annotations

import binascii
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from copy import deepcopy
from enum import StrEnum
from functools import cache
import os
import os.path as op
from pathlib import Path, PurePosixPath
import posixpath
import re
import shlex
import traceback
import uuid

import ruamel.yaml

from . import get_logger
from .consts import NWB_ID_FIELDS, dandi_layout_fields, dandiset_metadata_file
from .dandiset import Dandiset
from .exceptions import OrganizeImpossibleError
from .support.git_inventory import GitInventory, git_inventory
from .support.identity import IdentityChecks, IdentityError, IdentityRules
from .support.inventory import (
    INVENTORY_MARKER,
    PublicInventory,
    archive_ids,
    checkout,
    sanitize_label,
    subject_key,
)
from .support.organize import annex_sha256, draft_recordings, matches_annex_key
from .utils import (
    AnyPath,
    Parallel,
    copy_file,
    delayed,
    ensure_datetime,
    find_files,
    flattened,
    is_url,
    load_jsonl,
    move_file,
    pluralize,
    yaml_load,
)
from .validate._types import (
    ORIGIN_VALIDATION_DANDI_LAYOUT,
    Scope,
    Severity,
    ValidationResult,
)

lgr = get_logger()


class FileOperationMode(StrEnum):
    DRY = "dry"
    SIMULATE = "simulate"
    COPY = "copy"
    MOVE = "move"
    HARDLINK = "hardlink"
    SYMLINK = "symlink"
    AUTO = "auto"

    def as_copy_mode(self) -> CopyMode:
        # Raises ValueError if the mode can't be mapped to a CopyMode
        return CopyMode(self.value)


class CopyMode(StrEnum):
    SYMLINK = "symlink"
    COPY = "copy"
    MOVE = "move"
    HARDLINK = "hardlink"

    def copy(self, old_path: AnyPath, new_path: AnyPath) -> None:
        if self is CopyMode.SYMLINK:
            os.symlink(old_path, new_path)
        elif self is CopyMode.HARDLINK:
            os.link(old_path, new_path)
        elif self is CopyMode.COPY:
            copy_file(old_path, new_path)
        elif self is CopyMode.MOVE:
            move_file(old_path, new_path)
        else:
            raise AssertionError(f"Unhandled CopyMode member: {self!r}")


class OrganizeInvalid(StrEnum):
    FAIL = "fail"
    WARN = "warn"


dandi_path = op.join("sub-{subject_id}", "{dandi_filename}")

#: How many per-file metadata errors `format_metadata_load_failures()` spells
#: out before deferring the rest to the log file
MAX_METADATA_ERRORS_SHOWN = 5


def format_metadata_load_failures(
    metadata_excs: Sequence[tuple[dict, tuple | None]], npaths: int
) -> str:
    """Compose an actionable message about files whose metadata failed to load.

    The message names each offending path together with the exception type and
    the exception's own message, and it says how to get at the full tracebacks,
    rather than only stating that they exist at DEBUG level.

    Parameters
    ----------
    metadata_excs : sequence of (dict, tuple or None)
        Pairs of a metadata record and, if loading it raised, a
        ``(exception class, exception message, traceback)`` tuple
    npaths : int
        Total number of paths that were considered

    Returns
    -------
    str
        A multi-line message suitable for logging at WARNING level
    """
    failures = [(m["path"], e) for m, e in metadata_excs if e]
    lines = [
        f"Failed to load metadata for {len(failures)} out of "
        f"{pluralize(npaths, 'file')}:"
    ]
    for path, exc in failures[:MAX_METADATA_ERRORS_SHOWN]:
        exc_message = str(exc[1]).strip() or "<no message>"
        lines.append(f"  {path}: {exc[0].__name__}: {exc_message}")
    if len(failures) > MAX_METADATA_ERRORS_SHOWN:
        lines.append(
            f"  ... and {len(failures) - MAX_METADATA_ERRORS_SHOWN} more, see the "
            "log file"
        )
    lines.append(
        "Full tracebacks are recorded in the log file whose location is reported "
        "at the end of this run.  To also see them on the console, re-run as "
        "'dandi --log-level DEBUG organize ...'."
    )
    return "\n".join(lines)


def filter_invalid_metadata_rows(metadata_rows):
    """Split into two lists - valid and invalid entries"""
    valid, invalid = [], []
    for row in metadata_rows:
        if list(row.keys()) == ["path"]:
            lgr.warning("Completely empty record for {path}".format(**row))
            invalid.append(row)
        elif row["nwb_version"] == "ERROR":
            lgr.warning("nwb_version is ERROR for {path}".format(**row))
            invalid.append(row)
        elif not row.get("subject_id", None):
            lgr.warning("subject_id is missing for {path}".format(**row))
            invalid.append(row)
        else:
            valid.append(row)
    return valid, invalid


# Subject labels are global. Other entities belong to one subject.
_LabelScope = tuple[str, str | None]
_ExistingLabels = dict[_LabelScope, dict[str, set[Path]]]


def create_unique_filenames_from_metadata(
    metadata: list[dict],
    required_fields: Sequence[str] | None = None,
    existing_labels: _ExistingLabels | None = None,
    lookup: Callable[[Path], dict] | None = None,
    *,
    identity_checks: IdentityRules | IdentityChecks = (),
    draft_ids: dict[Path, dict] | None = None,
) -> list[dict]:
    """Create unique filenames given metadata

    Parameters
    ----------
    metadata: list of dict
      List of metadata records
    required_fields: sequence of str, optional
      Names from `dandi_layout_fields` to consider `"required_if_not_empty"`
    existing_labels: dict, optional
      Labels already used in the names of files in the Dandiset, per entity, as
      returned by `get_existing_labels`.  An existing label produced from the
      same value by an older version of dandi-cli is used instead of a new one,
      so that files of the same subject (session, ...) keep sharing it.
      Check the original ID of every recording in the subject folder.
      Also check session, tissue sample, slice and cell IDs when reusing
      a label that could represent more than one spelling.
    lookup: callable, optional
      Read original metadata for a recording omitted from the input.
    identity_checks: sequence of triples
      Overrides of the default error policy by context, finding and action.
    draft_ids: dict, optional
      Public draft IDs for draft-only paths or verified dropped annex links.

    Returns
    -------
    list of dict
      Adjusted metadata. A copy, which might have removed some metadata fields
      Do not rely on it being the same

    Raises
    ------
    OrganizeImpossibleError
      If distinct values would get the same label or labels differing only in
      case (see `_assign_labels`), or the file names are not unique
    """
    # need a deepcopy since we will be tuning fields, and there should be no
    # side effects to original metadata
    metadata = deepcopy(metadata)

    # sanity check -- should all be known
    if required_fields:
        unknown = set(required_fields).difference(dandi_layout_fields)
        if unknown:
            raise ValueError(
                f"Unknown fields provided as required_fields: {', '.join(unknown)}."
                f"  Known fields are: {', '.join(dandi_layout_fields)}"
            )

    # TODO this does not act in a greedy fashion
    # i.e., only using enough fields to ensure uniqueness of filenames, but that
    # greedy field set could break if another file is incrementally added to the set
    # of filenames from which the greedy fields were determined.

    # TODO what to do if not all files have values for the same set of fields, i.e. some rows
    # are empty for certain fields?

    #
    # Additional fields
    #

    # Add "modalities" composed from the ones we could deduce
    _populate_modalities(metadata)

    # handle cases where session_id was not provided
    # In some of those we could have session_start_time, so we could produce
    # session_id based on those
    if not all(m.get("session_id") for m in metadata):
        _populate_session_ids_from_time(metadata)

    # Values of fields like subject_id become BIDS labels, also since those are
    # used in dandi_path
    _assign_labels(
        metadata,
        existing_labels or {},
        lookup,
        identity_checks=identity_checks,
        draft_ids=draft_ids,
    )

    for r in metadata:
        # extract File name extension and place them into the records
        r["extension"] = op.splitext(r["path"])[1]

        # _required_if_not_empty is used in addition to "type" required by
        # _assign_dandi_names.
        if required_fields:
            r.setdefault("_required_if_not_empty", []).extend(required_fields)

    _assign_dandi_names(metadata)

    non_unique = _get_non_unique_paths(metadata)

    additional_nonunique = []

    if non_unique:
        # Consider additional fields which might provide disambiguation
        # but which we otherwise do not include ATM
        for field, field_rec in dandi_layout_fields.items():
            if not field_rec.get("type") == "disambiguation":
                continue
            additional_nonunique.append(field)
            if field == "obj_id":  # yet to be computed
                _assign_obj_id(metadata, non_unique)
            # If a given field is found useful to disambiguate in a single case,
            # we will add _required_if_not_empty to those files records, which will
            # _assign_dandi_names will use in addition to the ones specified.
            # The use case of 000022 - there is a common to many probes file (has many probe_ids)
            # but listing them all in filename -- does not scale, so we only limit to where
            # needs disambiguation.
            # Cconsider conflicting groups and adjust their records
            for conflicting_path, paths in non_unique.items():
                # I think it might not work out entirely correctly if we have multiple
                # instances of non-unique, but then will consider not within each group...
                # yoh: TODO
                values = _get_unique_values_among_non_unique(metadata, paths, field)
                if values:  # helps disambiguation, but might still be non-unique
                    # add to all files in the group
                    for r in metadata:
                        if r["dandi_path"] == conflicting_path:
                            r.setdefault("_required_if_not_empty", []).append(field)
                _assign_dandi_names(metadata)
            non_unique = _get_non_unique_paths(metadata)
            if not non_unique:
                break

    if non_unique:
        msg = "%d out of %d paths are still not unique" % (
            len(non_unique),
            len(metadata),
        )
        msg_detailed = msg + ":\n%s" % "\n".join(
            "   %s: %s" % i for i in non_unique.items()
        )
        raise OrganizeImpossibleError(
            msg_detailed
            + "\nEven after considering %s fields we ended up with non-unique file names. "
            "Should not have happened.\n"
            "Please adjust/provide metadata in your .nwb files to disambiguate"
            % (", ".join(additional_nonunique),)
        )
    return metadata


def _create_external_file_names(metadata: list[dict]) -> list[dict]:
    """Updates the metadata dict with renamed external files.

    Renames the external_file attribute in an ImageSeries according to the rule:
    <nwbfile name>/<ImageSeries uuid>_external_file_<no><.ext>
    Example, the Initial name of file:
        external_file = [name1.mp4]
    rename to:
        external_file = [dandiset-path-of-nwbfile/
                dandi-renamed-nwbfile_name(folder without extension .nwb)/
                f'{ImageSeries.object_id}_external_file_0.mp4'
    This is stored in a new field in the metadata:
    metadata['external_file_objects'][0]['external_files_renamed'] = <renamed_string>

    Parameters
    ----------
    metadata: list
        list of metadata dictionaries created during the call to pynwb_utils._get_pynwb_metadata
    Returns
    -------
    metadata: list
        updated list of metadata dictionaries
    """
    metadata = deepcopy(metadata)
    for meta in metadata:
        if "dandi_path" not in meta or "external_file_objects" not in meta:
            continue
        nwb_folder_name = op.splitext(op.basename(meta["dandi_path"]))[0]
        for ext_file_dict in meta["external_file_objects"]:
            renamed_path_list = []
            uuid_str = ext_file_dict.get("id", str(uuid.uuid4()))
            for no, ext_file in enumerate(ext_file_dict["external_files"]):
                renamed = posixpath.join(
                    nwb_folder_name,
                    f"{uuid_str}_external_file_{no}{ext_file.suffix.lower()}",
                )
                renamed_path_list.append(renamed)
            ext_file_dict["external_files_renamed"] = renamed_path_list
    return metadata


def organize_external_files(
    metadata: list[dict], dandiset_path: str, copy_mode: CopyMode
) -> None:
    """Organizes the external_files into the new Dandiset folder structure.

    Parameters
    ----------
    metadata: list
        list of metadata dictionaries created during the call to pynwb_utils._get_pynwb_metadata
    dandiset_path: str
        full path of the main dandiset folder.
    copy_mode: CopyMode
    """
    for e in metadata:
        for ext_file_dict in e["external_file_objects"]:
            for no, (name_old, name_new) in enumerate(
                zip(
                    ext_file_dict["external_files"],
                    ext_file_dict["external_files_renamed"],
                )
            ):
                if is_url(str(name_old)):
                    continue
                new_path = op.join(dandiset_path, op.dirname(e["dandi_path"]), name_new)
                name_old_str = str(name_old)
                if not op.isabs(name_old_str):
                    name_old_str = op.join(op.dirname(e["path"]), name_old_str)
                if not op.lexists(name_old_str):
                    lgr.error("%s does not exist", name_old_str)
                    raise FileNotFoundError(f"{name_old_str} does not exist")
                os.makedirs(op.dirname(new_path), exist_ok=True)
                copy_mode.copy(name_old_str, new_path)


def _assign_obj_id(metadata, non_unique):
    # Avoid heavy import by importing within function:
    from .pynwb_utils import get_object_id

    msg = "%d out of %d paths are not unique" % (len(non_unique), len(metadata))

    lgr.info(msg + ". We will try adding _obj- based on crc32 of object_id")
    seen_obj_ids = {}  # obj_id: object_id
    seen_object_ids = {}  # object_id: path
    recent_nwb_msg = "NWB>=2.1.0 standard (supported by pynwb>=1.1.0)."
    for r in metadata:
        if r["dandi_path"] in non_unique:
            try:
                object_id = get_object_id(r["path"])
            except KeyError:
                raise OrganizeImpossibleError(
                    msg
                    + f". We tried to use object_id but it is absent in {r['path']!r}. "
                    f"It is either not .nwb file or produced by older *nwb libraries. "
                    f"You must re-save files e.g. using {recent_nwb_msg}"
                )

            if not object_id:
                raise OrganizeImpossibleError(
                    msg
                    + f". We tried to use object_id but it was {object_id!r} for {r['path']!r}. "
                    f"You might need to re-save files using {recent_nwb_msg}"
                )
            # shorter version
            obj_id = get_obj_id(object_id)
            if obj_id in seen_obj_ids:
                seen_object_id = seen_obj_ids[obj_id]
                if seen_object_id == object_id:
                    raise OrganizeImpossibleError(
                        f"Two files ({r['path']!r} and {seen_object_ids[object_id]!r}) "
                        f"have the same object_id {object_id}. Must not "
                        f"happen. Either files are duplicates (remove one) "
                        f"or were not saved correctly using {recent_nwb_msg}"
                    )
                else:
                    raise RuntimeError(
                        f"Wrong assumption by DANDI developers that first "
                        f"CRC32 checksum of object_id would be sufficient.  Please "
                        f"report: {obj_id} the same for "
                        f"{seen_object_ids[seen_object_id]}={seen_object_id} "
                        f"{r['path']}={object_id} "
                    )
            r["obj_id"] = obj_id
            seen_obj_ids[obj_id] = object_id
            seen_object_ids[object_id] = r["path"]


def _get_hashable(v):
    """if a list - would cast to tuple"""
    if isinstance(v, list):
        return tuple(v)
    else:
        return v


def _get_unique_values_among_non_unique(metadata, non_unique_paths, field):
    """Per each non-unique path return values"""
    return {
        _get_hashable(r.get(field))
        for r in metadata
        if (r["path"] in non_unique_paths) and not is_undefined(r.get(field))
    }


def get_obj_id(object_id):
    """Given full object_id, get its shortened version"""
    # Avoid heavy import by importing within function:
    import numpy as np

    return np.base_repr(binascii.crc32(object_id.encode("ascii")), 36).lower()


def is_undefined(value):
    """Return True if None or an empty container"""
    return value is None or (hasattr(value, "__len__") and not len(value))


def _assign_dandi_names(metadata):
    unique_values = _get_unique_values(metadata, dandi_layout_fields)
    # unless it is required, we would not include the fields with more than a
    # single unique field
    for r in metadata:
        dandi_filename = ""
        for field, field_rec in dandi_layout_fields.items():
            field_format = field_rec["format"]
            field_type = field_rec.get("type", "additional")
            if (
                (field_type == "required")
                or (field_type == "additional" and len(unique_values[field]) > 1)
                or (
                    field_type == "required_if_not_empty"
                    or (field in r.get("_required_if_not_empty", []))
                )
            ):
                value = r.get(field, None)
                if is_undefined(value):
                    # skip empty things
                    continue
                if isinstance(value, (list, tuple)):
                    value = "+".join(map(str, value))
                # sanitize value to avoid undesired characters, unless it is
                # a label assigned by _assign_labels already
                if field not in LABEL_FIELDS:
                    value = _sanitize_value(value, field)
                # Format _key-value according to the "schema"
                formatted_value = field_format.format(value)
                dandi_filename += formatted_value
        r["dandi_filename"] = dandi_filename
        r["dandi_path"] = dandi_path.format(**r)


def _get_unique_values(metadata, fields, filter_=False):
    unique_values = {}
    for field in fields:
        unique_values[field] = {_get_hashable(r.get(field, None)) for r in metadata}
        if filter_:
            unique_values[field] = {v for v in unique_values[field] if v}
    return unique_values


#: Fields of `dandi_layout_fields` whose values become BIDS labels in file
#: names, and the entities they are used with
LABEL_FIELDS = {
    "subject_id": "sub",
    "session_id": "ses",
    "tissue_sample_id": "tis",
    "slice_id": "slice",
    "cell_id": "cell",
    "description": "desc",
    "probe_ids": "probe",
}


def _sanitize_label(value: str) -> str:
    """Make `value` a BIDS label

    Every character other than an ASCII letter, an ASCII digit or ``+``
    (allowed in labels since BIDS 1.11.0) is replaced with ``+``, one character
    at a time, so e.g. ``"-0.4V"`` and ``"0.4V"`` stay distinct.  Of particular
    importance are ``_`` and ``-``, which separate entities and keys from
    labels in BIDS file names.

    This is the same as ``dandischema.utils.sanitize_label``.
    """
    return sanitize_label(value)


def _sanitize_value(value: str, field: str) -> str:
    """Sanitize the value of a field of `dandi_layout_fields` for a file name

    The value becomes a BIDS label (see `_sanitize_label`), except that ``.``
    is kept in the ``"extension"``.
    """
    if field == "extension":
        return re.sub(r"[^0-9a-zA-Z+.]", "+", value)
    return _sanitize_label(value)


def _legacy_sanitize_label(value: str) -> str:
    """Sanitize a label the way dandi-cli did before it used BIDS labels

    Some characters were replaced with ``-``, which BIDS does not allow in
    labels.  Used only to recognize labels in the names of files organized by
    such versions; see `get_existing_labels`.
    """
    return re.sub(r"[_*\\/<>:|\"'?%@;,\s]", "-", value).replace(".", "-")


def get_existing_labels(dandiset_path: AnyPath) -> _ExistingLabels:
    """Collect the labels used in the names of organized files in a Dandiset

    Parameters
    ----------
    dandiset_path: str or Path
      The root of the Dandiset

    Returns
    -------
    dict
      Local recording paths by entity, subject and label. The subject key is
      ``None`` for subject labels themselves.
    """
    labels: _ExistingLabels = defaultdict(dict)
    root = Path(dandiset_path)
    if not root.is_dir():
        return labels
    # glob() can silently omit a subtree when listing it fails.
    for subdir in root.iterdir():
        if not subdir.name.startswith("sub-") or not subdir.is_dir():
            continue
        subject = subdir.name[len("sub-") :]
        labels["sub", None].setdefault(subject, set())
        for f in subdir.iterdir():
            if f.name.endswith(".nwb"):
                _register_recording(labels, subject, f.absolute())
    return labels


def _register_recording(labels: _ExistingLabels, subject: str, path: Path) -> None:
    labels["sub", None].setdefault(subject, set()).add(path)
    for entity, label in _get_entities(path.name).items():
        # A misplaced sub- token in the filename does not put the recording
        # in a second folder. The validator diagnoses that mismatch.
        if entity != "sub":
            labels[entity, subject].setdefault(label, set()).add(path)


def _get_entities(filename: str) -> dict[str, str]:
    """Return the labels of the entities (``<entity>-<label>``) in a file name

    Only the first occurrence of each entity is considered.
    """
    entities: dict[str, str] = {}
    # Older labels may contain dots before or inside an entity.
    for part in filename.removesuffix(".nwb").split("_"):
        if m := re.fullmatch(r"([a-z]+)-(.+)", part):
            entities.setdefault(m[1], m[2])
    return entities


def _verify_supplied_ids(metadata: list[dict]) -> None:
    """Check exported IDs before they can determine a path or verify a prior file."""
    # Avoid heavy import by importing within function:
    from .metadata.nwb import get_metadata

    for row in metadata:
        path = row["path"]
        try:
            current = get_metadata(path)
        except Exception as exc:
            raise OrganizeImpossibleError(
                f"Cannot verify the supplied identifiers for {path}. "
                "Make the NWB file readable and regenerate the metadata export."
            ) from exc
        # Every start time affects the precision of derived session labels,
        # including times on rows with explicit session IDs.
        row["session_start_time"] = current.get("session_start_time")
        for field in NWB_ID_FIELDS:
            supplied, actual = row.get(field), current.get(field)
            if is_undefined(supplied) and is_undefined(actual):
                continue
            if supplied != actual:
                raise OrganizeImpossibleError(
                    f"The supplied {field} for {path} differs from the NWB file. "
                    "Regenerate the metadata export before organizing."
                )


def _include_draft_recordings(
    root: Path,
    public: PublicInventory,
    contexts: dict[str, str],
    committed: bool,
    labels: _ExistingLabels,
    checks: IdentityChecks,
) -> set[str]:
    """Add missing paths and check archive evidence independently of local IDs."""
    public.prepare(set(contexts))
    covered: set[str] = set()
    folders: dict[str, set[str]] = defaultdict(set)
    for existing in labels.get(("sub", None), {}):
        folders[_sanitize_label(existing).lower()].add(existing)
    warned = False
    for key, context in sorted(contexts.items()):
        required = context != "plain" or (context, "inventory") in checks.actions
        listing = public.listing(key, need_coverage=required and not committed)
        if listing is None:
            continue
        if listing.problem:
            checks.inventory("archive", root, listing.problem)
        # A failed live request already has its own archive finding.
        covered.add(key)
        if checks.draft is None:
            checks.draft = {}
        for relative, sources in listing.records.items():
            subject = relative.partition("/")[0][4:]
            path = root / relative
            local = path in labels["sub", None].get(subject, ())
            source, md = sources[0]
            if not local:
                if not warned:
                    lgr.warning(
                        "This local Dandiset is missing recordings listed in the %s of "
                        "Dandiset %s, including %s. For future additions, use an "
                        "up-to-date checkout of the original Dandiset. "
                        "Git-annex content can remain dropped.",
                        source,
                        public.state.identifier,
                        relative,
                    )
                    warned = True
                names = folders[key]
                names.add(subject)
                if len(names) != 1:
                    raise OrganizeImpossibleError(
                        f"Multiple subject spellings across the destination and {source} "
                        f"of Dandiset {public.state.identifier} could match sub-{subject}. "
                        "Check the original Dandiset before adding files."
                    )
                _register_recording(labels, subject, path)
            elif path.is_file():
                # Keep digest evidence for a missing archive ID. Do not
                # hash every readable recording during ordinary additions.
                checks.independent.add(path)
                for name, record in sources:
                    digest = record.get("digest")
                    if isinstance(digest, dict) and isinstance(
                        sha := digest.get("dandi:sha2-256"), str
                    ):
                        checks.archive_digests[path, name] = sha
            else:
                matched = {
                    (path, name)
                    for name, record in sources
                    if matches_annex_key(root, path, record)
                }
                if matched:
                    checks.matched_archive.update(matched)
                else:
                    checks.independent.add(path)
            checks.sources[path] = source
            checks.draft[path] = archive_ids(md)
            if len(sources) > 1:
                checks.overlaps[path] = [
                    (name, archive_ids(record)) for name, record in sources[1:]
                ]
    return covered


def _empty_after_removal(folder: Path) -> bool:
    """Ignore desktop metadata left behind when deleting the last recording."""
    return all(
        entry.name in {".DS_Store", "Thumbs.db", "desktop.ini"}
        and not entry.is_symlink()
        and entry.is_file()
        for entry in folder.iterdir()
    )


def _check_inventory(
    root: Path,
    metadata: list[dict],
    labels: _ExistingLabels,
    checks: IdentityChecks,
    *,
    public: PublicInventory | None = None,
) -> None:
    """Require path coverage separately from evidence about known recordings."""
    contexts: dict[str, str] = {}
    spellings: dict[str, str] = {}
    state = public.state if public else None
    for row in metadata:
        spelling = _sanitize_label(str(row["subject_id"]))
        subject = spelling.lower()
        spellings.setdefault(subject, spelling)
        if any(
            "+" in _sanitize_label(str(row[field]))
            for field in NWB_ID_FIELDS
            if not is_undefined(row.get(field))
        ):
            contexts[subject] = "ambiguous"
        else:
            contexts.setdefault(subject, "plain")
    if not contexts:
        return

    try:
        snapshot = git_inventory(root)
    except OrganizeImpossibleError as exc:
        if state and state.removals:
            raise OrganizeImpossibleError(
                f"Cannot use --acknowledge-removal. {exc}"
            ) from exc
        for context in sorted(set(contexts.values())):
            checks.inventory(context, root, str(exc), local_only=True)
        snapshot = GitInventory(set(), False)

    if state is not None:
        if state.removals:
            state.check_removals(root, snapshot.paths, set(contexts))
            # Removing the last recording can leave an empty directory.
            # Only ignore that directory for the acknowledged path. Git,
            # other remembered paths and archive records still apply below.
            subjects = labels["sub", None]
            for relative in state.removals:
                folder = relative.partition("/")[0]
                subject = folder.removeprefix("sub-")
                if (
                    subject in subjects
                    and not subjects[subject]
                    and _empty_after_removal(root / folder)
                ):
                    del subjects[subject]
        if state.problem:
            for context in sorted(set(contexts.values())):
                checks.inventory(context, root, state.problem, local_only=True)
        # An initialized inventory must remain complete even if a project
        # adopts Git and later loses its index. An ordinary registered
        # checkout can rely on Git for paths already in its commit.
        if not state.preview:
            tracked = snapshot.paths - snapshot.staged
            if state.unregistered:
                state.local.update(snapshot.paths)
                tracked = set()
            else:
                state.local.difference_update(tracked)
            for paths in labels.get(("sub", None), {}).values():
                state.local.update(
                    {p.relative_to(root).as_posix() for p in paths} - tracked
                )
    local = state.local if state else set()
    if state and state.removals:
        local = local - state.removals
    for relative in sorted(snapshot.paths | local):
        folder, _, name = relative.partition("/")
        subject = folder.removeprefix("sub-")
        key = _sanitize_label(subject).lower()
        if key not in contexts:
            continue
        path = root / folder / name
        if path not in labels["sub", None].get(subject, ()):
            detail = (
                f"The recording {relative} was previously present locally and may be unpublished. "
                "Restore it or, if you removed it intentionally, retry with "
                f"--acknowledge-removal {shlex.quote(relative)}."
                if relative not in snapshot.paths
                else f"The recording {relative} is tracked by Git but missing from this checkout. "
                "Restore the path or commit its removal if intentional."
            )
            checks.inventory(contexts[key], root, detail, local_only=True)
            # Even a warning must not authorize overwriting a reserved path.
            _register_recording(labels, subject, path)
        elif relative in snapshot.unresolved:
            checks.inventory(
                contexts[key],
                root,
                f"Git has unresolved changes for {relative}. "
                "Check for a staged removal or merge conflict before organizing.",
                local_only=True,
            )

    if checks.blocked():
        return
    if state is not None and state.unregistered:
        # An explicitly initialized project has a local baseline only until
        # registration. Its remembered paths were checked above.
        return
    covered: set[str] = set()
    if public is not None and public.state.identifier:
        covered = _include_draft_recordings(
            root, public, contexts, snapshot.committed, labels, checks
        )
        try:
            public.state.save()
        except OrganizeImpossibleError as exc:
            if public.state.removals:
                raise
            public.state.problem = str(exc)
            for context in sorted(set(contexts.values())):
                checks.inventory(context, root, str(exc), local_only=True)

    if not root.exists() or not any(root.iterdir()) or snapshot.committed:
        return
    for subject, context in contexts.items():
        if subject in covered or (
            context == "plain" and (context, "inventory") not in checks.actions
        ):
            continue
        checks.inventory(
            context,
            root,
            f"Cannot account for all paths for sub-{spellings[subject]}. "
            "Local files alone cannot show whether a recording or folder is missing. "
            "Use a Git checkout with its committed paths and index available. "
            "For a new local Dandiset, use --init-inventory before the first addition.",
        )


def _assign_labels(
    metadata: list[dict],
    existing_labels: _ExistingLabels,
    lookup: Callable[[Path], dict] | None = None,
    *,
    identity_checks: IdentityRules | IdentityChecks = (),
    draft_ids: dict[Path, dict] | None = None,
) -> None:
    """Replace the values of the `LABEL_FIELDS` in the records with BIDS labels

    A value gets the label made by `_sanitize_label`, unless an older version
    of dandi-cli produced a different label from it which is listed in
    `existing_labels` (as returned by `get_existing_labels`): then that label
    is used, so that new files of a subject (session, ...) go along with its
    files already in the Dandiset.

    Raises
    ------
    OrganizeImpossibleError
      If distinct values of one of the `NWB_ID_FIELDS` would get
      the same label, or labels differing only in case (which BIDS forbids,
      and which collide on case-insensitive file systems).  Subject labels must
      be unique within the Dandiset, other labels within a subject.
    """
    checks = (
        identity_checks
        if isinstance(identity_checks, IdentityChecks)
        else IdentityChecks(identity_checks, draft_ids)
    )
    existing_by_key: dict[_LabelScope, dict[str, set[str]]] = {}
    for key, recordings in existing_labels.items():
        existing_by_key[key] = defaultdict(set)
        for e in recordings:
            existing_by_key[key][_sanitize_label(e)].add(e)

    # Both the older "-" substitution and the new "+" substitution lose
    # information. Compare original IDs before replacing them with labels.
    by_path = (
        {Path(r["path"]).absolute(): r.copy() for r in metadata}
        if existing_labels
        else {}
    )

    def original(path: Path) -> dict:
        if path not in by_path and lookup is not None:
            by_path[path] = lookup(path)
        return by_path.get(path, {})

    @cache
    def choose(value: str, field: str, key: _LabelScope) -> str:
        entity, subject = key
        label = _sanitize_label(value)
        existing = existing_labels.get(key, {})
        legacy = _legacy_sanitize_label(value)
        if label in existing:
            chosen = label
        elif legacy in existing:
            chosen = legacy
        elif matching := existing_by_key.get(key, {}).get(label, set()):
            # Earlier releases kept commas and spaces. Other punctuation
            # can distinguish two identifiers with the same BIDS spelling.
            aliases = [e for e in matching if _legacy_sanitize_label(e) == legacy]
            if len(aliases) == 1:
                (chosen,) = aliases
            elif field in NWB_ID_FIELDS:
                where = f" for subject {subject}" if subject else ""
                raise OrganizeImpossibleError(
                    f"Cannot match {field} {value!r}{where} to existing labels "
                    f"{sorted(matching)!r}. Check the original identifiers "
                    "before organizing these recordings."
                )
            else:
                return label
        else:
            return label
        # Even a plain subject folder may contain a different participant.
        # For other fields, compare originals when spelling loses information.
        ambiguous = "+" in label
        if field == "subject_id" or (ambiguous and field in NWB_ID_FIELDS):
            paths = existing[chosen]
            target = f"{entity}-{chosen}"
            context = "ambiguous" if ambiguous else "plain"
            if ambiguous and not paths:
                checks.compare(None, {}, field, value, target, context)
            for path in sorted(paths):
                checks.compare(path, original(path), field, value, target, context)
        if chosen == label:
            return label
        lgr.debug(
            "Using existing label %s-%s for %r instead of %s",
            entity,
            chosen,
            value,
            label,
        )
        return chosen

    # (field, subject label or None) -> label -> values
    used: dict[tuple[str, str | None], dict[str, set[str]]] = defaultdict(
        lambda: defaultdict(set)
    )
    for r in metadata:
        # subject_id is the first one, so it is a label already when used below
        for field, entity in LABEL_FIELDS.items():
            value = r.get(field, None)
            if is_undefined(value):
                continue
            scope = None if field == "subject_id" else r.get("subject_id")
            key = (entity, scope)
            if isinstance(value, (list, tuple)):
                r[field] = [choose(str(v), field, key) for v in value]
            else:
                r[field] = choose(str(value), field, key)
                if field in NWB_ID_FIELDS:
                    used[(field, scope)][r[field]].add(str(value))

    checks.finish()
    problems = []
    for (field, subject), by_label in used.items():
        where = f" (subject {subject})" if subject is not None else ""
        for label, values in by_label.items():
            if len(values) > 1:
                problems.append(
                    f"{field}{where}: {', '.join(map(repr, sorted(values)))}"
                    f" would all get label {label!r}"
                )
        by_lower: dict[str, set[str]] = defaultdict(set)
        for label in by_label:
            by_lower[label.lower()].add(label)
        for label in existing_labels.get((LABEL_FIELDS[field], subject), {}):
            if label.lower() in by_lower:
                by_lower[label.lower()].add(label)
        for labels in by_lower.values():
            if len(labels) > 1:
                problems.append(
                    f"{field}{where}: labels {', '.join(map(repr, sorted(labels)))}"
                    " differ only in case"
                )
    if problems:
        raise OrganizeImpossibleError(
            "Distinct values would not be distinguishable in file names:\n  "
            + "\n  ".join(problems)
            + "\nPlease make these identifiers in your .nwb files distinct "
            "after replacing each character other than an ASCII letter, digit, "
            "or '+' with '+', and regardless of case."
        )


def _populate_modalities(metadata):
    # Avoid heavy import by importing within function:
    from .pynwb_utils import get_neurodata_types_to_modalities_map

    ndtypes_to_modalities = get_neurodata_types_to_modalities_map()
    ndtypes_unassigned = set()
    for r in metadata:
        mods = set()
        nd_types = r.get("nd_types", [])
        if isinstance(nd_types, str):
            nd_types = nd_types.split(",")
        for nd_rec in nd_types:
            # split away the count
            ndtype = nd_rec.split()[0]
            mod = ndtypes_to_modalities.get(ndtype, None)
            if mod:
                if mod not in ("base", "device", "file", "misc"):
                    # skip some trivial/generic ones
                    mods.add(mod)
            else:
                ndtypes_unassigned.add(ndtype)
        # tuple so we could easier figure out "unique" values below
        r["modalities"] = tuple(sorted(mods.union(set(r.get("modalities", {})))))


def _populate_session_ids_from_time(metadata):
    ses_times = [m.get("session_start_time", None) for m in metadata]
    if not all(ses_times):
        lgr.warning("No session_id and no session_start_time for all samples.")
    # Let's check if we could strip away the 0 times
    # In ls output json we have
    #  e.g. "2015-02-12 00:00:00+00:00"
    # while nwb-schema says it should be ISO8601
    #  e.g. "2018-09-28T14:43:54.123+02:00"
    # So in the first pass just figure out if degenerate times
    degenerate_time = True
    for m in metadata:
        ses_time = m.get("session_start_time", None)
        if not ses_time:
            continue  # we can do nothing
        ses_time = ensure_datetime(ses_time)
        if (ses_time.hour, ses_time.minute, ses_time.second) != (0, 0, 0):
            degenerate_time = False
            break
    nassigned = 0
    for m in metadata:
        if m.get("session_id", None):
            continue  # this one has it
        ses_time = m.get("session_start_time", None)
        if not ses_time:
            continue  # we can do nothing
        ses_time = ensure_datetime(ses_time)
        m["session_id"] = "%d%02d%02d" % (ses_time.year, ses_time.month, ses_time.day)
        if not degenerate_time:
            m["session_id"] += "T%02d%02d%02d" % (
                ses_time.hour,
                ses_time.minute,
                ses_time.second,
            )
        nassigned += 1
    lgr.debug("Assigned %d session_id's based on the date" % nassigned)


def create_dataset_yml_template(filepath):
    with open(filepath, "w") as f:
        # pasted as is from WiP google doc.  We write it, read it, adjust,
        # re-save
        f.write(
            """\
identifier: REQUIRED ## Post upload (or during dandi organize)
name: REQUIRED
description: REQUIRED
contributors: # required for author and contact
- orcid: # REQUIRED
  roles: # REQUIRED from https://casrai.org/credit/ + maintainer, contact:
  email: Recommended # filled from orcid
  name: Recommended  # filled from orcid
  affiliations: optional  # filled from orcid
sponsors:
- identifier: RECOMMENDED
  name: REQUIRED
  url: RECOMMENDED
license:
- url # REQUIRED
keywords: [key1, key2,]
consortium/project:
- name: REQUIRED
  identifier: REQUIRED #RRID
associated_disease: # RECOMMENDED
- name: REQUIRED
  identifier: REQUIRED
associated_anatomy: # RECOMMENDED
- name: REQUIRED
  identifier: REQUIRED
protocols: # OPTIONAL
- name: REQUIRED
  identifier: REQUIRED
ethicsApprovals: # RECOMMENDED
- name: REQUIRED # name of committee
  country: REQUIRED
  identifier: REQUIRED # protocol number
access: # OPTIONAL
  status: REQUIRED # open, embargoed, restricted
  access_request_url: REQUIRED for embargoed and restricted
  access_contact_email: REQUIRED for embargoed and restricted
language: RECOMMENDED

## All metadata below could either be added after publication or
## extracted from NWB files

## Post publication (i.e. added by DANDI)
version: REQUIRED
releaseDate: REQUIRED
associatedData:
- name: REQUIRED
  identifier: REQUIRED
  repository: REQUIRED
  url: REQUIRED
publications:
- url: REQUIRED # doi preferred
  identifiers: RECOMMENDED # PMCID
  relation: RECOMMENDED
doi: REQUIRED
url: REQUIRED
repository: # REQUIRED
- name: REQUIRED
  identifier: RRID/REQUIRED
distribution:
- data_download:
  - contentURL:  REQUIRED
    name: required
    content_size: REQUIRED
    date_published: REQUIRED
    date_modified: REQUIRED
    measurement_type: OPTIONAL
altid: # OPTIONAL
- id1

## NWB files + additional metadata provided

variables_measured: OPTIONAL
age:
  minimum: REQUIRED
  maximum: REQUIRED
  units: REQUIRED
sex: REQUIRED
organism:
- species: REQUIRED
  strain: REQUIRED
  identifier: REQUIRED
  vendor: OPTIONAL
number_of_subjects: REQUIRED
number_of_tissue_samples: RECOMMENDED
number_of_cells: RECOMMENDED
"""
        )


def populate_dataset_yml(filepath, metadata):
    # To preserve comments, let's use ruamel
    yaml = ruamel.yaml.YAML()  # defaults to round-trip if no parameters given
    if not op.lexists(filepath):
        # Create an empty one, which we would populate with information
        # we can
        with open(filepath, "w") as f:
            pass

    with open(filepath) as f:
        rec = yaml_load(f)

    if not rec:
        rec = {}

    # Let's use available metadata for at least some of the fields
    uvs = _get_unique_values(
        metadata,
        (
            "age",
            "cell_id",
            "experiment_description",
            "related_publications",
            "sex",
            "species",
            "subject_id",
            "tissue_sample_id",
            "slice_id",
        ),
        filter_=True,
    )

    DEFAULT_VALUES = ("REQUIRED", "RECOMMENDED", "OPTIONAL")

    def is_undefined(d, f):
        return d.get(f, DEFAULT_VALUES[0]) in DEFAULT_VALUES

    if uvs["age"]:
        if "age" not in rec:
            # TODO: could not figure out how to add proper ruaml structure here
            # so duplicating TODO
            rec["age"] = {"units": "TODO"}
        age = rec["age"]
        age["minimum"] = min(uvs["age"])
        age["maximum"] = max(uvs["age"])
        if age.get("units", None) in (None,) + DEFAULT_VALUES:  # template
            age.insert(2, "units", "TODO", comment="REQUIRED")

    if uvs["sex"]:
        # TODO: may be group by subject_id and sex, and then get # per each sex
        rec["sex"] = sorted(uvs["sex"])

    for mfield, yfield in (
        ("subject_id", "subjects"),
        ("cell_id", "cells"),
        ("slice_id", "slices"),
        ("tissue_sample_id", "tissue_samples"),
    ):
        if uvs[mfield]:
            rec[f"number_of_{yfield}"] = len(uvs[mfield])

    if uvs["species"]:
        species = sorted(uvs["species"])
        if "organism" not in rec:
            rec["organism"] = [{}]
        rec["organism"][0]["species"] = species[0]
        for other in species[1:]:
            rec["organism"].append({"species": other})

    if uvs["experiment_description"] and is_undefined(rec, "description"):
        rec["description"] = "\n".join(sorted(uvs["experiment_description"]))

    for v in sorted(flattened(uvs["related_publications"] or [])):
        if "publications" not in rec:
            rec["publications"] = []
        # TODO: better harmonization
        strip_regex = "[- \t'\"]"
        v = re.sub("^" + strip_regex, "", v)
        v = re.sub(strip_regex + "$", "", v)
        if v not in rec["publications"]:
            rec["publications"].append(v)

    # Save result
    # If was a symlink to git-annexed file -- we would not be able to
    # write in place anyways.  So let's replace altogether.
    if op.lexists(filepath):
        os.unlink(filepath)
    with open(filepath, "w") as f:
        yaml.dump(rec, f)


def _get_non_unique_paths(metadata):
    """Identify non-unique paths after mapping

    Parameters
    ----------
    metadata

    Returns
    -------
    dict:
       of dandi_path: list(orig paths)
    """
    # Verify that we got unique paths
    all_paths = [m["dandi_path"] for m in metadata]
    all_paths_unique = set(all_paths)
    non_unique = {}
    if not len(all_paths) == len(all_paths_unique):
        counts = Counter(all_paths)
        non_unique = {p: c for p, c in counts.items() if c > 1}
        # Let's prepare informative listing
        for p in non_unique:
            orig_paths = []
            for e in metadata:
                if e["dandi_path"] == p:
                    orig_paths.append(e["path"])
            non_unique[p] = orig_paths  # overload with the list instead of count
    return non_unique


def _request_missing_ids(
    root: Path, public: PublicInventory | None, checks: IdentityChecks
) -> bool:
    """Replan once per unresolved subject a draft search can actually help."""
    if public is None or not public.allow_lookup:
        return False
    if any(p.finding != "unverified" for p in checks.problems.values()):
        return False
    needed = (
        {
            subject_key(path.relative_to(root).as_posix())
            for path in checks.missing | checks.missing_archive
            if path in checks.missing_archive
            or not op.lexists(path)
            or (not path.is_file() and annex_sha256(root, path))
        }
        - public.searched.keys()
        - public.requested
    )
    public.requested.update(needed)
    return bool(needed)


def _distinguish_existing_sessions(
    root: Path,
    metadata: list[dict],
    originals: dict[str, dict],
    lookup: Callable[[Path], dict],
    checks: IdentityChecks,
) -> None:
    """Name a later session without changing an existing sessionless filename."""
    archive = checks.draft or {}
    changed = False
    for row in metadata:
        incoming = originals[row["path"]]
        session = incoming.get("session_id")
        if "ses" in _get_entities(row["dandi_filename"]):
            continue
        target = root / row["dandi_path"]
        if target not in archive and not op.lexists(target):
            continue
        if op.realpath(target) == op.realpath(row["path"]):
            continue

        # A warning about questionable evidence must not justify selecting
        # a new path. Require one explicit, distinct earlier session.
        local = lookup(target)
        if target in checks.independent and not local.get("session_id"):
            raise OrganizeImpossibleError(
                f"Insufficient evidence to distinguish sessions at occupied path {target}. "
                "Verify the local session ID before reusing the filename."
            )
        evidence = [md for md in (local, archive.get(target)) if md]
        evidence.extend(md for _, md in checks.overlaps.get(target, ()))
        subjects = {
            owner
            for md in evidence
            if isinstance(owner := md.get("subject_id"), str) and owner.strip()
        }
        if subjects != {incoming["subject_id"]}:
            continue
        sessions = {
            value
            for md in evidence
            if isinstance(value := md.get("session_id"), str) and value.strip()
        }
        if len(sessions) > 1:
            raise OrganizeImpossibleError(
                f"Conflicting session IDs at occupied path {target}. "
                f"Local and public draft metadata give {sorted(sessions)!r}. "
                "Restore the earlier recording and verify the draft metadata."
            )
        if (
            target in archive
            and local.get("session_id")
            and any(
                not ids.get("session_id") and not checks.matches_local(target, source)
                for source, ids in [
                    (checks.sources[target], archive[target]),
                    *checks.overlaps.get(target, ()),
                ]
            )
        ):
            raise OrganizeImpossibleError(
                f"Insufficient evidence to distinguish sessions at occupied path {target}. "
                "The archived recording has no verified session ID. Check the draft "
                "or use --required-field to include a distinguishing field."
            )
        if not sessions or not isinstance(session, str) or not session.strip():
            missing = target if not sessions else row["path"]
            raise OrganizeImpossibleError(
                f"Insufficient evidence to distinguish sessions at occupied path {target}. "
                f"Check the missing session_id in {missing} or use --required-field "
                "to include a distinguishing field."
            )
        (prior,) = sessions
        if _sanitize_label(prior).lower() == _sanitize_label(session).lower():
            raise OrganizeImpossibleError(
                f"Cannot distinguish sessions at occupied path {target}. "
                f"The earlier ID {prior!r} and incoming ID {session!r} give the "
                "same label ignoring case. Check for a duplicate recording or "
                "use --required-field to include a distinguishing field."
            )
        row.setdefault("_required_if_not_empty", []).append("session_id")
        changed = True

    if changed:
        _assign_dandi_names(metadata)
        if duplicates := _get_non_unique_paths(metadata):
            raise OrganizeImpossibleError(
                f"Adding session IDs would create duplicate paths: {list(duplicates)}. "
                "Check the input metadata before organizing."
            )


def _plan_recordings(
    root: Path,
    metadata: list[dict],
    originals: dict[str, dict],
    public: PublicInventory | None,
    required_fields: Sequence[str] | None,
    identity_checks: IdentityRules,
) -> list[dict]:
    """Resolve names and reserve existing paths before any local writes."""

    @cache
    def lookup(path: Path) -> dict:
        # Avoid heavy import by importing within function:
        from .metadata.nwb import get_cached_annex_ids, get_metadata

        try:
            if path.is_file():
                local_metadata: dict = get_metadata(path)
                return local_metadata
            return get_cached_annex_ids(path)
        except Exception as exc:
            lgr.warning("Cannot read identity metadata for %s: %s", path, exc)
        return {}

    while True:
        checks = IdentityChecks(identity_checks, None)
        labels = get_existing_labels(root)
        _check_inventory(root, metadata, labels, checks, public=public)
        try:
            planned = create_unique_filenames_from_metadata(
                metadata,
                required_fields=required_fields,
                existing_labels=labels,
                lookup=lookup,
                identity_checks=checks,
            )
        except IdentityError:
            if _request_missing_ids(root, public, checks):
                continue
            raise
        archive = checks.draft or {}
        if public and public.allow_lookup:
            # A missing session ID matters only at an occupied sessionless
            # target. The proposed filename accounts for modalities, legacy
            # labels, other incoming files, and --required-field.
            for row in planned:
                target = root / row["dandi_path"]
                if (
                    originals[row["path"]].get("session_id")
                    and "ses" not in _get_entities(row["dandi_filename"])
                    and (target in archive or target.is_symlink())
                    and not archive.get(target, {}).get("session_id")
                ):
                    if not lookup(target).get("session_id"):
                        checks.missing.add(target)
                    elif target in archive and not checks.matches_local(
                        target, checks.sources[target]
                    ):
                        checks.missing_archive.add(target)
            if _request_missing_ids(root, public, checks):
                continue
        metadata = planned
        _distinguish_existing_sessions(
            root,
            metadata,
            originals,
            lookup,
            checks,
        )
        break

    existing = []
    for row in metadata:
        target = root / row["dandi_path"]
        if op.lexists(target):
            if op.realpath(row["path"]) != op.realpath(target):
                existing.append(str(target))
        elif target in archive:
            raise OrganizeImpossibleError(
                f"{row['dandi_path']} already exists in the {checks.sources[target]}. "
                "Check the original Dandiset before adding files."
            )
        elif target in labels.get(("sub", None), {}).get(row["subject_id"], ()):
            raise OrganizeImpossibleError(
                f"{row['dandi_path']} is already tracked by Git or the local inventory. "
                "Restore the missing path."
            )
    if existing:
        examples = ", ".join(existing[:5])
        if len(existing) > 5:
            examples += " and more"
        raise OrganizeImpossibleError(
            f"Cannot place recordings at occupied paths: {examples}. "
            "Check for duplicate recordings and verify the session IDs. "
            "Use --required-field to include a distinguishing field."
        )
    return metadata


def detect_link_type(srcfile: AnyPath, destdir: AnyPath) -> FileOperationMode:
    """
    Determine what type of links the filesystem will let us make from the file
    ``srcfile`` to the directory ``destdir``.  If symlinks are allowed, returns
    ``"symlink"``.  Otherwise, if hard links are allowed, returns
    ``"hardlink"``.  Otherwise, returns ``"copy"``.
    """
    destfile = Path(destdir, f".dandi.{os.getpid()}.dest")
    try:
        try:
            os.symlink(srcfile, destfile)
        except OSError:
            try:
                os.link(srcfile, destfile)
            except OSError:
                lgr.info(
                    "Symlink and hardlink tests both failed; setting files_mode='copy'"
                )
                return FileOperationMode.COPY
            else:
                lgr.info(
                    "Hard link support autodetected; setting files_mode='hardlink'"
                )
                return FileOperationMode.HARDLINK
        else:
            lgr.info("Symlink support autodetected; setting files_mode='symlink'")
            return FileOperationMode.SYMLINK
    finally:
        destfile.unlink(missing_ok=True)


def organize(
    paths: Sequence[str],
    dandiset_path: str | None = None,
    invalid: OrganizeInvalid = OrganizeInvalid.FAIL,
    files_mode: FileOperationMode = FileOperationMode.AUTO,
    devel_debug: bool = False,
    update_external_file_paths: bool = False,
    media_files_mode: CopyMode | None = None,
    required_fields: Sequence[str] | None = None,
    jobs: int | None = None,
    archive_lookup: bool = False,
    identity_checks: IdentityRules = (),
    allow_archive_lookup: bool = False,
    force_latest: bool = False,
    acknowledge_removals: Sequence[str] = (),
    init_inventory: bool = False,
) -> None:
    in_place = False  # If we deduce that we are organizing in-place
    jobs = jobs or -1

    if update_external_file_paths and files_mode not in [
        FileOperationMode.COPY,
        FileOperationMode.MOVE,
    ]:
        raise ValueError(
            "--files-mode needs to be one of 'copy/move' for the rewrite option to work"
        )

    if dandiset_path is None:
        # A local project can be nested inside a registered Dandiset.
        # Choose the closest root before consulting any archive.
        cwd = Path.cwd()
        for candidate in (cwd, *cwd.parents):
            if init_inventory or op.lexists(candidate / INVENTORY_MARKER):
                dandiset_path = str(candidate)
                break
            if op.lexists(candidate / dandiset_metadata_file):
                dandiset_path = Dandiset(candidate).path
                break
        else:
            raise ValueError(
                "No --dandiset-path was provided, and no dandiset was found "
                "in/above current directory"
            )

    root = Path(dandiset_path).absolute()
    # Keep the original explicit archive_lookup API as a required search.
    force_latest = force_latest or archive_lookup
    if init_inventory:
        if (
            force_latest
            or acknowledge_removals
            or files_mode is FileOperationMode.SIMULATE
        ):
            raise ValueError(
                "--init-inventory cannot be combined with --force-latest, "
                "--acknowledge-removal or --files-mode simulate."
            )
        if not paths:
            preview = files_mode is FileOperationMode.DRY
            if not preview and not op.lexists(root):
                root.mkdir(parents=True)
            with checkout(
                root, required=False, initialize=True, preview=preview
            ) as new:
                if preview:
                    print(f"DRY: initialize local inventory at {root}")
                else:
                    assert new is not None
                    new.initialize(root)
                    lgr.info("Initialized a local recording inventory at %s", root)
            return

    # Early checks to not wait to fail
    if files_mode is FileOperationMode.SIMULATE:
        # in this mode we will demand the entire output folder to be absent
        if op.lexists(dandiset_path):
            # TODO: RF away
            raise RuntimeError(
                "In simulate mode %r (--dandiset-path) must not exist, we will create it."
                % dandiset_path
            )

    # Avoid heavy import by importing within function:
    from .metadata.nwb import _OrganizeCache
    from .pynwb_utils import ignore_benign_pynwb_warnings

    ignore_benign_pynwb_warnings()
    cache_entries = _OrganizeCache()

    if not paths:
        try:
            Dandiset(dandiset_path)
        except Exception as exc:
            lgr.debug("Failed to find dandiset at %s: %s", dandiset_path, exc)
            raise ValueError(
                f"No dandiset was found at {dandiset_path}, and no paths were provided"
            )
        if files_mode not in (FileOperationMode.DRY, FileOperationMode.MOVE):
            raise ValueError(
                "Only 'dry' or 'move' mode could be used to operate in-place "
                "within a dandiset (no paths were provided)"
            )
        lgr.info("We will organize %s in-place", dandiset_path)
        in_place = True
        paths = [dandiset_path]

    from_export = len(paths) == 1 and paths[0].endswith(".json")
    if from_export:
        # Our dumps of metadata
        metadata = load_jsonl(paths[0])
    else:
        paths = list(find_files(r"\.nwb\Z", paths=paths))
        duplicates = [path for path, count in Counter(paths).items() if count > 1]
        if duplicates:
            msg = ", ".join(duplicates[:3])
            if len(duplicates) > 3:
                msg += ", ..."
            lgr.warning(
                "%s specified more than once: %s. Taking only unique paths",
                pluralize(1, "file path"),
                msg,
            )
            paths = list(set(paths))
        if not update_external_file_paths and files_mode in (
            FileOperationMode.COPY,
            FileOperationMode.MOVE,
            FileOperationMode.HARDLINK,
            FileOperationMode.AUTO,
        ):
            cache_entries.watch(paths)
        lgr.info("Loading metadata from %d files", len(paths))
        # Done here so we could still reuse cached 'get_metadata'
        # without having two types of invocation and to guard against
        # problematic ones -- we have an explicit option on how to
        # react to those
        # Doesn't play nice with Parallel
        # with tqdm.tqdm(desc="Files", total=len(paths), unit="file", unit_scale=False) as pbar:

        def _get_metadata(path):
            # Avoid heavy import by importing within function:
            from .metadata.nwb import get_metadata

            meta, exc = {}, None
            try:
                meta = get_metadata(path)
            except Exception as e:
                exc = (
                    e.__class__,
                    str(e),
                    traceback.TracebackException.from_exception(e),
                )
            # pbar.update(1)
            meta["path"] = path
            return meta, exc

        if (
            not devel_debug and jobs != 1 and not len(paths) == 1
        ):  # Do not use joblib at all if number_of_jobs=1
            # Note: It is Python (pynwb) intensive, not IO, so ATM there is little
            # to no benefit from Parallel without using multiproc!  But that would
            # complicate progress bar indication... TODO
            metadata_excs = list(
                Parallel(n_jobs=jobs, verbose=10)(
                    delayed(_get_metadata)(path) for path in paths
                )
            )
        else:
            metadata_excs = list(map(_get_metadata, paths))
        exceptions = [e for _, e in metadata_excs if e]
        if exceptions:
            lgr.warning("%s", format_metadata_load_failures(metadata_excs, len(paths)))
            for m, e in metadata_excs:
                if not e:
                    continue
                try:
                    fmt = list(e[-1].format())
                except AttributeError as exc:
                    # Workaround:
                    # https://github.com/agronholm/exceptiongroup/issues/144
                    fmt = [f"Failed to get exception {e} format: {exc}"]
                lgr.debug(
                    "Loading metadata for path %s resulted in following exception:\n%s",
                    m["path"],
                    "\n".join(fmt),
                )

        metadata = [m for m, _ in metadata_excs]

    metadata, skip_invalid = filter_invalid_metadata_rows(metadata)
    if skip_invalid:
        msg = (
            "%d out of %d files were found not containing all necessary "
            "metadata: %s"
            % (
                len(skip_invalid),
                len(metadata) + len(skip_invalid),
                ", ".join(m["path"] for m in skip_invalid),
            )
        )
        if invalid is OrganizeInvalid.FAIL:
            raise ValueError(msg)
        elif invalid is OrganizeInvalid.WARN:
            lgr.warning(msg + " They will be skipped")
        else:
            raise AssertionError(f"Unhandled OrganizeInvalid member: {invalid!r}")

    if not metadata:
        lgr.info("No recordings to organize.")
        return
    if from_export:
        _verify_supplied_ids(metadata)

    originals = {row["path"]: row for row in metadata}
    with ExitStack() as placement:
        state = placement.enter_context(
            checkout(
                root,
                required=force_latest,
                removals=frozenset(acknowledge_removals),
                preview=files_mode is FileOperationMode.DRY,
                initialize=init_inventory,
            )
        )
        public = (
            PublicInventory(
                state,
                allow_archive_lookup and bool(state.identifier),
                force_latest,
                draft_recordings,
            )
            if state is not None
            else None
        )
        metadata = _plan_recordings(
            root, metadata, originals, public, required_fields, identity_checks
        )

        # update metadata with external_file information:
        external_files_missing_in_nwbfiles = [
            len(m["external_file_objects"]) == 0 for m in metadata
        ]

        if all(external_files_missing_in_nwbfiles) and update_external_file_paths:
            lgr.warning(
                "--update-external-file-paths specified but no external_files found "
                "linked to any nwbfile found in %s",
                paths,
            )
        elif (
            not all(external_files_missing_in_nwbfiles)
            and not update_external_file_paths
        ):
            files_list = [
                metadata[no]["path"]
                for no, a in enumerate(external_files_missing_in_nwbfiles)
                if not a
            ]
            raise ValueError(
                "--update-external-file-paths option not specified but found "
                "external media files linked to the nwbfiles "
                f"{', '.join(files_list)}"
            )

        if update_external_file_paths and media_files_mode is None:
            media_files_mode = CopyMode.SYMLINK
            lgr.warning(
                "--media-files-mode not specified, setting to recommended mode: 'symlink'"
            )

        # look for multiple nwbfiles linking to one video:
        if media_files_mode is CopyMode.MOVE:
            videos_list = []
            for meta in metadata:
                for ext_ob in meta["external_file_objects"]:
                    videos_list.extend(ext_ob.get("external_files", []))
            if len(set(videos_list)) < len(videos_list):
                raise ValueError(
                    "multiple nwbfiles linked to one video file, "
                    "provide 'media_files_mode' as copy/symlink/hardlink"
                )

        metadata = _create_external_file_names(metadata)

        # Do not create the destination or even probe link support before the checks.
        if not op.lexists(dandiset_path):
            if files_mode is FileOperationMode.DRY:
                print(f"DRY: os.makedirs {dandiset_path}")
            else:
                os.makedirs(dandiset_path)
        if files_mode is FileOperationMode.AUTO:
            files_mode = detect_link_type(metadata[0]["path"], dandiset_path)

        # we should take additional care about paths if both top_path and
        # provided paths are relative
        use_abs_paths = op.isabs(dandiset_path) or any(
            op.isabs(e["path"]) for e in metadata
        )
        skip_same = []
        acted_upon = []
        if init_inventory:
            if files_mode is FileOperationMode.DRY:
                print(f"DRY: initialize local inventory at {root}")
            elif state is None:
                # The destination did not exist until planning succeeded.
                state = placement.enter_context(
                    checkout(root, required=False, initialize=True)
                )
        if state is not None and state.preview:
            for relative in sorted(state.removals):
                print(f"DRY: acknowledge removal of {relative}")
        elif state is not None:
            if init_inventory:
                state.initialize(root)
            targets = {Path(e["dandi_path"]).as_posix() for e in metadata}
            placement.enter_context(state.placing(root, targets))

        for e in metadata:
            dandi_path = e["dandi_path"]
            dandi_fullpath = op.join(dandiset_path, dandi_path)
            dandi_abs_fullpath = (
                op.abspath(dandi_fullpath)
                if not op.isabs(dandi_fullpath)
                else dandi_fullpath
            )
            dandi_dirpath = op.dirname(dandi_fullpath)  # could be sub-... subdir

            e_path = e["path"]
            e_abs_path = e_path

            if not op.isabs(e_path):
                e_abs_path = op.abspath(e_path)
                if use_abs_paths:
                    e_path = e_abs_path
                elif (
                    files_mode is FileOperationMode.SYMLINK
                ):  # path should be relative to the target
                    e_path = op.relpath(e_abs_path, dandi_dirpath)

            if dandi_abs_fullpath == e_abs_path:
                lgr.debug("Skipping %s since the same in source/destination", e_path)
                skip_same.append(e)
                continue
            elif files_mode is FileOperationMode.SYMLINK and op.realpath(
                dandi_abs_fullpath
            ) == op.realpath(e_abs_path):
                lgr.debug(
                    "Skipping %s since mode is symlink and both resolve to the same path",
                    e_path,
                )
                skip_same.append(e)
                continue

            if (
                files_mode is FileOperationMode.DRY
            ):  # TODO: this is actually a files_mode on top of modes!!!?
                print(f"DRY: {e_path} -> {dandi_path}")
            else:
                if not op.lexists(dandi_dirpath):
                    os.makedirs(dandi_dirpath)
                if files_mode is FileOperationMode.SIMULATE:
                    os.symlink(e_path, dandi_fullpath)
                else:
                    with cache_entries.transfer(
                        originals[e["path"]],
                        Path(dandi_abs_fullpath),
                        copying=files_mode is FileOperationMode.COPY,
                    ):
                        files_mode.as_copy_mode().copy(e_path, dandi_fullpath)
                    acted_upon.append(e)
        if state is not None and files_mode is FileOperationMode.MOVE:
            for row in acted_upon:
                source = Path(row["path"]).absolute()
                if source.is_relative_to(root) and not op.lexists(source):
                    state.local.discard(source.relative_to(root).as_posix())
            state.save()

    cache_entries.prime()
    if acted_upon and in_place:
        # We might need to cleanup a bit - e.g. prune empty directories left
        # by the move in in-place mode
        dirs = {op.dirname(e["path"]) for e in acted_upon}
        for d in sorted(dirs)[::-1]:  # from longest to shortest
            if op.exists(d):
                try:
                    os.rmdir(d)
                    lgr.info("Removed empty directory %s", d)
                except Exception as exc:
                    lgr.debug("Failed to remove directory %s: %s", d, exc)

    # create video file name and re write nwb file external files:
    if update_external_file_paths:
        # Avoid heavy import by importing within function:
        from .pynwb_utils import rename_nwb_external_files

        rename_nwb_external_files(metadata, dandiset_path)
        assert media_files_mode is not None
        organize_external_files(metadata, dandiset_path, media_files_mode)

    def msg_(msg, n, cond=None):
        if hasattr(n, "__len__"):
            n = len(n)
        if cond is None:
            cond = bool(n)
        if not cond:
            return ""
        return msg % n

    lgr.info(
        "Organized %d%s paths%s.%s Visit %s/",
        len(acted_upon),
        msg_(" out of %d", metadata, len(metadata) != len(acted_upon)),
        msg_(" (%d same existing skipped)", skip_same),
        msg_(" %d invalid not considered.", skip_invalid),
        dandiset_path.rstrip("/"),
    )


LABELREGEX = r"[^_*\\/<>:|\"'?%@;.]+"
ORGANIZED_FILENAME_REGEX = (
    rf"sub-{LABELREGEX}"
    rf"(_ses-{LABELREGEX})?"
    rf"(_(tis|slice|cell|desc|probe|obj)-{LABELREGEX})*"
    r"(_[a-z]+(\+[a-z]+)*)?"
    r"\.nwb"
)
ORGANIZED_FOLDER_REGEX = rf"sub-{LABELREGEX}"

#: Regular expression for a BIDS label: since BIDS 1.11.0 it may contain "+"
#: (see `_sanitize_label`)
BIDS_LABEL_REGEX = r"[0-9a-zA-Z+]+"


def validate_organized_path(
    asset_path: str, filepath: Path, dandiset_path: Path
) -> list[ValidationResult]:
    """
    :param str asset_path:
        The forward-slash-separated path to the asset within its local Dandiset
        (i.e., relative to the Dandiset's root)
    :param pathlib.Path filepath:
        The actual filesystem path of the asset (used to construct
        `ValidationResult` objects)
    :param pathlib.Path dandiset_path:
        The path to the root of the Dandiset (used to construct
        `ValidationResult` objects)
    """
    path = PurePosixPath(asset_path)
    if path.suffix != ".nwb":
        return []
    errors = []
    if not re.fullmatch(ORGANIZED_FILENAME_REGEX, path.name):
        errors.append(
            ValidationResult(
                id="DANDI.NON_DANDI_FILENAME",
                origin=ORIGIN_VALIDATION_DANDI_LAYOUT,
                severity=Severity.ERROR,
                scope=Scope.FILE,
                path=filepath,
                message="Filename does not conform to DANDI standard",
                path_regex=ORGANIZED_FILENAME_REGEX,
                dandiset_path=dandiset_path,
            )
        )
    if not (
        len(path.parent.parts) == 1
        and re.fullmatch(ORGANIZED_FOLDER_REGEX, str(path.parent))
    ):
        errors.append(
            ValidationResult(
                id="DANDI.NON_DANDI_FOLDERNAME",
                origin=ORIGIN_VALIDATION_DANDI_LAYOUT,
                severity=Severity.ERROR,
                scope=Scope.FOLDER,
                path=filepath,
                message="File is not in folder at root with subject name",
                path_regex=ORGANIZED_FOLDER_REGEX,
                dandiset_path=dandiset_path,
            )
        )
    if not errors:
        m = re.match(ORGANIZED_FOLDER_REGEX, path.name)
        assert m
        if str(path.parent) != m[0]:
            errors.append(
                ValidationResult(
                    id="DANDI.METADATA_MISMATCH_SUBJECT",
                    origin=ORIGIN_VALIDATION_DANDI_LAYOUT,
                    severity=Severity.ERROR,
                    scope=Scope.FILE,
                    path=filepath,
                    message="Filename subject does not match folder name subject",
                    dandiset_path=dandiset_path,
                )
            )
    if not errors and (
        non_bids := [
            f"{entity}-{label}"
            for entity, label in _get_entities(path.name).items()
            if not re.fullmatch(BIDS_LABEL_REGEX, label)
        ]
    ):
        errors.append(
            ValidationResult(
                id="DANDI.NON_BIDS_LABEL",
                origin=ORIGIN_VALIDATION_DANDI_LAYOUT,
                severity=Severity.HINT,
                scope=Scope.FILE,
                path=filepath,
                message=(
                    f"Not BIDS labels: {', '.join(non_bids)}.  BIDS labels consist"
                    " of ASCII letters, digits and '+' only, as `dandi organize`"
                    " now produces them"
                ),
                path_regex=BIDS_LABEL_REGEX,
                dandiset_path=dandiset_path,
            )
        )
    return errors


def validate_organized_path_metadata(
    asset_path: str, metadata: dict, filepath: Path, dandiset_path: Path
) -> list[ValidationResult]:
    """Check that the labels in the name of an organized NWB file match its metadata

    The ``sub-`` and ``ses-`` labels in the file name must correspond to the
    ``subject_id`` and ``session_id`` in the file, i.e., become the same BIDS
    label (see `_sanitize_label`), so labels made by older versions of
    ``dandi organize`` match too.

    :param str asset_path:
        The forward-slash-separated path to the asset within its local Dandiset
    :param dict metadata:
        The metadata of the NWB file, as returned by
        `dandi.metadata.nwb.get_metadata`
    :param pathlib.Path filepath:
        The actual filesystem path of the asset
    :param pathlib.Path dandiset_path:
        The path to the root of the Dandiset
    """
    path = PurePosixPath(asset_path)
    if path.suffix != ".nwb":
        return []
    entities = _get_entities(path.name)
    errors = []
    for field, entity in (("subject_id", "sub"), ("session_id", "ses")):
        value = metadata.get(field)
        label = entities.get(entity)
        if is_undefined(value) or label is None:
            continue
        if _sanitize_label(label) != (expected := _sanitize_label(str(value))):
            errors.append(
                ValidationResult(
                    id=f"DANDI.METADATA_MISMATCH_{field.upper()}",
                    origin=ORIGIN_VALIDATION_DANDI_LAYOUT,
                    severity=Severity.WARNING,
                    scope=Scope.FILE,
                    path=filepath,
                    message=(
                        f"File name has {entity}-{label}, but {field} in the file"
                        f" is {value!r} (which `dandi organize` would name"
                        f" {entity}-{expected})"
                    ),
                    dandiset_path=dandiset_path,
                )
            )
    return errors
