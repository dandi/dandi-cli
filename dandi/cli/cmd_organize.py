from __future__ import annotations

import click

from .base import (
    EnumChoice,
    dandiset_path_option,
    devel_debug_option,
    map_to_click_exceptions,
)
from ..consts import dandi_layout_fields
from ..organize import CopyMode, FileOperationMode, OrganizeInvalid
from ..support.identity import (
    IDENTITY_ACTIONS,
    IDENTITY_CONTEXTS,
    IDENTITY_FINDINGS,
    IdentityRules,
)


@click.command()
@dandiset_path_option(
    help="The root directory of the Dandiset to organize files under. "
    "By default, search this directory and its parents for the nearest Dandiset. "
    "Use -d to choose the destination explicitly when projects are nested. "
    "For 'simulate' mode, the target Dandiset/directory must not exist.",
    type=click.Path(dir_okay=True, file_okay=False),
)
@click.option(
    "--invalid",
    help="What to do if files without sufficient metadata are encountered.",
    type=EnumChoice(OrganizeInvalid),
    default="fail",
    show_default=True,
)
@click.option(
    "-f",
    "--files-mode",
    help="If 'dry', print proposed paths without placing files. "
    "The command can still make requests and update caches. "
    "If 'simulate' - hierarchy of empty files at --dandiset-path is created. "
    "Note that previous layout should be removed prior to this operation.  "
    "If 'auto' - whichever of symlink, hardlink, copy is allowed by system. "
    "The other modes (copy, move, symlink, hardlink) define how data files "
    "should be made available.",
    type=EnumChoice(FileOperationMode),
    default="auto",
    show_default=True,
)
@click.option(
    "--update-external-file-paths",
    is_flag=True,
    default=False,
    help="Rewrite the 'external_file' arguments of ImageSeries and the 'data' of "
    "ExternalImage in NWB files. The new values will correspond to the new locations "
    "of the referenced media files after being organized. "
    "This option requires --files-mode to be 'copy' or 'move'",
)
@click.option(
    "--media-files-mode",
    type=EnumChoice(CopyMode),
    default=None,
    help="How to relocate media files referenced by NWB files",
)
@click.option(
    "--required-field",
    "required_fields",
    type=click.Choice(list(dandi_layout_fields)),
    multiple=True,
    help=(
        "Force a given field to be included in the organized filename of any"
        " file for which it is nonempty.  Can be specified multiple times."
    ),
)
@click.argument("paths", nargs=-1, type=click.Path(exists=True))
@click.option("-J", "--jobs", type=int, help="Number of jobs during organization")
@click.option(
    "--init-inventory",
    is_flag=True,
    help="Start a local recording inventory for a new, unregistered Dandiset. "
    "Use once, before or with the first addition. The destination must be "
    "empty except for an optional dandiset.yaml. No Git or archive access is needed.",
)
@click.option(
    "--acknowledge-removal",
    "acknowledge_removals",
    metavar="PATH",
    multiple=True,
    help="When adding a recording, confirm that you intentionally removed "
    "an untracked recording for the same subject. Give its exact old path "
    "relative to the Dandiset root. Repeat for each removal. A dry run only "
    "previews the change.",
)
@click.option(
    "--allow-archive-lookup",
    is_flag=True,
    help="Allow subject-specific public draft searches only when the available "
    "inventory or IDs are insufficient. The search sends a subject pattern.",
)
@click.option(
    "--force-latest",
    "--archive-lookup",
    "force_latest",
    is_flag=True,
    help="Require a live public draft search for each incoming subject, even "
    "with complete local evidence. Sends subject patterns to the archive.",
)
@click.option(
    "--identity-check",
    "identity_checks",
    metavar="CONTEXT FINDING ACTION",
    multiple=True,
    type=(
        click.Choice(IDENTITY_CONTEXTS),
        click.Choice(IDENTITY_FINDINGS),
        click.Choice(IDENTITY_ACTIONS),
    ),
    help="Choose error (default) or warn for each finding. A conflict means IDs "
    "differ, unverified means an ID is unknown, and inventory means recording "
    "paths may be missing. Use plain for local labels with only letters and "
    "digits, ambiguous for other local labels, or archive for draft evidence. "
    "Ambiguous additions need a complete inventory. Add --identity-check plain "
    "inventory error to require completeness for plain additions too. "
    "Repeat as needed. Warnings allow placement and can mix different IDs.",
)
@devel_debug_option()
@map_to_click_exceptions
def organize(
    paths: tuple[str, ...],
    required_fields: tuple[str, ...],
    dandiset_path: str | None,
    invalid: OrganizeInvalid,
    files_mode: FileOperationMode,
    media_files_mode: CopyMode | None,
    update_external_file_paths: bool,
    jobs: int | None,
    allow_archive_lookup: bool = False,
    force_latest: bool = False,
    devel_debug: bool = False,
    identity_checks: IdentityRules = (),
    acknowledge_removals: tuple[str, ...] = (),
    init_inventory: bool = False,
) -> None:
    """(Re)organize NWB files according to their metadata.

    The purpose of this command is to take advantage of metadata contained in
    .nwb files to provide datasets with consistently-named files whose names
    reflect the data they contain.

    .nwb files are organized into a hierarchy of subfolders, one per "subject",
    e.g., `sub-0001` if an .nwb file contained a Subject group with
    `subject_id=0001`.  Each file in a subject-specific subfolder follows the
    pattern:

        sub-<subject_id>[_key-<value>][_mod1+mod2+...].nwb

    where the following keys are considered if present in the data:

    \b
        ses -- session_id
        tis -- tissue_sample_id
        slice -- slice_id
        cell -- cell_id

    and `modX` are "modalities" as identified based on detected neural data
    types (such as "ecephys", "icephys") per extensions found in nwb-schema
    definitions:
    https://github.com/NeurodataWithoutBorders/nwb-schema/tree/dev/core

    In addition, an "obj" key with a value corresponding to the crc32 checksum
    of "object_id" is added if the aforementioned keys and the list of
    modalities are not sufficient to disambiguate different files.

    Values become BIDS labels: each character other than an ASCII letter, an
    ASCII digit, or "+" is replaced with "+" (e.g. `subject_id=mouse_01` gives
    `sub-mouse+01`).  Older versions of dandi replaced some characters with "-"
    instead; if the Dandiset already contains files named that way for the
    same value (e.g. `sub-mouse-01`), that name is reused.  Organizing fails if
    distinct subject IDs, or distinct session (tissue sample, slice, cell) IDs
    of a subject, would get the same label or labels differing only in case.

    Before reusing a subject folder, the command checks the subject IDs
    of the recordings already there, even for names like sub-Mouse7.
    It also checks ambiguous session, tissue sample, slice and cell labels.
    A conflicting ID or insufficient evidence stops the operation by default.
    For a JSON Lines export, the command verifies IDs against current files before
    using them. It uses the local metadata cache and reads files on a miss.
    It caches original NWB metadata after copying, moving or hard-linking
    unchanged recordings.

    Organize additions against an up-to-date local copy of the Dandiset.
    A partial download can hide conflicts. In a Git checkout, restore missing
    tracked paths first. Before dropping a locked git-annex file, read
    its metadata with dandi ls while the content is available. The CLI
    can then verify IDs offline using the same link path and checksum.

    For a registered DANDI draft, the command tries to refresh the public
    manifest using only the Dandiset ID. Setting DANDI_INSTANCE to another
    archive disables public requests and reuse of saved production records.
    A saved manifest or complete Git checkout can supply paths offline.
    The manifest can lag behind draft edits. Upload checks the target draft
    separately.

    Use --allow-archive-lookup to permit subject searches for missing
    evidence, or --force-latest to require a current draft search. These
    options send subject patterns. A matching dropped SHA-256 link can
    identify the archived content. Archive IDs can be edited separately
    from IDs in the NWB file.

    You can visit https://dandiarchive.org for a growing collection of
    (re)organized dandisets.
    """
    from ..organize import organize

    organize(
        paths,
        dandiset_path=dandiset_path,
        invalid=invalid,
        files_mode=files_mode,
        devel_debug=devel_debug,
        update_external_file_paths=update_external_file_paths,
        media_files_mode=media_files_mode,
        required_fields=required_fields,
        jobs=jobs,
        allow_archive_lookup=allow_archive_lookup,
        force_latest=force_latest,
        identity_checks=identity_checks,
        acknowledge_removals=acknowledge_removals,
        init_inventory=init_inventory,
    )
