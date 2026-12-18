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

An absent or empty destination accepts the first batch.
After that, the files in a directory alone cannot show whether a recording
or even a whole subject folder is missing.

In a Git checkout, the organizer compares the last commit and index with
the working directory. It includes visible additions since the commit.
A complete checkout works offline. It needs a readable commit and index,
the relevant recording paths and any tracked Dandiset metadata.

If all incoming labels contain only letters and digits, the organizer
still checks IDs in matching subject folders and stops on known missing
local paths. Use ``--identity-check plain inventory error`` to require
evidence of completeness for these labels too.

Starting a new Dandiset without Git
-----------------------------------

If you plan to add recordings over time, start a local inventory before the
first addition.
For example, to start a new Dandiset called ``study`` and add two sessions
on separate occasions, run::

    dandi organize -d study --init-inventory
    dandi organize -d study -f copy session1.nwb
    dandi organize -d study -f copy session2.nwb

You can also include the first recording in the initialization command.
The destination can be absent, empty or contain only an unregistered
:file:`dandiset.yaml`. Initialization never registers the Dandiset or sends
an archive request.
You cannot initialize an existing collection to bypass an inventory check.

The organizer saves the paths in your private DANDI cache.
The marker file :file:`.dandi/organize-id` contains a random identifier that
links this directory to the saved inventory.
Keep both.
Copying the directory does not give another copy a verified inventory.
The organizer can detect missing files it has seen, including unpublished
additions.
It cannot detect a file added and removed between runs.

For nested projects, use :option:`-d` to specify the destination.
If only the saved inventory remains, the organizer stops before searching
for a Dandiset in a parent directory.
Restore the original marker or specify the intended destination.
The selected Dandiset still needs to pass its inventory checks.
If the marker, saved inventory and :file:`dandiset.yaml` are all missing,
the directory looks like an ordinary subdirectory.

Once you register the Dandiset and add its identifier to
:file:`dandiset.yaml`, the organizer still checks for missing local files.
It also needs a Git checkout or archive evidence for ambiguous additions.

Using a public draft
--------------------

For a registered Dandiset on the public DANDI Archive, the organizer
tries to fetch or refresh the whole draft manifest (:file:`assets.jsonld`)
from Amazon S3 by default. Even a minimal :file:`dandiset.yaml` containing
``identifier: DANDI:001203`` enables this request. The organizer skips it
if the metadata indicates restricted access, a published version or a
different archive. The anonymous request discloses the Dandiset ID.
It sends no credentials, incoming subject labels or local paths.

If you work on another archive, set ``DANDI_INSTANCE`` to its name or URL.
For example, set ``DANDI_INSTANCE=dandi-sandbox`` for the sandbox.
The organizer then skips both production requests and saved production
evidence, even if the Dandiset ID also exists on the public archive.
Use a complete Git checkout in this case.
Public draft searches require the production archive.

The manifest can reveal a subject folder missing from a partial download.
The organizer warns about missing recordings, reserves their paths and
checks their archived IDs. If the refresh fails, it can use a saved
manifest, a saved search for that subject or a complete Git checkout.
The organizer uses the manifest's ETag to avoid downloading an unchanged
copy. The archive generates manifests asynchronously, so even a freshly
downloaded manifest can lag behind the draft.

Removing or renaming a local recording
--------------------------------------

The organizer remembers unpublished recordings in an initialized project
or a local copy of a registered public draft.
If a recording disappears, the organizer can stop the next addition to
that subject.
Even a live draft search cannot tell whether you meant to remove a file
that you never uploaded.

Restore the missing file if the removal was accidental.
If you deliberately removed or renamed an untracked recording, give its
old path relative to the Dandiset root when adding a recording for the
same subject.
For example, to add a second session after removing the first, run::

    dandi organize -f copy --acknowledge-removal sub-X+Y/sub-X+Y_ses-1.nwb session2.nwb

Repeat :option:`--acknowledge-removal` for each missing path.
The organizer updates the local inventory after successful placement.
It still checks every other local recording and any matching archive
records, including one at the old path.
If Git tracks the file, restore it or commit the intentional removal
instead. A git-annex link with dropped content still counts as present.

Checking the current draft
--------------------------

By default, the organizer never sends a subject pattern to the archive.
To permit a public draft search when paths or IDs are uncertain, run::

    dandi organize -f dry --allow-archive-lookup session1.nwb session2.nwb

The organizer skips the search if it already has the paths and IDs it needs.
To require a live search for every incoming subject, even when the
manifest and local files agree, run::

    dandi organize -f dry --force-latest session1.nwb session2.nwb

Both options allow the archive to see the subject patterns. A failed
search stops placement by default. A dry run previews placement and
can still make requests and update caches.

The organizer saves complete searches for later additions to the same
local copy.
If a changed manifest disagrees with a saved search about a subject's
paths, asset identifiers, digests or recorded IDs, the organizer stops by
default.
A replacement asset can reuse the same path and bytes.
Either option above lets the organizer check the current draft again.

Before writing, :ref:`dandi_upload` checks the selected additions against
the current draft on the target archive, even if you used
:option:`--force-latest` while organizing.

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
  checkout. For a public draft, retry with :option:`--allow-archive-lookup`.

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

DANDI caches NWB metadata for readable files. After verifying placement,
the organizer can also cache that metadata at the new path so the next
addition can reuse it without reopening the file.

For a locked SHA256, SHA256E, SHA512 or SHA512E link in the checkout's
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
filesystem cache only. The extra cache requires fscacher 0.5.0 or later.

DANDI keeps archived IDs separate from IDs read from NWB files. For a
dropped SHA256 or SHA256E link, a matching path and SHA-256 digest let
the organizer use the archived IDs. Someone can edit the archive metadata
independently, so the digest cannot prove those IDs match the NWB fields.
A conflict in either source counts. A replacement at the same path must
supply its own IDs.

If an archive record lacks a required ID, the organizer can use the ID from
a readable local file at that path when its SHA-256 digest matches.
This check can read the whole file once if the digest is not cached.
If the digest differs or cannot be verified, the local file cannot identify
the archived recording.
Use :option:`--allow-archive-lookup` to check for updated metadata.

Cached IDs cannot replace source files for copying or verify an unreadable
input from a JSON export. Setting ``DANDI_CACHE`` to ``ignore`` bypasses
cached IDs and saved archive evidence. The organizer can still make
requests and keeps track of local paths to protect unpublished additions.

You can visit https://dandiarchive.org for a growing collection of
(re)organized dandisets.

Options
-------

.. option:: -d, --dandiset-path <dir>

    The root directory of the Dandiset to organize files under.
    By default, the organizer looks in the current directory and then its
    parents, stopping at the first ``dandiset.yaml`` or local inventory marker.
    With :option:`--init-inventory`, it starts in the current directory.
    For 'simulate' mode, the target directory must not exist.

.. option:: -f, --files-mode [dry|simulate|copy|move|hardlink|symlink|auto]

    How to relocate the files.

    - ``auto`` [default] — The first of ``symlink``, ``hardlink``, and ``copy``
      that is supported by the local filesystem

    - ``dry`` — Print proposed paths without placing files. The command can
      still contact the archive and update caches.

    - ``simulate`` — A hierarchy of empty files at :option:`--dandiset-path` is
      created.  Note that the previous layout should be removed prior to this
      operation.

.. option:: --init-inventory

    Start tracking recording paths in a new, unregistered Dandiset before
    or with the first addition. Without input files, only initialize the
    inventory. A dry run leaves the project uninitialized.

.. option:: --acknowledge-removal <path>

    Confirm that you intentionally removed one untracked recording for a
    subject in this batch. Give the exact missing path relative to the Dandiset
    root. This option never deletes a file or changes the archive.
    A dry run previews the removal and leaves the list of local paths
    unchanged.

.. option:: --allow-archive-lookup

    Permit subject searches on the public DANDI draft API when the
    organizer lacks paths or IDs or when saved archive records disagree.
    Each search sends a subject pattern and can require multiple pages.

.. option:: --force-latest, --archive-lookup

    Require a live public draft search for each distinct incoming subject
    instead of refreshing the manifest. The destination must identify a
    public draft in :file:`dandiset.yaml`. This option takes precedence
    over :option:`--allow-archive-lookup`. The older spelling
    ``--archive-lookup`` has the same effect as ``--force-latest``.

.. option:: --identity-check <context> <finding> <action>

    Set ``error`` or ``warn`` independently for ``conflict``, ``unverified``
    and ``inventory``. The local contexts are ``plain`` for labels with only
    letters and digits and ``ambiguous`` for other labels. An inventory
    finding uses ``ambiguous`` if any incoming ID for that subject produces
    an ambiguous label. An ID finding uses the label being checked.

    The ``archive`` context covers disagreements between saved searches
    and changed manifests, incomplete subject searches and IDs from
    archive records. For example, ``--identity-check archive inventory warn``
    allows an incomplete draft listing. A conflicting ID on an earlier page
    still stops the addition. This option never grants permission to send
    subject patterns.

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
