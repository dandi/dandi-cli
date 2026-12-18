from __future__ import annotations

import click

from .base import (
    EnumChoice,
    IntColonInt,
    devel_debug_option,
    devel_option,
    instance_option,
    map_to_click_exceptions,
)
from ..consts import SyncMode
from ..exceptions import UploadValidationError
from ..upload import UploadExisting, UploadValidation, ZarrMode


@click.command()
@click.option(
    "-e",
    "--existing",
    type=EnumChoice(UploadExisting),
    help="What to do if a file found existing on the server. 'skip' would skip"
    "the file, 'force' - force reupload, 'overwrite' - force upload if "
    "either size or modification time differs; 'refresh' - upload only if "
    "local modification time is ahead of the remote.",
    default="refresh",
    show_default=True,
)
@click.option(
    "-J",
    "--jobs",
    "jobs_pair",
    type=IntColonInt(),
    help=(
        "Number of assets to upload in parallel and, optionally, number of"
        " upload threads per asset  [default: 5:5]"
    ),
)
@click.option(
    "--sync",
    is_flag=False,
    flag_value="ask",
    default=None,
    type=EnumChoice(SyncMode),
    help="Delete assets on the server that do not exist locally. "
    "With 'ask' (the default when --sync is passed without a value), prompt before "
    "deleting. With 'do', delete without prompting.",
)
@click.option(
    "--validation",
    help="Controls validation requirements before upload. (Setting this option to a "
    "value other than 'require' is highly discouraged.) "
    "'require' - data must pass validation before upload; "
    "'skip' - no validation is performed on data before upload; "
    "'ignore' - data is validated but upload proceeds regardless of validation results.",
    type=EnumChoice(UploadValidation),
    default="require",
    show_default=True,
)
@click.option(
    "--zarr-mode",
    type=EnumChoice(ZarrMode),
    default="full",
    help=(
        "Zarr sync mode: 'full' (default) syncs completely; "
        "'patch' uploads/updates without deleting remote files."
    ),
    show_default=True,
)
@click.argument("paths", nargs=-1)  # , type=click.Path(exists=True, dir_okay=False))
# &
# Development options:  Set DANDI_DEVEL for them to become available
#
# TODO: should always go to dandi for now
@instance_option()
@devel_option(
    "--allow-any-path",
    help="For development: allow DANDI 'unsupported' file types/paths",
    default=False,
    is_flag=True,
)
@devel_option(
    "--upload-dandiset-metadata",
    help="For development: do upload dandiset metadata",
    default=False,
    is_flag=True,
)
@devel_debug_option()
@map_to_click_exceptions
def upload(
    paths: tuple[str, ...],
    jobs_pair: tuple[int, int] | None,
    sync: str | None,
    dandi_instance: str,
    existing: UploadExisting,
    validation: UploadValidation,
    zarr_mode: ZarrMode,
    # Development options should come as kwargs
    allow_any_path: bool = False,
    upload_dandiset_metadata: bool = False,
    devel_debug: bool = False,
) -> None:
    """
    Upload Dandiset files to DANDI Archive.

    The target Dandiset to upload to must already be registered in the archive,
    and a `dandiset.yaml` file must exist in the common ancestor of the given
    paths (or the current directory, if no paths are specified) or a parent
    directory thereof.

    Local Dandiset should pass validation.  For that, the assets should first
    be organized using the `dandi organize` command.

    By default all .nwb, .zarr, and .ngff assets in the Dandiset (ignoring
    directories starting with a period) will be considered for the upload.  You
    can point to specific files you would like to validate and have uploaded.
    Paths that do not exist are an error, unless --sync is given.
    """
    # Avoid heavy imports by importing with function:
    from ..upload import upload as upload_
    from ..validate._io import validation_companion_path

    if jobs_pair is None:
        jobs = None
        jobs_per_file = None
    else:
        jobs, jobs_per_file = jobs_pair

    ctx = click.get_current_context()
    companion = (
        validation_companion_path(ctx.obj.logfile) if ctx.obj is not None else None
    )

    try:
        upload_(
            paths,
            existing=existing,
            validation=validation,
            dandi_instance=dandi_instance,
            allow_any_path=allow_any_path,
            upload_dandiset_metadata=upload_dandiset_metadata,
            devel_debug=devel_debug,
            jobs=jobs,
            jobs_per_file=jobs_per_file,
            sync=SyncMode(sync) if sync is not None else None,
            zarr_mode=zarr_mode,
            validation_log_path=companion,
        )
    except UploadValidationError as exc:
        raise click.ClickException(str(exc))
