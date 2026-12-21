from __future__ import annotations

from collections.abc import Sequence
import os

import click

from .base import (
    ChoiceList,
    EnumChoice,
    IntColonInt,
    instance_option,
    map_to_click_exceptions,
)
from ..consts import SyncMode
from ..dandiarchive import _dandi_url_parser, parse_dandi_url
from ..dandiset import Dandiset
from ..download import DownloadBIDS, DownloadExisting, DownloadFormat, PathType
from ..utils import get_instance, joinurl

_examples = """
EXAMPLES:

\b
 - Download only the dandiset.yaml
   dandi download --download dandiset.yaml DANDI:000027
\b
 - Download only dandiset.yaml if there is a newer version
   dandi download https://identifiers.org/DANDI:000027 --existing refresh
\b
 - Download only the assets
   dandi download --download assets DANDI:000027
\b
 - Download all from a specific version
   dandi download DANDI:000027/0.210831.2033
\b
 - Download a specific directory
   dandi download dandi://DANDI/000027@0.210831.2033/sub-RAT123/
\b
 - Download a specific file
   dandi download dandi://DANDI/000027@0.210831.2033/sub-RAT123/sub-RAT123.nwb
"""


# The use of f-strings apparently makes this not a proper docstring, and so
# click doesn't use it unless we explicitly assign it to `help`:
@click.command(
    help=f"""\
Download files or entire folders from DANDI.

\b
{_dandi_url_parser.resource_identifier_primer}

\b
{_dandi_url_parser.known_patterns}

{_examples}

"""
)
@click.option(
    "-o",
    "--output-dir",
    help="Directory where to download to (directory must exist). "
    "Files will be downloaded with paths relative to that directory. ",
    type=click.Path(exists=True, dir_okay=True, file_okay=False),
    default=os.curdir,
)
@click.option(
    "-e",
    "--existing",
    type=EnumChoice(DownloadExisting),
    # TODO: verify-reupload (to become default)
    help="How to handle paths that already exist locally. "
    "For 'error', if the local file exists, display an error and skip downloading that asset. "
    "For 'skip', if the local file exists, skip downloading that asset. "
    "For 'overwrite', if the local file exists, overwrite that asset. "
    "For 'overwrite-different', if the local file's hash is the same as on the server, the asset "
    "is skipped; otherwise, it is redownloaded. "
    "For 'refresh', if the local file's size and mtime are the same as on the server, the asset "
    "is skipped; otherwise, it is redownloaded.",
    default="error",
    show_default=True,
)
@click.option(
    "-f",
    "--format",
    help="Choose the format/frontend for output. TODO: support all of the ls",
    type=EnumChoice(DownloadFormat),
    default="pyout",
)
@click.option(
    "--path-type",
    type=EnumChoice(PathType),
    default="exact",
    help="Whether to interpret asset paths in URLs as exact matches or glob patterns",
    show_default=True,
)
@click.option(
    "-J",
    "--jobs",
    type=IntColonInt(),
    help="Number of parallel download jobs and, optionally number of subjobs per Zarr asset",
    default="6",  # TODO: come up with smart auto-scaling etc
    show_default=True,
)
@click.option(
    "--download",
    "download_types",
    type=ChoiceList(["dandiset.yaml", "assets"]),
    help="Comma-separated list of elements to download",
    default="all",
    show_default=True,
)
@click.option(
    "--preserve-tree",
    is_flag=True,
    help=(
        "When downloading only part of a Dandiset, also download"
        " `dandiset.yaml` (unless downloading an asset URL that does not"
        " include a Dandiset ID) and do not strip leading directories from asset"
        " paths.  Implies `--download all`."
    ),
)
@click.option(
    "--bids",
    type=EnumChoice(DownloadBIDS),
    default="auto",
    show_default=True,
    help=(
        "Whether to treat the Dandiset as a BIDS dataset, i.e., to list the"
        " downloaded `dandiset.yaml` in the `.bidsignore` file next to it, so that"
        " BIDS validation does not flag it.  With 'auto', this is done if the"
        " Dandiset has a `dataset_description.json` at its root, in the archive"
        " or locally."
    ),
)
@click.option(
    "--sync",
    is_flag=False,
    flag_value="ask",
    default=None,
    type=EnumChoice(SyncMode),
    help="Delete local assets that do not exist on the server. "
    "With 'ask' (the default when --sync is passed without a value), prompt before "
    "deleting. With 'do', delete without prompting.",
)
@click.option(
    "--zarr",
    "zarr_filters",
    multiple=True,
    metavar="FILTER",
    help=(
        "Filter entries within Zarr assets. Format: TYPE:PATTERN where TYPE "
        "is 'glob', 'path', or 'regex'. Predefined: 'metadata'. "
        "Can be specified multiple times (OR logic)."
    ),
)
@instance_option(
    default=None,
    help=(
        "DANDI Archive instance to download from. If any URLs are provided,"
        " they must point to the given instance. If no URL is provided, and"
        " there is a local dandiset.yaml file, the Dandiset with the identifier"
        " given in the file will be downloaded from the given instance."
    ),
)
# Might be a cool feature, not unlike verifying a checksum, we verify that
# downloaded file passes the validator, and if not -- alert
# @click.option(
#     "--validation",
#     "validation",
#     type=click.Choice(["require", "skip", "ignore"]),
#     default="require",
# )
# @devel_option(
#     "--develop-debug",
#     help="For development: do not use pyout callbacks, do not swallow exception",
#     default=False,
#     is_flag=True,
# )
@click.argument("url", nargs=-1)
@map_to_click_exceptions
def download(
    url: Sequence[str],
    output_dir: str,
    existing: DownloadExisting,
    jobs: tuple[int, int],
    format: DownloadFormat,
    download_types: set[str],
    sync: str | None,
    zarr_filters: tuple[str, ...],
    dandi_instance: str,
    path_type: PathType,
    preserve_tree: bool,
    bids: DownloadBIDS,
) -> None:
    # We need to import the download module rather than the download function
    # so that the tests can properly patch the function with a mock.
    from .. import download

    if dandi_instance is not None:
        instance = get_instance(dandi_instance)
        if url:
            for u in url:
                parsed_url = parse_dandi_url(u)
                if parsed_url.instance != instance:
                    raise click.UsageError(
                        f"{u} does not point to {dandi_instance!r} instance"
                    )
        else:
            try:
                dandiset_id = Dandiset(os.curdir).identifier
            except ValueError:
                # No Dandiset here; leave `url` alone
                pass
            else:
                if instance.gui is not None:
                    url = [joinurl(instance.gui, f"/#/dandiset/{dandiset_id}/draft")]
                else:
                    url = [joinurl(instance.api, f"/dandisets/{dandiset_id}/")]

    return download.download(
        url,
        output_dir,
        existing=existing,
        format=format,
        jobs=jobs[0],
        jobs_per_zarr=jobs[1],
        get_metadata="dandiset.yaml" in download_types or preserve_tree,
        get_assets="assets" in download_types or preserve_tree,
        preserve_tree=preserve_tree,
        sync=SyncMode(sync) if sync is not None else None,
        zarr_filters=zarr_filters,
        path_type=path_type,
        bids=bids,
        # develop_debug=develop_debug
    )
