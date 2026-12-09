.. _dandi_validate:

:program:`dandi validate`
=========================

::

    dandi [<global options>] validate [<options>] [<path> ...]

Validate files for data standards compliance.

Exits with non-zero exit code if any file is not compliant.

Validating Zarr assets requires zarr-python 3 and zarr-metadata, which the
``zarr`` extra installs (``pip install "dandi[zarr]"``).  Without them, each
Zarr asset is reported with ``dandi_zarr.zarr_python_required``.

The validation results are automatically saved as a JSON Lines companion file
next to the dandi-cli log file (unless :option:`--output` is used or
:option:`--load` is active).  Use :option:`--load` to re-render saved results
later with different grouping, filtering, or format options.

Options
-------

.. option:: -g, --grouping [none|path|severity|id|validator|standard|dandiset]

    How to group the reported results.  Repeat the option for hierarchical
    nesting, e.g., ``-g severity -g id``.  [default: ``none``]

.. option:: --ignore REGEX

    Ignore any validation results whose ID matches the given regular
    expression

.. option:: --min-severity [INFO|HINT|WARNING|ERROR|CRITICAL]

    Only display results with severities at or above this level  [default:
    ``HINT``]

.. option:: -f, --format [text|json|json_pp|json_lines|yaml]

    Output format  [default: ``text``]

.. option:: -o, --output <file>

    Write the output to the given file instead of standard output.  This
    requires a structured :option:`--format`; if none is given, the format is
    inferred from the file's extension (``.json``, ``.jsonl``, ``.yaml``, or
    ``.yml``).  :option:`--grouping` cannot be combined with the ``json_lines``
    format.

.. option:: --summary, --no-summary

    Whether to show summary statistics (counts of results by severity,
    validator, and standard) after the results  [default: ``--no-summary``]

.. option:: --max-per-group N

    Limit the number of results shown per group (or in total when not
    grouping); the excess is replaced by a count of omitted results

.. option:: --missing-file-content [error|only-non-data|skip]

    How to handle files whose content is unavailable, such as the broken
    symbolic links of a DataLad_ dataset (a git-annex_ repository) whose
    content has not been fetched:

    ``error``
        Emit a concise ``DANDI.FILE_CONTENT_MISSING`` error for each such file
        (default)

    ``skip``
        Skip each such file, emitting a warning

    ``only-non-data``
        Skip content-dependent validators (pynwb, nwbinspector, ...) for each
        such file but still validate its path layout

.. option:: --bids-schema <URL-or-tag>

    The BIDS schema to validate BIDS datasets against, and to extract the
    metadata of their assets by: a tag of a BIDS release (e.g., ``v1.10.0``),
    ``stable``, ``latest`` (the schema of that version of the BIDS
    specification), or the URL of a JSON schema (a local file as
    ``file:///<absolute path>``).  The schema is fetched (a ``file:`` URL is
    read in place), cached in the user's cache directory (e.g.,
    ``~/.cache/dandi-cli/bids-schemas/`` on Linux), and given to both
    bids-validator-deno_ and bidsschematools_, so that they use the same
    schema.  The cached copy of a schema requested by the tag of a BIDS release
    is reused as is (delete it to have it fetched anew); any other is checked
    for a newer version first, and used as is if that check fails (e.g.,
    offline).  A schema that cannot be obtained fails the command.

    This option can also be set with the :envvar:`BIDS_SCHEMA` environment
    variable, which also applies wherever else BIDS datasets are validated or
    their metadata is extracted (e.g., by ``dandi upload``).  It is not passed
    on to bids-validator-deno, so it does not override this option there.  By
    default, each of them uses the schema it is bundled with, and these may
    differ.

    The installed bids-validator-deno and bidsschematools have to support the
    schema.  A failure of bids-validator-deno (version 3.1.0, e.g., fails with
    ``v1.9.0``) is reported as a ``BIDS.VALIDATOR_ERROR`` error, and one of
    bidsschematools as a ``dandi.SOFTWARE_ERROR`` error for each asset whose
    metadata it fails to extract.

.. option:: --load <file>

    Instead of running validation, load previously saved results from the
    given JSON Lines file (e.g., an automatically saved companion file) and
    render them.  Can be specified multiple times; cannot be combined with
    paths.

.. _bids-validator-deno: https://pypi.org/project/bids-validator-deno/
.. _bidsschematools: https://pypi.org/project/bidsschematools/
.. _DataLad: https://www.datalad.org
.. _git-annex: https://git-annex.branchable.com


Development Options
-------------------

The following options are intended only for development & testing purposes.
They are only available if the :envvar:`DANDI_DEVEL` environment variable is
set to a nonempty value.

.. option:: --allow-any-path

    Validate all file types, not just NWBs and Zarrs

.. option:: --devel-debug

    Do not use pyout callbacks, do not swallow exceptions, do not parallelize.

.. option:: --schema <version>

    Validate against new schema version
