.. _dandi_organize:

:program:`dandi organize`
=========================

::

    dandi [<global options>] organize [<options>] [<path> ...]

(Re)organize files according to their metadata.

The purpose of this command is to take advantage of metadata contained in
:file:`*.nwb` files to provide datasets with consistently-named files whose
names reflect the data they contain.

:file:`*.nwb` files are organized into a hierarchy of subfolders, one per
"subject", e.g. :file:`sub-0001` if an :file:`*.nwb` file contained a Subject
group with ``subject_id=0001``.  Each file in a subject-specific subfolder
follows the pattern::

    sub-<subject_id>[_key-<value>][_mod1+mod2+...].nwb

where the following keys are considered if present in the data:

- ``ses`` — ``session_id``
- ``tis`` — ``tissue_sample_id``
- ``slice`` — ``slice_id``
- ``cell`` — ``cell_id``

and ``modX`` are "modalities" as identified based on detected neural data types
(such as "ecephys", "icephys") per extensions found in `nwb-schema definitions
<https://github.com/NeurodataWithoutBorders/nwb-schema/tree/dev/core>`_.

In addition, an "obj" key with a value corresponding to the crc32 checksum of
"object_id" is added if the aforementioned keys and the list of modalities are
not sufficient to disambiguate different files.

Values become `BIDS labels
<https://bids-specification.readthedocs.io/en/stable/common-principles.html#entities>`_:
each character other than an ASCII letter, an ASCII digit, or ``+`` is replaced
with ``+`` (e.g. ``subject_id=mouse_01`` gives :file:`sub-mouse+01`).  Older
versions of ``dandi`` replaced some characters with ``-`` instead; if the
Dandiset already contains files named that way for the same value (e.g.
:file:`sub-mouse-01`), that name is reused.  Organizing fails if distinct
subject IDs, or distinct session (tissue sample, slice, cell) IDs of a subject,
would get the same label or labels differing only in case.  :ref:`dandi_validate`
reports labels that are not BIDS labels (as a hint), and ``sub-``/``ses-``
labels that do not correspond to the ``subject_id``/``session_id`` in the file
(as a warning).

Before reusing a subject folder, the organizer checks the original
subject ID of every NWB file directly inside it. Even a plain label
like ``sub-Mouse7`` can be misleading if a recording for ``Mouse8``
was placed there. The organizer leaves earlier files in place.

A label like ``sub-A+B`` could come from ``A+B``, ``A_B`` or ``A-B``.
To reuse an ambiguous subject, session, tissue sample, slice or cell label,
the original IDs must agree across the recordings that use it.
The check includes older spellings, even when a dot appears before or
inside a label.

When you supply a JSON Lines metadata export in a :file:`.json` file,
the command verifies these IDs against the current NWB files.
For recordings without a session ID, it derives the session label from
the start time in the NWB file, even if the export lists a different time.
It uses the local metadata cache and reads the file on a cache miss.
If a file is unreadable or an ID differs, the command stops before
organizing any files. Restore the files and regenerate the export.

Adding a second session
-----------------------

If the first recording is named ``sub-X/sub-X.nwb``, a second recording
for the same subject could get the same name. When the two recordings
have distinct, explicit session IDs, the organizer adds the session label
to the new name, for example ``sub-X/sub-X_ses-2.nwb``. It leaves the first
file in place. If the IDs are missing, disagree across sources, or would
produce the same label, the organizer stops. It also stops if the new
path is taken. Use ``--required-field session_id`` from the first addition
to include the session in every name.

When an ID check fails
----------------------

A **conflict** means that the organizer found a different ID in an earlier
recording or its verified draft metadata. Check the two IDs and the path
in the message before grouping the files. Two spellings alone cannot tell
you whether the IDs refer to the same animal.

An **unverified** ID means there is too little evidence to decide.
For example, a recording may be unreadable or the public draft may list
several participants. Restore the file and check its original metadata.
By default either finding stops the addition. The organizer reports the
first example for each field, context and finding, so an unreadable file
cannot hide a conflict in another recording.

You can try a less restrictive policy with a dry run. For example, to
allow missing local IDs under ambiguous labels while still stopping on
known conflicts, run::

    dandi organize -f dry --identity-check ambiguous unverified warn new.nwb

A warning allows placement even though a check failed. Review the
proposed destinations before using this option to write files.
The checks in :ref:`dandi_validate` are separate.

Using cached IDs after dropping git-annex content
------------------------------------------------

A recording can still be checked after you drop its contents if DANDI
read its metadata while it was a locked git-annex link. You can use
this local cache even if you have never uploaded the file.

DANDI keeps its usual filesystem cache for readable files. For a locked
SHA256, SHA256E, SHA512 or SHA512E link in the checkout's
:file:`.git/annex/objects` store, DANDI also saves the original subject,
session, tissue sample, slice and cell IDs under the link path and key.
Before saving the IDs, it verifies the size and digest. This can require
one complete read of the file if its checksum is not cached. A valid older
filesystem entry can supply the IDs without another NWB metadata extraction.

If you annex a file after organizing it, read its metadata once through
the locked link while the content is present. For example, run::

    dandi ls -f json -F subject_id,session_id sub-X/sub-X.nwb

Run this on the machine and in the environment you will use for later
additions. An entry from before annexing cannot identify a missing object.
Changing the key or path requires a matching cache entry.
An unlocked file, an unsupported key or a BIDS dataset uses the usual
filesystem cache only. Setting ``DANDI_CACHE`` to ``ignore`` disables
both lookups. The extra cache requires fscacher 0.5.0 or later.

Cached IDs can verify earlier recordings. They cannot replace source files
for copying, verify an unreadable JSON export input or reveal missing paths.
No archive request is needed to use local IDs. Enabling
:option:`--archive-lookup` separately checks the public draft for missing
paths, even on a cache hit.

Use a complete local copy when adding recordings.
The command checks for missing paths in the local Git index when available.
If the index cannot be read, repair the checkout before continuing.
Use :option:`--archive-lookup` to check the public draft for missing recordings.

You can visit https://dandiarchive.org for a growing collection of
(re)organized dandisets.

Options
-------

.. option:: -d, --dandiset-path <dir>

    The root directory of the Dandiset to organize files under.  If not
    specified, the Dandiset under the current directory is assumed.  For
    'simulate' mode, the target Dandiset/directory must not exist.

.. option:: -f, --files-mode [dry|simulate|copy|move|hardlink|symlink|auto]

    How to relocate the files.

    - ``auto`` [default] — The first of ``symlink``, ``hardlink``, and ``copy``
      that is supported by the local filesystem

    - ``dry`` — No action is performed, suggested renames are printed

    - ``simulate`` — A hierarchy of empty files at :option:`--dandiset-path` is
      created.  Note that the previous layout should be removed prior to this
      operation.

.. option:: --archive-lookup

    Send one search per distinct incoming subject label to the public
    DANDI draft API, with additional requests for later pages.
    The destination needs a draft identifier in :file:`dandiset.yaml`.
    A matching SHA-256 key can identify dropped git-annex content.
    A recording absent from both the checkout and the draft may go undetected.

.. option:: --identity-check <context> <finding> <action>

    Set how to handle an earlier recording when reusing a label. The
    context is ``plain`` for local labels containing only letters and
    digits, ``ambiguous`` for other local labels, or ``archive`` for IDs
    from a draft-only recording or a digest-matched link. The finding is
    ``conflict`` or ``unverified``. The action is ``error`` (the default)
    or ``warn``. Repeat for other combinations. The last setting for
    each combination wins.

    This option never enables archive access. When both a cached ID and a
    digest-matched draft ID are available, a conflict in either source
    counts. If the draft has no matching record, the local check still
    applies. An incomplete Git or draft inventory, invalid input, conflicts
    within the new batch and occupied destinations still stop the command.

.. option:: --invalid [fail|warn]

    What to do if files without sufficient metadata are encountered  [default:
    ``fail``]

.. option:: -J, --jobs N

    Number of parallel jobs to use while organizing, e.g., for extracting the
    metadata from the files  [default: one per CPU core]

.. option:: --media-files-mode [copy|move|symlink|hardlink]

    How to relocate video files referenced by NWB files [default: ``symlink``]

.. option:: --required-field <field>

    Force a given field to be included in the organized filename of any file
    for which it is nonempty.  Can be specified multiple times.

    The valid field names are:

    - ``subject_id`` (already required by default)
    - ``session_id``
    - ``tissue_sample_id``
    - ``slice_id``
    - ``cell_id``
    - ``probe_ids``
    - ``obj_id``
    - ``modalities`` (already required by default)
    - ``extension`` (already required by default)

.. option:: --update-external-file-paths

    Rewrite the ``external_file`` arguments of ImageSeries in NWB files.  The
    new values will correspond to the new locations of the video files after
    being organized.  This option requires :option:`--files-mode` to be
    "``copy``" or "``move``".

Development Options
-------------------

The following options are intended only for development & testing purposes.
They are only available if the :envvar:`DANDI_DEVEL` environment variable is
set to a nonempty value.

.. option:: --devel-debug

    Do not use pyout callbacks, do not swallow exceptions, do not parallelize.
