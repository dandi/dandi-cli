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

Adding recordings to an existing Dandiset
-----------------------------------------

A partial copy can omit an entire subject folder. Even if the organizer
knows the IDs of every visible recording, it may be missing the one that
would reveal a conflict. The **inventory** is the list of recording paths.
A git-annex link still counts as a path when its content is dropped.

By default, the organizer needs evidence that the inventory is complete
for a subject if any incoming subject, session, tissue sample, slice or
cell ID produces a label containing ``+``. This includes a literal ``+``.
For example, a session ID of ``day_1`` triggers this check even if the
subject is ``Mouse7``. The check covers NWB files directly inside matching
subject folders, including older spellings.

- **Starting a new project.** An absent or empty destination accepts the
  first batch. After that, a directory of files alone cannot establish
  which paths should be present. Organize a batch together when possible.
- **Working in a Git checkout.** The organizer checks the last commit
  and index against the working directory. It also includes visible
  recordings added since the commit. This works offline even when the
  Dandiset has an identifier. The checkout needs a readable commit and
  index, the relevant recording paths and any tracked Dandiset metadata.
  Initializing Git alone is insufficient.
- **Working in a copy without Git.** For a public Dandiset, check the
  identifier in :file:`dandiset.yaml` and use :option:`--archive-lookup`
  to include the current draft. A local asset list, a timestamp or a
  matching file count cannot establish completeness. For a new local
  project, verify the paths and commit them to Git before adding more
  recordings.

For example, preview two sessions offline in a complete checkout::

    dandi organize -f dry session1.nwb session2.nwb

To include the public draft in the same check, run::

    dandi organize -f dry --archive-lookup session1.nwb session2.nwb

If Git reports a missing recording, restore the path or commit its removal
if intentional. Repair an unreadable index before retrying. A public draft
cannot establish which unpublished files were in a local checkout.
A recording missing from both sources can still go undetected, as can
changes made after the draft search.

A complete local snapshot can be older than the draft. Before writing,
:ref:`dandi_upload` checks the selected additions against the current
draft on the target archive, even if you used :option:`--archive-lookup`
while organizing.

If all incoming labels contain only letters and digits, the organizer
still checks the IDs in a matching subject folder and stops on a known
Git problem. It does not ordinarily require proof that every path is
present. Use ``--identity-check plain inventory error`` to require that
proof for plain labels too.

When the organizer stops
------------------------

The organizer reports three findings separately. Each stops the addition
by default. A single command can report several problems, including a
conflict in one file and an unreadable ID in another.

- **Conflict** (``conflict``). An earlier ID differs from the incoming ID.
  Check the path and both IDs before grouping the files. Only the data
  owner can say whether two IDs refer to the same animal.
- **Insufficient identity evidence** (``unverified``). The organizer knows
  about an earlier recording but cannot verify its ID. Restore the file
  or check that the original metadata is available for its git-annex link.
- **Insufficient inventory evidence** (``inventory``). The organizer cannot
  establish which paths should be present. Check the destination and Git
  checkout. For a public draft, retry with :option:`--archive-lookup`.

To see where files would go if you allowed an uncertain local inventory
but still required matching IDs for known recordings, use a dry run::

    dandi organize -f dry --identity-check ambiguous inventory warn new.nwb

A warning allows placement even if a missing folder hides a different ID.
Changing the inventory rule leaves the conflict and unverified ID rules
in force. The checks in :ref:`dandi_validate` are separate.

Using cached IDs after dropping git-annex content
-------------------------------------------------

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

    Set ``error`` or ``warn`` independently for ``conflict``, ``unverified``
    and ``inventory``. The local contexts are ``plain`` for labels with only
    letters and digits and ``ambiguous`` for other labels. An inventory
    finding uses ``ambiguous`` if any incoming ID for that subject produces
    an ambiguous label. An ID finding uses the label being checked.

    The ``archive`` context covers a failed draft listing and IDs from
    draft-only recordings or digest-matched links. For example,
    ``--identity-check archive inventory warn`` allows an incomplete draft
    listing. A conflicting ID on an earlier page still stops the addition.
    This option never enables archive requests.

    Repeat for other combinations. The last setting for each combination
    wins. When both a cached ID and a digest-matched draft ID are available,
    a conflict in either source counts. Invalid inputs, collisions within
    the new batch and occupied destinations still stop the command.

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
