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

    The BIDS schema for bids-validator-deno_ to validate BIDS datasets against,
    passed as is as its ``--schema`` option: e.g., a tag of a BIDS release
    (``v1.10.0``), ``stable``, ``latest``, or the URL of a JSON schema.  By
    default, the schema bundled with bids-validator-deno is used.  This option
    can also be set with the :envvar:`DANDI_BIDS_SCHEMA` environment variable.

    The installed bids-validator-deno has to support the schema: version 3.1.0,
    e.g., fails with ``v1.9.0``.  A failure to load or use the schema is
    reported as a ``BIDS.VALIDATOR_ERROR`` error.

    If its own ``BIDS_SCHEMA`` environment variable is set, bids-validator-deno
    uses that schema instead, and a warning says so.

.. option:: --load <file>

    Instead of running validation, load previously saved results from the
    given JSON Lines file (e.g., an automatically saved companion file) and
    render them.  Can be specified multiple times; cannot be combined with
    paths.

.. _bids-validator-deno: https://pypi.org/project/bids-validator-deno/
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
