.. _dandi_upload:

:program:`dandi upload`
=======================

::

    dandi [<global options>] upload [<options>] [<path> ...]

Upload Dandiset files to DANDI Archive.

Select files or directories in one registered Dandiset.
With no paths, the command uploads the Dandiset containing the current
directory.
By default, it considers :file:`*.nwb`, :file:`*.zarr` and
:file:`*.ngff` assets and skips directories whose names start with a period.
Use :ref:`dandi_organize` to prepare the files for validation.
Validating Zarr assets requires the ``zarr`` extra
(``pip install "dandi[zarr]"``).

Choosing the destination
------------------------

The uploader looks for the nearest project containing each selected path.
That project needs its own :file:`dandiset.yaml` with a registered
identifier.
If you select paths from different projects, the command stops before
contacting the archive.
Upload each project separately.

For example, suppose you start a new project inside a registered Dandiset
with ``dandi organize --init-inventory``.
Running ``dandi upload`` from the new project stops until you register it
and save its own :file:`dandiset.yaml`. Uploading the parent skips the new
project and warns you.
The parent's ``--sync`` also leaves draft assets under that path alone.

Keep separate projects outside Zarr stores.
The uploader treats a store as one asset and refuses to upload it if it
finds a project inside.
Skipping that directory would change the store.

Keep :file:`.dandi/organize-id` with an unregistered project.
If the marker disappears, a saved inventory on the same computer can still
identify the project directory.
Without the marker, the saved inventory or :file:`dandiset.yaml`, the
uploader cannot distinguish that directory from an ordinary folder in its
parent.

Checking the current draft
--------------------------

The draft can change between organizing and uploading. Before writing
any assets or Dandiset metadata, the uploader checks the selected
subjects against the current draft. It uses the authenticated connection
to the target archive, even if :ref:`dandi_organize` just checked the
public draft.

For example, to add two new sessions while earlier git-annex content
remains dropped, select the two new files explicitly::

    dandi upload sub-X/sub-X_ses-2.nwb sub-X/sub-X_ses-3.nwb

Each file selected for upload needs its content available locally.
The uploader checks ordinary NWB files directly inside top-level
``sub-*`` folders. BIDS datasets, nested folders and Zarr assets keep
their own upload behavior.

The uploader requests a listing with metadata for each distinct subject
label, including possible older spellings. It reuses that listing to
decide which proposed paths already exist. One page can cover many
additions for one subject. Larger listings require a request per page
and can transfer more metadata than an individual path query.

The uploader checks page links and counts for signs of an incomplete
listing. Coordinate concurrent uploads to the same subject. An edit made
while the uploader reads later pages or after the last check can go
undetected.

For new recordings and files that would replace a draft asset, the
uploader compares the subject IDs with each other and with earlier
recordings. It also checks ambiguous session, tissue sample, slice and
cell labels. At an exact replacement path, different known session or
sample IDs cause a conflict even if the filename omits that label.
If two sessions need distinct names, use ``dandi organize --required-field
session_id`` before retrying.

If the same participant ID appears in more than one folder, the uploader
warns once for that participant and gives two example paths.
It compares the proposed additions and replacements with each other and
with the folders in the draft listings.
For example, even on the first upload, recordings for ``A_B`` can end up
split between ``sub-A-B`` and ``sub-A+B``.
The warning says whether the draft already has a split.
Upload proceeds unless another check fails.
The uploader leaves existing folder names unchanged.

A conflicting ID, an unverifiable ID or an incomplete draft listing
stops the whole upload by default. Review the indicated paths and IDs
or restore access to the draft before trying again. Neither
``--validation skip`` nor ``--validation ignore`` disables these checks.

Options
-------

.. option:: -e, --existing [error|skip|force|overwrite|refresh]

    How to handle files that already exist on the server:

    - ``error`` — raise an error
    - ``skip`` — skip the file
    - ``force`` — force reupload
    - ``overwrite`` — force upload if either size or modification time differs
    - ``refresh`` [default] — upload only if local modification time is ahead
      of the remote

.. option:: -i, --dandi-instance <instance>

    DANDI instance (either a base URL or a known instance name) to upload to
    [default: ``dandi``]

.. option:: -J, --jobs N[:M]

    Number of assets to upload in parallel and, optionally, number of upload
    threads per asset  [default: ``5:5``]

.. option:: --identity-check <context> <finding> <action>

    Choose ``error`` (default) or ``warn`` separately for ``conflict``
    (different IDs), ``unverified`` (an unknown ID) or ``inventory``
    (a potentially incomplete draft listing). Use ``archive`` for the
    target draft. For IDs in the upload selection, use ``plain`` for
    labels containing only letters and digits or ``ambiguous`` for other
    labels. Repeat for other combinations. The last setting for a
    combination wins. These choices apply to this command only.

    For example, ``--identity-check archive inventory warn`` allows upload
    after a draft listing fails. The uploader still needs to check the
    exact proposed paths. An unseen recording at another path can hide
    a conflict. An ID conflict that the uploader can verify still stops
    the upload.

.. option:: --sync

    Delete assets on the server that do not exist locally after uploading

.. option:: --validation [require|skip|ignore]

    How to handle invalid assets:

    - ``require`` [default] — Do not upload any invalid assets
    - ``skip`` — Do not check assets for validity
    - ``ignore`` — Emit an error message for invalid assets but upload them
      anyway

    Data should pass validation before uploading.  Use of this option is highly
    discouraged.

.. option:: --zarr-mode [full|patch]

    How to synchronize Zarr assets with the server:

    - ``full`` [default] — make the Zarr on the server identical to the local
      one, deleting entries on the server that do not exist locally
    - ``patch`` — upload new and changed entries only, without deleting
      anything on the server


Development Options
-------------------

The following options are intended only for development & testing purposes.
They are only available if the :envvar:`DANDI_DEVEL` environment variable is
set to a nonempty value.

.. option:: --allow-any-path

    Upload all file types, not just NWBs and Zarrs

.. option:: --devel-debug

    Do not use pyout callbacks, do not swallow exceptions, do not parallelize.

.. option:: --upload-dandiset-metadata

    Update Dandiset metadata based on the local :file:`dandiset.yaml` file
