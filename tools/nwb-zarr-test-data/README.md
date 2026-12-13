# Upload the NWB file stored as Zarr v2 that the tests read

hdmf-zarr >= 0.14, which dandi-cli reads NWB files stored as Zarr with, writes
only Zarr v3, so the tests need a file written by hdmf-zarr < 0.14, which they
are to read from DANDI:000027: a BIDS iEEG dataset, in its `ieeg-nwb-zarr`
folder, whose recording is an NWB file stored as Zarr v2. `run.sh` writes it
(with `run.py`) and uploads it, validated as BIDS, as NWB and as Zarr.
Paste this into a bash terminal, with the DANDI API key of an owner of
DANDI:000027 at hand.

```bash
{
  git clone --filter=blob:none https://github.com/dandi/dandi-cli ~/nwb-zarr-test-data &&
  bash ~/nwb-zarr-test-data/tools/nwb-zarr-test-data/run.sh
  rm -rf ~/nwb-zarr-test-data
}
```

Then publish a new version of DANDI:000027 at
<https://dandiarchive.org/dandiset/000027/draft>.

Until dandi/dandi-cli#1996 is merged, add
`--branch claude/nwb-zarr-in-zarrasset` to `git clone`. To try it on the
sandbox first, put `DANDI_INSTANCE=dandi-sandbox DANDISET=<a Dandiset of
yours there>` before `bash`.
