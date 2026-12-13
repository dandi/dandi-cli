"""
Write a BIDS iEEG dataset whose recording is an NWB file stored as Zarr v2, into
the folder given, which the tests of dandi-cli validate as BIDS, as NWB and as
Zarr.

It must run with hdmf-zarr < 0.14 (and thus zarr-python 2, e.g. on Python
3.11), which writes Zarr v2, as all NWB files stored as Zarr were before
hdmf-zarr 0.14: hdmf-zarr >= 0.14, which the tests need, writes only Zarr v3.
Hence the tests cannot write it themselves, but read it from where the
``DANDI_TESTS_NWB_ZARR_V2`` environment variable says (as CI does, writing it
with this script and caching it), and skip the tests needing it without it::

    python3.11 -m venv /tmp/hdmf-zarr-0.13
    /tmp/hdmf-zarr-0.13/bin/pip install "hdmf-zarr >= 0.13, < 0.14"
    /tmp/hdmf-zarr-0.13/bin/python tools/nwb-zarr-test-data/run.py /tmp/ieeg
    DANDI_TESTS_NWB_ZARR_V2=/tmp/ieeg pytest ...

``run.sh`` beside it writes it and uploads it to DANDI:000027.  The electrodes
table of the NWB file has a ``group`` column, which hdmf-zarr < 0.14 stores
with the pickle codec.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import numpy as np
import pynwb
from pynwb.ecephys import ElectricalSeries
from pynwb.file import Subject


def make_nwbfile() -> pynwb.NWBFile:
    nwbfile = pynwb.NWBFile(
        session_description="An ecephys session",
        identifier="5d0b7cd8-5b44-4f71-b0d5-ec0e5f4a2b0a",
        session_start_time=datetime(2020, 1, 1, 12, tzinfo=timezone.utc),
        session_id="session1",
        experimenter=["Doe, Jane"],
        keywords=["ecephys", "zarr"],
        institution="An institution",
        lab="A lab",
        subject=Subject(
            subject_id="mouse001",
            species="Mus musculus",
            sex="F",
            age="P30D",
        ),
    )
    device = nwbfile.create_device(name="probe")
    group = nwbfile.create_electrode_group(
        name="shank0", description="A shank", location="CA1", device=device
    )
    for _ in range(3):
        nwbfile.add_electrode(location="CA1", group=group)
    nwbfile.add_acquisition(
        ElectricalSeries(
            name="ElectricalSeries",
            data=np.zeros((20, 3), dtype="int16"),
            electrodes=nwbfile.create_electrode_table_region([0, 1, 2], "all"),
            rate=10.0,
        )
    )
    nwbfile.add_trial(start_time=0.0, stop_time=1.0)
    nwbfile.add_trial(start_time=1.0, stop_time=2.0)
    nwbfile.add_unit(spike_times=[0.1, 0.5, 1.5])
    nwbfile.add_unit(spike_times=[0.2, 1.9])
    return nwbfile


#: The path of the NWB file stored as Zarr in the BIDS dataset
NWB_ZARR_PATH = (
    "sub-mouse001/ses-session1/ieeg/sub-mouse001_ses-session1_task-test_ieeg.nwb.zarr"
)

#: The other files of the BIDS dataset, and their content
BIDS_FILES = {
    "dataset_description.json": {
        "Name": "An iEEG recording stored as an NWB file stored as Zarr",
        "BIDSVersion": "1.10.0",
        "DatasetType": "raw",
        "License": "CC-BY-4.0",
        "Authors": ["Jane Doe", "John Doe"],
    },
    "README.md": (
        "# An iEEG recording stored as an NWB file stored as Zarr\n\n"
        "A tiny BIDS iEEG dataset for the tests of dandi-cli, whose recording is"
        " an NWB file stored as Zarr v2, written by hdmf-zarr < 0.14.  BIDS does"
        " not know NWB files stored as Zarr (*.nwb.zarr) yet.\n"
    ),
    "participants.tsv": "participant_id\tspecies\tsex\nsub-mouse001\tmus musculus\tF\n",
    NWB_ZARR_PATH.replace("_ieeg.nwb.zarr", "_ieeg.json"): {
        "TaskName": "test",
        "SamplingFrequency": 10,
        "PowerLineFrequency": 60,
        "SoftwareFilters": "n/a",
        "iEEGReference": "n/a",
    },
    NWB_ZARR_PATH.replace("_ieeg.nwb.zarr", "_channels.tsv"): (
        "name\ttype\tunits\tlow_cutoff\thigh_cutoff\n"
        + "".join(f"{i}\tSEEG\tV\tn/a\tn/a\n" for i in range(3))
    ),
}


def main() -> None:
    from hdmf_zarr import NWBZarrIO

    root = Path(sys.argv[1])
    for path, content in BIDS_FILES.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(
            content
            if isinstance(content, str)
            else json.dumps(content, indent=4) + "\n"
        )
    with NWBZarrIO(str(root / NWB_ZARR_PATH), mode="w") as io:
        io.write(make_nwbfile(), cache_spec=True)


if __name__ == "__main__":
    main()
