.. _partial_zarr:

Working with Part of a Zarr
===========================

A Zarr asset can hold many thousands of files, but you often need only some of
them: the Zarr's metadata, one array or resolution level, or a few files to
fix.  :program:`dandi download` can fetch just those files, and
:program:`dandi upload` can upload changes to them without touching the rest of
the Zarr on the server.

The examples below use a Zarr asset at :file:`sub-1/file.ome.zarr` in Dandiset
000108.  Paths within a Zarr, such as ``0/0``, are relative to the Zarr's own
directory.  See :ref:`zarr_entry_urls` for how URLs that point inside a Zarr
are interpreted.

See what is in a Zarr
---------------------

To list the files under a path within a Zarr, give :program:`dandi ls` a URL
that points to that path::

    dandi ls dandi://dandi/000108/sub-1/file.ome.zarr/0

Each file is listed with its path and size.  The path is matched as a plain
string prefix, so this also lists files under, e.g., :file:`00/`.

Download part of a Zarr
-----------------------

Point :program:`dandi download` at a path within the Zarr to download only the
files at or under it::

    dandi download dandi://dandi/000108/sub-1/file.ome.zarr/0/0

Or select files with one or more ``--zarr`` filters, such as ``metadata`` for
just the Zarr's metadata files::

    dandi download --zarr metadata dandi://dandi/000108/sub-1/file.ome.zarr

A file is downloaded if it matches the URL's path or any of the filters.  See
the ``--zarr`` option of :doc:`dandi download </cmdline/download>` for the
filter syntax.

Each downloaded file is checked against its checksum, but the Zarr as a whole
is not, since the local copy is incomplete.  For the same reason, local files
that are not on the server are left in place, and ``--sync`` cannot be used.

To download more of the Zarr later into the same directory, pass
``--existing skip`` so that the files already there are kept rather than
causing errors.

Upload changes to part of a Zarr
--------------------------------

To be able to upload changes, download the part you need with
``--preserve-tree`` and ``--zarr metadata``::

    dandi download --preserve-tree --zarr metadata \
        dandi://dandi/000108/sub-1/file.ome.zarr/0/0

``--preserve-tree`` puts the Zarr at :file:`000108/sub-1/file.ome.zarr` and
downloads :file:`000108/dandiset.yaml`, which :program:`dandi upload` needs to
find the Dandiset.  ``--zarr metadata`` adds the metadata files of the whole
Zarr, without which :program:`dandi upload` cannot validate the Zarr and so
refuses to upload it.

After adding or changing files, upload them with ``--zarr-mode patch``::

    cd 000108
    dandi upload --zarr-mode patch sub-1/file.ome.zarr

.. warning::

    Always pass ``--zarr-mode patch`` when uploading a partial copy of a Zarr.
    The default, ``--zarr-mode full``, makes the Zarr on the server match the
    local copy, so it would delete every file on the server that you did not
    download.

In patch mode, new and changed files are uploaded, and files on the server that
are not in the local copy are left in place, so deleting a local file does not
delete it from the server.  The one exception is a file on the server that
conflicts with a local one, i.e., a file where the local copy has a directory
of the same name, or the reverse: it is deleted so that the local one can be
uploaded.  Since the Zarr on the server is expected to differ from the local
copy, its checksum is not compared with the local one.
