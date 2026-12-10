from __future__ import annotations

from collections.abc import Callable, Iterator
import dataclasses
from datetime import datetime, timedelta
from itertools import chain
import json
from pathlib import Path
import shutil
from typing import Any

from anys import ANY_AWARE_DATETIME, ANY_INT, AnyFullmatch
from dandischema.consts import DANDI_SCHEMA_VERSION
from dandischema.metadata import validate
from dandischema.models import (
    AccessRequirements,
    AccessType,
    Activity,
    AgeReferenceType,
    BareAsset,
)
from dandischema.models import (
    DigestType,
    Participant,
    PropertyValue,
    Session,
    SexType,
    Software,
    SpeciesType,
    StrainType,
)
from dandischema.models import Dandiset as DandisetMeta
from dateutil.tz import tzutc
from hdmf.common import DynamicTable
import numpy as np
from pydantic import ByteSize
import pynwb
from pynwb import NWBHDF5IO, NWBFile, TimeSeries
from pynwb.file import Subject
import pytest
from pytest_mock import MockerFixture
import requests
import responses
from semantic_version import Version

from .fixtures import FakeOLS, SampleDandiset
from .skip import mark
from .. import __version__
from ..consts import dandiset_metadata_file, metadata_nwb_subject_fields
from ..dandiapi import RemoteBlobAsset
from ..files import NWBBIDSAsset, dandi_file, find_bids_dataset_description
from ..metadata import nwb as metadata_nwb
from ..metadata import terms
from ..metadata.core import prepare_metadata
from ..metadata.nwb import get_metadata, nwb2asset
from ..metadata.terms import TermStatus, find_unresolved_terms, get_term_status
from ..metadata.util import (
    SPECIES_NAME_SOURCES,
    SPECIES_REGISTRY_PATH,
    SpeciesRecord,
    _load_species_registry,
    extract_age,
    extract_cellLine,
    extract_sex,
    extract_species,
    extract_wasDerivedFrom,
    ncbitaxon_name,
    parse_age,
    process_ndtypes,
    species_map,
    timedelta2duration,
)
from ..misctypes import DUMMY_DANDI_ETAG
from ..utils import ensure_datetime

METADATA_DIR = Path(__file__).with_name("data") / "metadata"

AGE_REFERENCE_TYPES = {
    "birth": AgeReferenceType.BirthReference,
    "gestational": AgeReferenceType.GestationalReference,
    None: AgeReferenceType.BirthReference,
}


def test_get_metadata(simple1_nwb: Path, simple1_nwb_metadata: dict[str, Any]) -> None:
    target_metadata = simple1_nwb_metadata.copy()
    # we will also get some counts
    target_metadata["number_of_electrodes"] = 0
    target_metadata["number_of_units"] = 0
    target_metadata["number_of_units"] = 0
    # We also populate with nd_types now, although here they would be empty
    target_metadata["nd_types"] = []
    target_metadata["external_file_objects"] = []
    target_metadata["brain_locations"] = []
    # we do not populate any subject fields in our simple1_nwb
    for f in metadata_nwb_subject_fields:
        target_metadata[f] = None
    metadata = get_metadata(simple1_nwb)
    # we also load nwb_version field, so it must not be degenerate and ATM
    # it is 2.X.Y. And since I don't know how to query pynwb on what
    # version it currently "supports", we will just pop it
    assert metadata.pop("nwb_version").startswith("2.")
    assert target_metadata == metadata


@pytest.mark.ai_generated
def test_bids_nwb_metadata_integration(bids_examples: Path, tmp_path: Path) -> None:
    """
    Notes
    -----
    * Generating data manually here, as fixture workflow calls `new_dandiset`,
        which requires spinning up docker:
        https://github.com/dandi/dandi-cli/pull/1183#discussion_r1061622910
    """

    source_dpath = bids_examples / "ieeg_epilepsyNWB"
    dpath = tmp_path / "ieeg_epilepsyNWB"
    shutil.copytree(source_dpath, dpath)

    file_path = (
        dpath
        / "sub-01"
        / "ses-postimp"
        / "ieeg"
        / "sub-01_ses-postimp_task-seizure_run-01_ieeg.nwb"
    )
    metadata = get_metadata(file_path)
    # This is a key sourced from both NWB and BIDS:
    assert metadata["subject_id"] == "01"
    # This is a key sourced from NWB only:
    assert metadata["sex"] == "U"
    # The BIDS version the dataset declares
    # (https://github.com/dandi/dandi-cli/issues/1961)
    declared = json.loads((dpath / "dataset_description.json").read_text())
    assert metadata["bids_version"] == declared["BIDSVersion"]


@pytest.mark.ai_generated
def test_bids_nwb_metadata_no_recursion(
    bids_examples: Path, tmp_path: Path, mocker: MockerFixture
) -> None:
    # Getting the BIDS metadata of an NWB file in a BIDS dataset must not
    # extract its NWB metadata again (which used to recurse until
    # RecursionError, running the BIDS validator at every level)
    dpath = tmp_path / "ieeg_epilepsyNWB"
    shutil.copytree(bids_examples / "ieeg_epilepsyNWB", dpath)
    file_path = (
        dpath
        / "sub-01"
        / "ses-postimp"
        / "ieeg"
        / "sub-01_ses-postimp_task-seizure_run-01_ieeg.nwb"
    )
    spy = mocker.spy(metadata_nwb, "nwb2asset")
    metadata = get_metadata.__wrapped__(file_path)
    assert spy.call_count == 0
    assert metadata["subject_id"] == "01"
    assert metadata["sex"] == "U"


@pytest.mark.ai_generated
def test_nwb_bids_asset_metadata_no_recursion(
    bids_examples: Path, tmp_path: Path, mocker: MockerFixture
) -> None:
    # The metadata of an NWBBIDSAsset merges its BIDS and NWB metadata,
    # extracting the latter (which itself includes BIDS metadata) only once
    dpath = tmp_path / "ieeg_epilepsyNWB"
    shutil.copytree(bids_examples / "ieeg_epilepsyNWB", dpath)
    (dpath / dandiset_metadata_file).write_text("identifier: '000027'\n")
    file_path = (
        dpath
        / "sub-01"
        / "ses-postimp"
        / "ieeg"
        / "sub-01_ses-postimp_task-seizure_run-01_ieeg.nwb"
    )
    # (The asset refers to it only weakly)
    bids_dataset_description = find_bids_dataset_description(file_path)
    df = dandi_file(file_path, dpath, bids_dataset_description=bids_dataset_description)
    assert isinstance(df, NWBBIDSAsset)
    spy = mocker.spy(metadata_nwb, "nwb2asset")
    metadata = df.get_metadata(digest=DUMMY_DANDI_ETAG, ignore_errors=False)
    assert spy.call_count == 1
    assert metadata.wasAttributedTo is not None
    participant = metadata.wasAttributedTo[0]
    assert participant.identifier == "01"
    assert participant.sex is not None
    assert participant.sex.name == "Unknown"


@pytest.mark.parametrize(
    "age,duration",
    [
        ("5y", "P5Y"),
        ("5Y", "P5Y"),
        ("5 years", "P5Y"),
        ("1year", "P1Y"),
        ("0y", "P0Y"),
        ("2 months", "P2M"),
        ("2 M", "P2M"),
        ("2 m", "P2M"),
        ("2M", "P2M"),
        ("2m", "P2M"),
        ("2mo", "P2M"),
        ("3 weeks", "P3W"),
        ("3 w", "P3W"),
        ("3 W", "P3W"),
        ("3w", "P3W"),
        ("3W", "P3W"),
        ("0 days", "P0D"),
        ("7 d", "P7D"),
        ("7 D", "P7D"),
        ("7d", "P7D"),
        ("7D", "P7D"),
        ("7 day", "P7D"),
        ("7 Days", "P7D"),
        ("7.5 Days", "P7.5D"),
        ("7.0 Days", "P7D"),
        ("P136D", "P136D"),
        ("P22265.0D", "P22265.0D"),  # "P22265.D" is not allowed
        ("P22265,0D", "P22265.0D"),
        ("P2DT10H20M", "P2DT10H20M"),
        ("P2DT10.5H", "P2DT10.5H"),
        ("P2DT10,5H", "P2DT10.5H"),
        ("349 days, 4 hours", "P349DT4H"),
        ("4 days, 4.5 hours", "P4DT4.5H"),
        ("12 weeks, 13 d; 10 hours, 30 min 1sec", "P12W13DT10H30M1S"),
        ("342 days, 4:30:02", "P342DT4H30M2S"),
        ("342 days, 00:00:00", "P342DT0H0M0S"),
        ("14 (Units: days)", "P14D"),
        ("14 unit day", "P14D"),
        ("Gestational Week 19", ("P19W", "Gestational")),
        ("P100D/P200D", "P100D/P200D"),
        ("P1DT10H/P1DT20H", "P1DT10H/P1DT20H"),
        ("P1DT10H/P1DT10H20M", "P1DT10H/P1DT10H20M"),
        ("P100D / P200D ", "P100D/P200D"),
        ("/P200D", "/P200D"),
        ("P100D/", "P100D/"),
        ("/", "/"),
    ],
)
def test_parse_age(age: str, duration: str | tuple[str, str]) -> None:
    if isinstance(duration, tuple):
        duration, ref = duration
    else:  # birth will be a default ref
        ref = "Birth"
    assert parse_age(age) == (duration, ref)


@pytest.mark.parametrize(
    "s, t",
    [
        ("cellline: abcdef/1", "abcdef/1"),
        ("CellLine:  cellline:1 ", "cellline:1"),
        ("cell line: 1", None),
    ],
)
def test_extract_cellLine(s, t):
    assert extract_cellLine({"strain": s}) == t


@pytest.mark.parametrize(
    "age, errmsg",
    [
        ("123", "Cannot parse age '123': no rules to convert '123'"),
        ("P12", "ISO 8601 expected, but 'P12' was received"),
        (
            "3-7 months",
            "Cannot parse age '3-7 months': no rules to convert '3-7 months'",
        ),
        (
            "3 months, some extra",
            "Cannot parse age '3 months, some extra': no rules to convert 'some extra'",
        ),
        (" , ", "Age doesn't have any information"),
        ("", "Age is empty"),
        (None, "Age is empty"),
        ("P2DT10.5H10M", "Decimal fraction allowed in the lowest order part only."),
        (
            "4.5 hours 10 sec",
            "Decimal fraction allowed in the lowest order part only.",
        ),
        (
            "14 /",
            "Ages that use / for range need to use ISO8601 format, but '14' found.",
        ),
        (
            "P12Y/P10Y",
            "The upper limit has to be larger than the lower limit, and they should have "
            "consistent units.",
        ),
        (
            "P12Y2W/P12Y",
            "The upper limit has to be larger than the lower limit, and they should have "
            "consistent units.",
        ),
        # the upper limit is bigger than lower, but I think we should not allow for this
        (
            "P1Y/P500D",
            "The upper limit has to be larger than the lower limit, and they should have "
            "consistent units.",
        ),
    ],
)
def test_parse_error(age: str | None, errmsg: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        parse_age(age)
    assert str(excinfo.value) == errmsg


@pytest.mark.parametrize(
    "td,duration",
    [
        (timedelta(), "P0D"),
        (timedelta(weeks=3), "P21D"),
        (timedelta(seconds=42), "PT42S"),
        (timedelta(days=5, seconds=23, microseconds=2000), "P5DT23.002S"),
    ],
)
def test_timedelta2duration(td: timedelta, duration: str) -> None:
    assert timedelta2duration(td) == duration


@pytest.mark.parametrize(
    "filename, metadata",
    [
        (
            "metadata2asset.json",
            {
                "contentSize": 69105,
                "digest": "e455839e5ab2fa659861f58a423fd17f-1",
                "digest_type": "dandi_etag",
                "encodingFormat": "application/x-nwb",
                "experiment_description": "Experiment Description",
                "experimenter": "Joe Q. Experimenter",
                "id": "dandiasset:0b0a1a0b-e3ea-4cf6-be94-e02c830d54be",
                "institution": "University College",
                "keywords": ["test", "sample", "example", "test-case"],
                "lab": "Retriever Laboratory",
                "related_publications": "A Brief History of Test Cases",
                "session_description": "Some test data",
                "session_id": "XYZ789",
                "session_start_time": "2020-08-31T15:58:28-04:00",
                "age": "23 days",
                "date_of_birth": "2020-03-14T12:34:56-04:00",
                "genotype": "Typical",
                "sex": "M",
                "species": "human",
                "subject_id": "a1b2c3",
                "cell_id": "cell01",
                "slice_id": "slice02",
                "tissue_sample_id": "tissue03",
                "probe_ids": "probe04",
                "number_of_electrodes": 42,
                "number_of_units": 6,
                "nwb_version": "2.2.5",
                "nd_types": [
                    "Device (2)",
                    "DynamicTable",
                    "ElectricalSeries",
                    "ElectrodeGroup",
                    "Subject",
                ],
                "path": "/test/path",
            },
        ),
        (
            "metadata2asset_simple1.json",
            {
                "contentSize": 69105,
                "digest": "e455839e5ab2fa659861f58a423fd17f-1",
                "digest_type": "dandi_etag",
                "encodingFormat": "application/x-nwb",
                "nwb_version": "2.2.5",
                "experiment_description": "experiment_description1",
                "experimenter": ("experimenter1",),
                "id": "dandiasset:bfc23fb6192b41c083a7257e09a3702b",
                "institution": "institution1",
                "keywords": ["keyword1", "keyword 2"],
                "lab": "lab1",
                "related_publications": ("related_publications1",),
                "session_description": "session_description1",
                "session_id": "session_id1",
                "session_start_time": datetime(2017, 4, 15, 12, 0, tzinfo=tzutc()),
                "age": None,
                "date_of_birth": None,
                "genotype": None,
                "sex": None,
                "species": None,
                "subject_id": "sub-01",
                "number_of_electrodes": 0,
                "number_of_units": 0,
                "nd_types": [],
                "tissue_sample_id": "tissue42",
                "path": "/test/path",
            },
        ),
        # Put all corner cases in this test case:
        pytest.param(
            "metadata2asset_3.json",
            {
                "contentSize": 69105,
                "digest": "e455839e5ab2fa659861f58a423fd17f-1",
                "digest_type": "dandi_etag",
                "encodingFormat": "application/x-nwb",
                "experiment_description": "Experiment Description",
                "experimenter": "Joe Q. Experimenter",
                "id": "dandiasset:0b0a1a0b-e3ea-4cf6-be94-e02c830d54be",
                "institution": "University College",
                "keywords": ["test", "sample", "example", "test-case"],
                "lab": "Retriever Laboratory",
                "related_publications": [
                    "https://doi.org/10.48324/dandi.000027/0.210831.2033"
                ],
                "session_description": "Some test data",
                "session_id": "XYZ789",
                "session_start_time": "2020-08-31T15:58:28-04:00",
                "age": "23 days",
                "date_of_birth": "2020-03-14T12:34:56-04:00",
                "genotype": "Typical",
                "sex": "M",
                "strain": "abcdef/1",
                "species": "http://purl.obolibrary.org/obo/NCBITaxon_1234175",  # Corner case
                "subject_id": "a1b2c3",
                "cell_id": "cell01",
                "slice_id": "slice02",
                "tissue_sample_id": "tissue03",
                "probe_ids": "probe04",
                "number_of_electrodes": 42,
                "number_of_units": 6,
                "nwb_version": "2.2.5",
                "nd_types": [
                    "Device (2)",
                    "DynamicTable",
                    "ElectricalSeries",
                    "ElectrodeGroup",
                    "Subject",
                ],
                "path": "/test/path",
            },
        ),
        # add cellline exception to a new json object
        pytest.param(
            "metadata2asset_cellline.json",
            {
                "contentSize": 69105,
                "digest": "e455839e5ab2fa659861f58a423fd17f-1",
                "digest_type": "dandi_etag",
                "encodingFormat": "application/x-nwb",
                "experiment_description": "Experiment Description",
                "experimenter": "Joe Q. Experimenter",
                "id": "dandiasset:0b0a1a0b-e3ea-4cf6-be94-e02c830d54be",
                "institution": "University College",
                "keywords": ["test", "sample", "example", "test-case"],
                "lab": "Retriever Laboratory",
                "related_publications": "A Brief History of Test Cases",
                "session_description": "Some test data",
                "session_id": "XYZ789",
                "session_start_time": "2020-08-31T15:58:28-04:00",
                "age": "23 days",
                "date_of_birth": "2020-03-14T12:34:56-04:00",
                "genotype": "Typical",
                "sex": "M",
                "strain": "cellline: abcdef/1",
                "species": "http://purl.obolibrary.org/obo/NCBITaxon_1234175",  # Corner case
                "subject_id": "a1b2c3",
                "cell_id": "cell01",
                "slice_id": "slice02",
                "tissue_sample_id": "tissue03",
                "probe_ids": "probe04",
                "number_of_electrodes": 42,
                "number_of_units": 6,
                "nwb_version": "2.2.5",
                "nd_types": [
                    "Device (2)",
                    "DynamicTable",
                    "ElectricalSeries",
                    "ElectrodeGroup",
                    "Subject",
                ],
                "path": "/test/path",
            },
        ),
    ],
)
def test_prepare_metadata(
    fake_ols: FakeOLS, filename: str, metadata: dict[str, Any]
) -> None:
    # A species not in species_map, looked up in a fake OLS rather than online
    fake_ols.add_term(
        "http://purl.obolibrary.org/obo/NCBITaxon_1234175", "Cyperus bulbosus"
    )
    data = prepare_metadata(metadata).model_dump(mode="json", exclude_none=True)
    with (METADATA_DIR / filename).open() as fp:
        data_as_dict = json.load(fp)
    data_as_dict["schemaVersion"] = DANDI_SCHEMA_VERSION
    # `prepare_metadata()` returns a `BareAsset`, so the top-level `schemaKey`
    # of `data` is the default of the `schemaKey` field of `BareAsset` of the
    # installed dandischema: "Asset" historically, but "BareAsset" once
    # https://github.com/dandi/dandi-schema/pull/419 lands, which pins
    # `BareAsset.schemaKey` to its own class name.  The JSON files store a
    # placeholder for this field, so set it to the current default here to keep
    # the comparison independent of the installed dandischema version.
    data_as_dict["schemaKey"] = BareAsset.model_fields["schemaKey"].default
    assert data == data_as_dict

    # `data_as_dict` is a BareAsset; the following lines turn it into an Asset
    # instance so that `validate()` below checks it against the Asset class: set
    # its `schemaKey`, and add the Asset-only fields `identifier` and (as of
    # schema-0.5.0, https://github.com/dandi/dandischema/pull/52) `contentUrl`.
    data_as_dict["schemaKey"] = "Asset"
    data_as_dict["identifier"] = "0b0a1a0b-e3ea-4cf6-be94-e02c830d54be"
    if Version(DANDI_SCHEMA_VERSION) >= Version("0.5.0"):
        data_as_dict["contentUrl"] = ["http://example.com"]
    validate(data_as_dict)


def test_dandimeta_migration() -> None:
    with (METADATA_DIR / "dandimeta_migration.new.json").open() as fp:
        data_as_dict = json.load(fp)
    data_as_dict["schemaVersion"] = DANDI_SCHEMA_VERSION
    DandisetMeta(**data_as_dict)
    validate(data_as_dict)


def test_time_extract() -> None:
    # if metadata contains date_of_birth and session_start_time,
    # age will be calculated from the values
    meta_birth = {
        "session_start_time": "2020-08-31T12:21:28-04:00",
        "age": "31 days",
        "date_of_birth": "2020-07-31T12:20:00-04:00",
    }
    age_birth = extract_age(meta_birth)
    assert age_birth is not None
    assert age_birth.value == "P31DT88S"
    assert age_birth.valueReference == PropertyValue(
        value=AgeReferenceType("dandi:BirthReference")
    )

    # if metadata doesn't contain date_of_birth, the age field will be used
    meta = {"session_start_time": "2020-08-31T12:21:28-04:00", "age": "31 days"}
    age = extract_age(meta)
    assert age is not None
    assert age.value == "P31D"
    assert age.valueReference == PropertyValue(
        value=AgeReferenceType("dandi:BirthReference")
    )


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "reference", [ref for ref in AGE_REFERENCE_TYPES.keys() if ref is not None]
)
def test_age_reference_roundtrip(tmp_path: Path, reference: str) -> None:
    path = tmp_path / "age.nwb"
    nwb = NWBFile("age reference", "age", datetime(2020, 1, 1, tzinfo=tzutc()))
    nwb.subject = Subject(age="P3W", age__reference=reference)
    with NWBHDF5IO(str(path), "w") as io:
        io.write(nwb)
    metadata = get_metadata(path)
    assert metadata["age__reference"] == reference
    age = extract_age(metadata)
    assert age is not None
    assert age.value == "P3W"
    assert age.valueReference == PropertyValue(value=AGE_REFERENCE_TYPES[reference])


@pytest.mark.ai_generated
@pytest.mark.parametrize("reference", AGE_REFERENCE_TYPES.keys())
@pytest.mark.parametrize("legacy", [False, True])
def test_age_reference_legacy(reference: str | None, legacy: bool) -> None:
    age = extract_age(
        {"age": "Gestational week 3" if legacy else "P3W", "age__reference": reference}
    )
    assert age is not None
    assert age.value == "P3W"
    assert age.valueReference == PropertyValue(
        value=AGE_REFERENCE_TYPES["gestational" if legacy else reference]
    )


@pytest.mark.ai_generated
@pytest.mark.parametrize("reference", AGE_REFERENCE_TYPES.keys())
def test_age_reference_preserves_birth_dates(reference: str | None) -> None:
    age = extract_age(
        {
            "age": "P3W",
            "age__reference": reference,
            "date_of_birth": "2020-01-01T00:00:00Z",
            "session_start_time": "2020-01-03T00:00:00Z",
        }
    )
    assert age is not None
    assert age.value == "P2D"
    assert age.valueReference == PropertyValue(value=AGE_REFERENCE_TYPES["birth"])


def test_time_extract_gest() -> None:
    """extract age with Gestational ref"""
    meta_birth = {
        "session_start_time": "2020-08-31T12:21:28-04:00",
        "age": "Gestational week 3",
    }
    age_birth = extract_age(meta_birth)
    assert age_birth is not None
    assert age_birth.value == "P3W"
    assert age_birth.valueReference == PropertyValue(
        value=AgeReferenceType("dandi:GestationalReference")
    )


def _assert_session_duration(metadata: dict[str, Any], expected_seconds: float) -> None:
    assert "session_start_time" in metadata
    assert "session_end_time" in metadata
    duration = (
        metadata["session_end_time"] - metadata["session_start_time"]
    ).total_seconds()
    assert abs(duration - expected_seconds) < 1.0  # Allow small floating point errors


def _assert_session_activity_dates(nwb_path: Path, metadata: dict[str, Any]) -> None:
    # Check that Session activity includes endDate
    asset = nwb2asset(nwb_path, digest=DUMMY_DANDI_ETAG)
    assert asset.wasGeneratedBy is not None

    # Find Session activities
    sessions = [act for act in asset.wasGeneratedBy if act.schemaKey == "Session"]
    assert len(sessions) > 0

    session = sessions[0]
    assert session.startDate is not None
    assert session.endDate is not None
    assert session.startDate == metadata["session_start_time"]
    assert session.endDate == metadata["session_end_time"]


@pytest.mark.ai_generated
def test_session_duration_extraction(tmp_path: Path) -> None:
    """Test that session duration is extracted and included in Session activity"""
    # Create a test NWB file with TimeSeries data
    nwb_path = tmp_path / "test_duration.nwb"
    session_start = datetime(2020, 1, 1, 12, 0, 0, tzinfo=tzutc())

    nwbfile = NWBFile(
        session_description="test session for duration",
        identifier="test_duration_123",
        session_start_time=session_start,
    )

    # Add a TimeSeries that spans 100 seconds (timestamps from 0 to 100)
    data = np.random.rand(1000)
    timestamps = np.linspace(0, 100, 1000)
    ts1 = TimeSeries(name="timeseries1", data=data, unit="volts", timestamps=timestamps)
    nwbfile.add_acquisition(ts1)

    # Add another TimeSeries using starting_time and rate
    # This one goes from 50s to 150s (100 samples at 1 Hz)
    data2 = np.random.rand(100)
    ts2 = TimeSeries(
        name="timeseries2", data=data2, unit="volts", starting_time=50.0, rate=1.0
    )
    nwbfile.add_acquisition(ts2)

    # Write the file
    with NWBHDF5IO(str(nwb_path), "w") as io:
        io.write(nwbfile)

    metadata = get_metadata(nwb_path)

    # Calculate duration - should be 150 seconds (max) - 0 seconds (min)
    _assert_session_duration(metadata, 150.0)
    _assert_session_activity_dates(nwb_path, metadata)


@pytest.mark.ai_generated
def test_session_duration_with_trials(tmp_path: Path) -> None:
    """Test that session duration includes trials table timestamps"""
    # Create a test NWB file with trials
    nwb_path = tmp_path / "test_duration_trials.nwb"
    session_start = datetime(2020, 1, 1, 12, 0, 0, tzinfo=tzutc())

    nwbfile = NWBFile(
        session_description="test session with trials",
        identifier="test_trials_123",
        session_start_time=session_start,
    )

    # Add a TimeSeries that spans from 10 to 50 seconds
    data = np.random.rand(400)
    timestamps = np.linspace(10, 50, 400)
    ts = TimeSeries(name="timeseries1", data=data, unit="volts", timestamps=timestamps)
    nwbfile.add_acquisition(ts)

    # Add trials that extend the session to 200 seconds
    nwbfile.add_trial_column(
        name="correct", description="whether the trial was correct"
    )
    nwbfile.add_trial(start_time=5.0, stop_time=15.0, correct=True)
    nwbfile.add_trial(start_time=20.0, stop_time=30.0, correct=False)
    nwbfile.add_trial(start_time=100.0, stop_time=200.0, correct=True)

    # Write the file
    with NWBHDF5IO(str(nwb_path), "w") as io:
        io.write(nwbfile)

    metadata = get_metadata(nwb_path)

    # Calculate duration - should be 200 (max from trials) - 5 (min from trials) = 195 seconds
    _assert_session_duration(metadata, 195.0)
    _assert_session_activity_dates(nwb_path, metadata)


@pytest.mark.ai_generated
def test_session_duration_with_units(tmp_path: Path) -> None:
    """Test that session duration includes spike_times from Units table"""
    # Create a test NWB file with Units table
    nwb_path = tmp_path / "test_duration_units.nwb"
    session_start = datetime(2020, 1, 1, 12, 0, 0, tzinfo=tzutc())

    nwbfile = NWBFile(
        session_description="test session with units",
        identifier="test_units_123",
        session_start_time=session_start,
    )

    # Add a simple TimeSeries that spans from 10 to 30 seconds
    data = np.random.rand(200)
    timestamps = np.linspace(10, 30, 200)
    ts = TimeSeries(name="timeseries1", data=data, unit="volts", timestamps=timestamps)
    nwbfile.add_acquisition(ts)

    # Add Units with spike_times that extend session to 250 seconds
    # Unit 1: spikes from 5s to 100s
    # Unit 2: spikes from 50s to 250s
    nwbfile.add_unit(spike_times=np.array([5.0, 10.0, 20.0, 50.0, 100.0]))
    nwbfile.add_unit(spike_times=np.array([50.0, 100.0, 150.0, 200.0, 250.0]))

    # Write the file
    with NWBHDF5IO(str(nwb_path), "w") as io:
        io.write(nwbfile)

    metadata = get_metadata(nwb_path)

    # Duration should be 250 (max spike) - 5 (min spike) = 245 seconds
    _assert_session_duration(metadata, 245.0)


@pytest.mark.ai_generated
def test_session_duration_with_scattered_non_spiking_units(tmp_path: Path) -> None:
    """Test session duration with multiple non-spiking units in Units table."""
    nwb_path = tmp_path / "test_duration_scattered_nonspiking_units.nwb"
    session_start = datetime(2020, 1, 1, 12, 0, 0, tzinfo=tzutc())

    nwbfile = NWBFile(
        session_description="test session with scattered non-spiking units",
        identifier="test_scattered_nonspiking_units_123",
        session_start_time=session_start,
    )

    nwbfile.add_unit(spike_times=np.array([]))
    nwbfile.add_unit(spike_times=np.array([10.0, 20.0]))
    nwbfile.add_unit(spike_times=np.array([]))
    nwbfile.add_unit(spike_times=np.array([5.0, 250.0]))
    nwbfile.add_unit(spike_times=np.array([]))
    nwbfile.add_unit(spike_times=np.array([100.0]))

    with NWBHDF5IO(str(nwb_path), "w") as io:
        io.write(nwbfile)

    metadata = get_metadata(nwb_path)

    end_offset = (metadata["session_end_time"] - session_start).total_seconds()
    assert abs(end_offset - 245.0) < 1.0

    # max 250s and min 5s spike times
    _assert_session_duration(metadata, 245.0)


@pytest.mark.ai_generated
def test_session_duration_with_events(tmp_path: Path) -> None:
    """Test that session duration includes timestamp/duration from DynamicTable"""
    # Create a test NWB file with a DynamicTable containing timestamp and duration
    nwb_path = tmp_path / "test_duration_events.nwb"
    session_start = datetime(2020, 1, 1, 12, 0, 0, tzinfo=tzutc())

    nwbfile = NWBFile(
        session_description="test session with events",
        identifier="test_events_123",
        session_start_time=session_start,
    )

    # Add a simple TimeSeries that spans from 5 to 20 seconds
    data = np.random.rand(150)
    timestamps = np.linspace(5, 20, 150)
    ts = TimeSeries(name="timeseries1", data=data, unit="volts", timestamps=timestamps)
    nwbfile.add_acquisition(ts)

    # Create a DynamicTable with timestamp and duration columns (similar to EventsTable)

    events_table = DynamicTable(
        name="events",
        description="test events with timestamps and durations",
    )
    events_table.add_column(
        name="timestamp",
        description="event timestamps",
    )
    events_table.add_column(
        name="duration",
        description="event durations",
    )

    # Add events: event at 3s lasting 2s (ends at 5s)
    #             event at 100s lasting 80s (ends at 180s)
    events_table.add_row(timestamp=3.0, duration=2.0)
    events_table.add_row(timestamp=100.0, duration=30.0)
    events_table.add_row(timestamp=150.0, duration=10.0)

    # Add the table to a processing module
    processing_module = nwbfile.create_processing_module(
        name="behavior", description="behavioral data"
    )
    processing_module.add(events_table)

    # Write the file
    with NWBHDF5IO(str(nwb_path), "w") as io:
        io.write(nwbfile)

    metadata = get_metadata(nwb_path)

    # Duration should be 180 (100 + 80, max end) - 3 (min timestamp) = 177 seconds
    _assert_session_duration(metadata, 157.0)


@pytest.mark.ai_generated
def test_brain_anatomy_in_wasDerivedFrom(tmp_path: Path) -> None:
    """Test that brain anatomy from electrode locations appears in wasDerivedFrom."""
    nwb_path = tmp_path / "test_anatomy.nwb"
    session_start = datetime(2020, 1, 1, 12, 0, 0, tzinfo=tzutc())

    nwbfile = NWBFile(
        session_description="test session for anatomy",
        identifier="test_anatomy_123",
        session_start_time=session_start,
        subject=pynwb.file.Subject(
            subject_id="mouse001",
            species="Mus musculus",
            sex="U",
        ),
    )

    # Add device and electrode group with a brain location
    device = nwbfile.create_device(name="probe0")
    electrode_group = nwbfile.create_electrode_group(
        name="group0",
        description="test electrode group",
        location="VISp",
        device=device,
    )
    nwbfile.add_electrode(
        group=electrode_group,
        location="VISp",
        x=0.0,
        y=0.0,
        z=0.0,
    )

    with NWBHDF5IO(str(nwb_path), "w") as io:
        io.write(nwbfile)

    asset = nwb2asset(nwb_path, digest=DUMMY_DANDI_ETAG)
    assert asset.wasDerivedFrom is not None
    assert len(asset.wasDerivedFrom) > 0

    # Find the deepest BioSample (the one without wasDerivedFrom)
    sample = asset.wasDerivedFrom[0]
    while sample.wasDerivedFrom:
        sample = sample.wasDerivedFrom[0]

    assert sample.anatomy is not None
    assert len(sample.anatomy) > 0
    assert "MBA_" in str(sample.anatomy[0].identifier)
    assert sample.anatomy[0].name == "Primary visual area"


@pytest.mark.ai_generated
def test_brain_anatomy_non_mouse_skipped(tmp_path: Path) -> None:
    """Test that brain anatomy is not extracted for non-mouse species."""
    nwb_path = tmp_path / "test_anatomy_rat.nwb"
    session_start = datetime(2020, 1, 1, 12, 0, 0, tzinfo=tzutc())

    nwbfile = NWBFile(
        session_description="test session for anatomy",
        identifier="test_anatomy_rat_123",
        session_start_time=session_start,
        subject=pynwb.file.Subject(
            subject_id="rat001",
            species="Rattus norvegicus",
            sex="U",
        ),
    )

    device = nwbfile.create_device(name="probe0")
    electrode_group = nwbfile.create_electrode_group(
        name="group0",
        description="test electrode group",
        location="VISp",
        device=device,
    )
    nwbfile.add_electrode(
        group=electrode_group,
        location="VISp",
        x=0.0,
        y=0.0,
        z=0.0,
    )

    with NWBHDF5IO(str(nwb_path), "w") as io:
        io.write(nwbfile)

    asset = nwb2asset(nwb_path, digest=DUMMY_DANDI_ETAG)
    # No wasDerivedFrom should exist (no tissue/slice/cell ids and non-mouse)
    assert asset.wasDerivedFrom is None


@pytest.mark.ai_generated
def test_brain_anatomy_with_existing_biosample_chain(tmp_path: Path) -> None:
    """Test that anatomy is added to the deepest BioSample when chain exists."""
    metadata = {
        "tissue_sample_id": "tissue01",
        "slice_id": "slice01",
        "cell_id": "cell01",
        "brain_locations": ["VISp", "CA1"],
        "species": "Mus musculus",
    }
    result = extract_wasDerivedFrom(metadata)
    assert result is not None

    # Navigate to deepest sample (tissue)
    sample = result[0]  # cell
    assert sample.identifier == "cell01"
    assert sample.wasDerivedFrom is not None
    sample = sample.wasDerivedFrom[0]  # slice
    assert sample.identifier == "slice01"
    assert sample.wasDerivedFrom is not None
    sample = sample.wasDerivedFrom[0]  # tissue (deepest)
    assert sample.identifier == "tissue01"
    assert sample.anatomy is not None
    assert len(sample.anatomy) >= 1


@pytest.mark.ai_generated
def test_brain_anatomy_ophys_imaging_plane(tmp_path: Path) -> None:
    """Test that brain anatomy is extracted from imaging plane locations."""
    nwb_path = tmp_path / "test_ophys.nwb"
    session_start = datetime(2020, 1, 1, 12, 0, 0, tzinfo=tzutc())

    nwbfile = NWBFile(
        session_description="test ophys",
        identifier="test_ophys_123",
        session_start_time=session_start,
        subject=pynwb.file.Subject(
            subject_id="mouse002",
            species="Mus musculus",
            sex="U",
        ),
    )

    device = nwbfile.create_device(name="microscope")
    nwbfile.create_imaging_plane(
        name="ImagingPlane",
        optical_channel=pynwb.ophys.OpticalChannel(
            name="OpticalChannel",
            description="test channel",
            emission_lambda=500.0,
        ),
        description="test imaging plane",
        device=device,
        excitation_lambda=600.0,
        indicator="GCaMP6f",
        location="Primary visual area",
    )

    with NWBHDF5IO(str(nwb_path), "w") as io:
        io.write(nwbfile)

    asset = nwb2asset(nwb_path, digest=DUMMY_DANDI_ETAG)
    assert asset.wasDerivedFrom is not None
    assert len(asset.wasDerivedFrom) > 0

    sample = asset.wasDerivedFrom[0]
    while sample.wasDerivedFrom:
        sample = sample.wasDerivedFrom[0]

    assert sample.anatomy is not None
    assert len(sample.anatomy) > 0
    assert sample.anatomy[0].name == "Primary visual area"


@pytest.mark.ai_generated
def test_brain_anatomy_synthetic_biosample_fallback() -> None:
    """Test that a synthetic BioSample is created when no tissue/slice/cell IDs exist."""
    metadata = {
        "brain_locations": ["VISp"],
        "species": "Mus musculus",
    }
    result = extract_wasDerivedFrom(metadata)
    assert result is not None
    assert len(result) == 1
    sample = result[0]
    assert sample.identifier == "brain-region-sample"
    assert sample.anatomy is not None
    assert len(sample.anatomy) == 1
    assert sample.anatomy[0].name == "Primary visual area"


@pytest.mark.ai_generated
def test_brain_anatomy_unmatched_tokens_only() -> None:
    """Test that only unmatched tokens for a mouse produce no anatomy."""
    metadata = {
        "brain_locations": ["nonexistent_area_xyz", "fake_region_123"],
        "species": "Mus musculus",
    }
    result = extract_wasDerivedFrom(metadata)
    # No matching anatomy → no synthetic BioSample created
    assert result is None


@pytest.fixture
def xfail_if_unverified(
    request: pytest.FixtureRequest,
) -> Iterator[Callable[[str], None]]:
    """
    Look ontology terms up online, with no lookups remembered, and give a
    function that marks the test as xfailed if the term with the given IRI
    could not be verified (OLS could not be reached), unless running the
    scheduled tests
    """

    def xfail_if_unverified(iri: str) -> None:
        status = get_term_status(iri)
        if (
            status is not None
            and status.status is TermStatus.UNVERIFIED
            and not request.config.getoption("--scheduled")
        ):
            pytest.xfail(f"Could not reach OLS: {status.reason}")

    terms._reset()
    yield xfail_if_unverified
    terms._reset()


@pytest.mark.ai_generated
@pytest.mark.obolibrary
@mark.skipif_no_network
@pytest.mark.parametrize(
    "iri,name",
    [
        # no GenBank common name
        ("http://purl.obolibrary.org/obo/NCBITaxon_1234175", "Cyperus bulbosus"),
        # a GenBank common name, with its first letter upper-cased
        ("http://purl.obolibrary.org/obo/NCBITaxon_9031", "Gallus gallus - Chicken"),
    ],
)
def test_species_online(
    xfail_if_unverified: Callable[[str], None], iri: str, name: str
) -> None:
    species = extract_species({"species": iri})
    xfail_if_unverified(iri)
    assert species is not None
    assert species.model_dump(mode="json", exclude_none=True) == {
        "identifier": iri,
        "schemaKey": "SpeciesType",
        "name": name,
    }


@pytest.mark.ai_generated
@pytest.mark.obolibrary
@mark.skipif_no_network
@pytest.mark.parametrize("record", species_map, ids=lambda r: r.taxon_id)
def test_species_map_against_ontology(
    xfail_if_unverified: Callable[[str], None], record: SpeciesRecord
) -> None:
    # Every species in the registry is a current NCBITaxon term, and the names
    # taken from the ontology are still the ones it gives
    term = terms.lookup_term("ncbitaxon", record.uri)
    xfail_if_unverified(record.uri)
    assert term is not None, get_term_status(record.uri)
    with SPECIES_REGISTRY_PATH.open(encoding="utf-8") as fp:
        entry = json.load(fp)["terms"][record.uri]
    if entry["name_from"] == "ontology":
        assert ncbitaxon_name(term) == record.name


# all of them should match the same record
# There should be no network access -- just matching records
@pytest.mark.parametrize(
    "species",
    [
        "mongolian gerbil",
        "mongolian jird",
        "Mongolian jird",
        "http://purl.obolibrary.org/obo/NCBITaxon_10047",
        "Meriones unguiculatus",
        "Meriones Unguiculatus",
        "meriones Unguiculatus",
        "Meriones unguiculatus - Mongolian gerbil",
    ],
)
def test_species_all_possible(species: str) -> None:
    species_rec = extract_species({"species": species})
    assert species_rec
    assert species_rec.model_dump(mode="json", exclude_none=True) == {
        "identifier": "http://purl.obolibrary.org/obo/NCBITaxon_10047",
        "schemaKey": "SpeciesType",
        "name": "Meriones unguiculatus - Mongolian gerbil",
    }


# tricky one since we have multiple rats but only one we want to map
# as the default "rat"
@pytest.mark.parametrize(
    "species",
    [
        "rat",
        "http://purl.obolibrary.org/obo/NCBITaxon_10116",
    ],
)
def test_species_rat(species: str) -> None:
    species_rec = extract_species({"species": species})
    assert species_rec
    assert species_rec.model_dump(mode="json", exclude_none=True) == {
        "identifier": "http://purl.obolibrary.org/obo/NCBITaxon_10116",
        "schemaKey": "SpeciesType",
        "name": "Rattus norvegicus - Norway rat",
    }


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "species",
    [
        # as in the Zhang lab's ferret hyperscanning NWB files on EMBER
        "http://purl.obolibrary.org/obo/NCBITaxon_9669",
        "https://purl.obolibrary.org/obo/NCBITaxon_9669",
        "Mustela putorius furo",
        "Mustela furo",
        "ferret",
        "Ferret",
        "domestic ferret",
        "Mustela putorius furo - Domestic ferret",
    ],
)
def test_species_ferret(monkeypatch: pytest.MonkeyPatch, species: str) -> None:
    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("species_map entries must not need a lookup")

    monkeypatch.setattr("dandi.metadata.util.lookup_term", fail)
    species_rec = extract_species({"species": species})
    assert species_rec
    assert species_rec.model_dump(mode="json", exclude_none=True) == {
        "identifier": "http://purl.obolibrary.org/obo/NCBITaxon_9669",
        "schemaKey": "SpeciesType",
        # not House mouse, despite the "mus" prefix of Mus musculus
        "name": "Mustela putorius furo - Domestic ferret",
    }


@pytest.mark.ai_generated
@responses.activate
@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ConnectionError("no network"),
        requests.exceptions.ReadTimeout("too slow"),
    ],
    ids=["connection-error", "timeout"],
)
def test_species_unknown_iri_lookup_fails(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    # An NCBITaxon IRI not in species_map whose label cannot be looked up
    # still gets a name, as dandischema requires one, and is reported as not
    # verified.  requests raises its own ConnectionError, which is not the
    # builtin one that the lookup used to catch.
    monkeypatch.setattr(terms, "OLS_RETRY_WAIT", 0)
    terms._reset()
    iri = "http://purl.obolibrary.org/obo/NCBITaxon_999999999"
    responses.add(
        responses.GET, f"{terms.OLS_API_URL}/ontologies/ncbitaxon/terms", body=error
    )
    species_rec = extract_species({"species": iri})
    assert species_rec is not None
    assert str(species_rec.identifier) == iri
    assert species_rec.name == iri
    assert len(responses.calls) == terms.OLS_ATTEMPTS
    (unresolved,) = find_unresolved_terms(
        {"species": species_rec.model_dump(mode="json")}
    )
    assert unresolved.iri == iri
    assert unresolved.status is TermStatus.UNVERIFIED
    assert type(error).__name__ in unresolved.reason
    terms._reset()


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "species",
    [
        "http://purl.obolibrary.org/obo/NCBITaxon_1234175",
        "https://purl.obolibrary.org/obo/NCBITaxon_1234175/",
        "HTTP://PURL.OBOLIBRARY.ORG/obo/NCBITaxon_1234175",
    ],
)
def test_species_iri_normalized(fake_ols: FakeOLS, species: str) -> None:
    iri = "http://purl.obolibrary.org/obo/NCBITaxon_1234175"
    fake_ols.add_term(iri, "Cyperus bulbosus")
    species_rec = extract_species({"species": species})
    assert species_rec is not None
    assert species_rec.model_dump(mode="json", exclude_none=True) == {
        "identifier": iri,
        "schemaKey": "SpeciesType",
        "name": "Cyperus bulbosus",
    }
    assert fake_ols.queries == [iri]


@pytest.mark.ai_generated
def test_species_not_found(fake_ols: FakeOLS) -> None:
    iri = "http://purl.obolibrary.org/obo/NCBITaxon_999999999"
    species_rec = extract_species({"species": iri})
    assert species_rec is not None
    assert species_rec.name == iri
    (unresolved,) = find_unresolved_terms(
        {"species": species_rec.model_dump(mode="json")}
    )
    assert unresolved.status is TermStatus.NOT_FOUND
    # A term that was not found is not looked up again
    extract_species({"species": iri})
    assert fake_ols.queries == [iri]


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "species,taxon_id,name",
    [
        # Species added to the registry from the archive: their names are kept
        # as the archive already stores them, and free text now finds them
        ("unidentified", "32644", "Unidentified"),
        ("cattle", "9913", "Bos taurus - Cattle"),
        ("Bos taurus", "9913", "Bos taurus - Cattle"),
        ("Cricetulus aureus", "10029", "Cricetulus griseus - Cricetulus aureus"),
        ("Drosophila suzukii", "28584", "Drosophila suzukii"),
        (
            "http://purl.obolibrary.org/obo/NCBITaxon_28584",
            "28584",
            "Drosophila suzukii",
        ),
    ],
)
def test_species_from_archive(
    fake_ols: FakeOLS, species: str, taxon_id: str, name: str
) -> None:
    species_rec = extract_species({"species": species})
    assert species_rec is not None
    assert species_rec.model_dump(mode="json", exclude_none=True) == {
        "identifier": f"http://purl.obolibrary.org/obo/NCBITaxon_{taxon_id}",
        "schemaKey": "SpeciesType",
        "name": name,
    }
    assert fake_ols.queries == []


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "sex,identifier,name",
    [
        ("M", "http://purl.obolibrary.org/obo/PATO_0000384", "Male"),
        ("female", "http://purl.obolibrary.org/obo/PATO_0000383", "Female"),
        ("U", None, "Unknown"),
        (
            "http://purl.obolibrary.org/obo/PATO_0000384",
            "http://purl.obolibrary.org/obo/PATO_0000384",
            "Male",
        ),
        (
            "http://purl.obolibrary.org/obo/PATO_0000383",
            "http://purl.obolibrary.org/obo/PATO_0000383",
            "Female",
        ),
        (
            "Hermaphrodite",
            "http://purl.obolibrary.org/obo/PATO_0001340",
            "Hermaphrodite",
        ),
        (
            "http://purl.obolibrary.org/obo/PATO_0001340",
            "http://purl.obolibrary.org/obo/PATO_0001340",
            "Hermaphrodite",
        ),
        # unknown IRI: kept as is (not lowercased) and used as the name
        (
            "http://purl.obolibrary.org/obo/PATO_0001827",
            "http://purl.obolibrary.org/obo/PATO_0001827",
            "http://purl.obolibrary.org/obo/PATO_0001827",
        ),
    ],
)
def test_extract_sex(sex: str, identifier: str | None, name: str) -> None:
    rec = extract_sex({"sex": sex})
    assert rec is not None
    assert (None if rec.identifier is None else str(rec.identifier)) == identifier
    assert rec.name == name


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "species",
    [
        "Caenorhabditis elegans",
        "C. elegans",
        "Caenorhabditis elegans - Roundworm",
        "http://purl.obolibrary.org/obo/NCBITaxon_6239",
    ],
)
@pytest.mark.parametrize(
    "sex,identifier,name",
    [
        ("XX", "http://purl.obolibrary.org/obo/PATO_0001340", "Hermaphrodite"),
        ("XO", "http://purl.obolibrary.org/obo/PATO_0000384", "Male"),
        ("xo", "http://purl.obolibrary.org/obo/PATO_0000384", "Male"),
    ],
)
def test_extract_sex_c_elegans(
    species: str, sex: str, identifier: str, name: str
) -> None:
    # nwbinspector requires these chromosomal codes for C. elegans
    rec = extract_sex({"sex": sex, "species": species})
    assert rec is not None
    assert str(rec.identifier) == identifier
    assert rec.name == name


@pytest.mark.ai_generated
@pytest.mark.parametrize("sex", ["O", "other", None])
@pytest.mark.parametrize(
    "c_elegans_sex,identifier,name",
    [
        ("XX", "http://purl.obolibrary.org/obo/PATO_0001340", "Hermaphrodite"),
        ("xo", "http://purl.obolibrary.org/obo/PATO_0000384", "Male"),
    ],
)
def test_extract_sex_ndx_subjects_c_elegans(
    sex: str | None, c_elegans_sex: str, identifier: str, name: str
) -> None:
    # CElegansSubject of ndx-subjects fixes `sex` to "O" and records the
    # actual sex in `c_elegans_sex`
    rec = extract_sex(
        {
            "sex": sex,
            "c_elegans_sex": c_elegans_sex,
            "species": "Caenorhabditis elegans",
        }
    )
    assert rec is not None
    assert str(rec.identifier) == identifier
    assert rec.name == name


@pytest.mark.ai_generated
def test_extract_sex_c_elegans_sex_does_not_override_explicit_sex() -> None:
    rec = extract_sex({"sex": "M", "c_elegans_sex": "XX"})
    assert rec is not None
    assert rec.name == "Male"


@pytest.mark.ai_generated
@pytest.mark.parametrize("species", [None, "Mus musculus", "Drosophila melanogaster"])
@pytest.mark.parametrize("sex", ["XX", "XO"])
def test_extract_sex_chromosomal_other_species(species: str | None, sex: str) -> None:
    # outside of C. elegans, XX/XO do not unambiguously designate a sex
    metadata = {"sex": sex}
    if species is not None:
        metadata["species"] = species
    with pytest.raises(ValueError, match="Cannot interpret sex field"):
        extract_sex(metadata)


@pytest.mark.parametrize(
    "species",
    [
        "mumba-jumba",
        "rat unknown",
        "borat",
        "my wonderful rat in pokadots",
        "http://example.com/myrat",
    ],
)
def test_species_extract_unknown(species):
    with pytest.raises(ValueError) as excinfo:
        extract_species({"species": species})
    assert str(excinfo.value).startswith(f"Cannot interpret species field: {species}")


@pytest.mark.parametrize("record", species_map, ids=lambda r: r.scientific_name)
def test_species_map(record: SpeciesRecord) -> None:
    # all alternative names should be in lower case
    for key in record.common_names:
        assert key.lower() == key
    # verify that feeding a full "standard" name matches the correct one
    names = [record.name, record.scientific_name]
    if record.genbank_common_name is not None:
        names.append(record.genbank_common_name)
    for species in chain(names, record.common_names):
        species_rec = extract_species({"species": species})
        assert species_rec
        assert str(species_rec.identifier) == record.uri
        assert species_rec.name == record.name


@pytest.mark.ai_generated
def test_species_registry_file() -> None:
    with SPECIES_REGISTRY_PATH.open(encoding="utf-8") as fp:
        data = json.load(fp)
    assert data["format"] == 1
    assert set(data["source"]) >= {"ontology", "release", "service", "retrieved"}
    iris = list(data["terms"])
    # sorted by taxon ID, for readable diffs
    assert iris == sorted(iris, key=lambda iri: int(iri.rsplit("_", 1)[1]))
    assert {e["name_from"] for e in data["terms"].values()} <= SPECIES_NAME_SOURCES
    # one name per species, and one species per name
    names = [record.name for record in species_map]
    assert len(set(names)) == len(names) == len(iris)
    assert [record.uri for record in species_map] == iris


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "terms_json,match",
    [
        ('{"format": 2, "terms": {}}', "unsupported format 2"),
        (
            '{"format": 1, "terms": {"http://purl.obolibrary.org/obo/UBERON_1": '
            '{"name": "X", "name_from": "curated"}}}',
            "is not an NCBITaxon IRI",
        ),
        (
            '{"format": 1, "terms": {"http://purl.obolibrary.org/obo/NCBITaxon_1": '
            '{"name": "X", "name_from": "curated", "synonyms": []}}}',
            r"unknown keys \['synonyms'\]",
        ),
        (
            '{"format": 1, "terms": {"http://purl.obolibrary.org/obo/NCBITaxon_1": '
            '{"name": "X", "name_from": "guessed"}}}',
            "invalid name_from 'guessed'",
        ),
        (
            '{"format": 1, "terms": {"http://purl.obolibrary.org/obo/NCBITaxon_1": '
            '{"name": "X", "name_from": "curated", "common_names": "x"}}}',
            "invalid entry",
        ),
        (
            '{"format": 1, "terms": {"http://purl.obolibrary.org/obo/NCBITaxon_1": '
            '{"name": "X", "name_from": "curated"}, '
            '"http://purl.obolibrary.org/obo/NCBITaxon_1": '
            '{"name": "Y", "name_from": "curated"}}}',
            "duplicate keys",
        ),
        (
            '{"format": 1, "terms": {"http://purl.obolibrary.org/obo/NCBITaxon_1": '
            '{"name": "X - ", "name_from": "curated"}}}',
            "must be non-empty and have no leading or trailing whitespace",
        ),
    ],
)
def test_load_species_registry_rejects(
    tmp_path: Path, terms_json: str, match: str
) -> None:
    path = tmp_path / "ncbitaxon.json"
    path.write_text(terms_json)
    with pytest.raises(ValueError, match=match):
        _load_species_registry(path)


@pytest.mark.ai_generated
def test_load_species_registry(tmp_path: Path) -> None:
    path = tmp_path / "ncbitaxon.json"
    path.write_text(
        json.dumps(
            {
                "format": 1,
                "source": {},
                "terms": {
                    "http://purl.obolibrary.org/obo/NCBITaxon_9669": {
                        "name": "Mustela putorius furo - Domestic ferret",
                        "name_from": "ontology",
                        "common_names": ["ferret"],
                    },
                    "http://purl.obolibrary.org/obo/NCBITaxon_28584": {
                        "name": "Drosophila suzukii",
                        "name_from": "archive",
                    },
                },
            }
        )
    )
    ferret, fly = _load_species_registry(path)
    assert ferret == SpeciesRecord(
        ("ferret",), None, "9669", "Mustela putorius furo - Domestic ferret"
    )
    assert fly == SpeciesRecord((), None, "28584", "Drosophila suzukii")
    assert fly.scientific_name == "Drosophila suzukii"
    assert fly.genbank_common_name is None
    assert not fly.matches_name("drosophila")


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "label,synonyms,name",
    [
        ("Cyperus bulbosus", (), "Cyperus bulbosus"),
        (
            "Mustela putorius furo",
            (
                ("ferret", "layperson synonym"),
                ("domestic ferret", "genbank common name"),
            ),
            "Mustela putorius furo - Domestic ferret",
        ),
        # only the first letter is upper-cased, unlike str.capitalize()
        ("unidentified", (), "Unidentified"),
        (
            "Gallus gallus",
            (("DNA-virus host", "genbank common name"),),
            "Gallus gallus - DNA-virus host",
        ),
        # a blank GenBank common name is ignored
        ("Gallus gallus", ((" ", "genbank common name"),), "Gallus gallus"),
    ],
)
def test_ncbitaxon_name(
    label: str, synonyms: tuple[tuple[str, str | None], ...], name: str
) -> None:
    term = terms.OntologyTerm(
        iri="http://purl.obolibrary.org/obo/NCBITaxon_1", label=label, synonyms=synonyms
    )
    assert ncbitaxon_name(term) == name


@pytest.mark.ai_generated
def test_species_map_entries_are_records() -> None:
    assert species_map
    for record in species_map:
        assert isinstance(record, SpeciesRecord)
        assert isinstance(record.common_names, tuple)
        # Lock in the eq/hash contract with two distinct but equal instances.
        # `hash(record) == hash(record)` could only fail by raising, and
        # `extract_species` de-duplicates `(uri, name)` string tuples rather
        # than records, so it does not depend on records being hashable.
        copy = dataclasses.replace(record)
        assert copy is not record
        assert copy == record and hash(copy) == hash(record)


@pytest.mark.ai_generated
def test_species_record_name_halves() -> None:
    record = SpeciesRecord(
        ("pig-tailed macaque",),
        None,
        "9545",
        "Macaca nemestrina - Pig-tailed macaque",
    )
    assert record.scientific_name == "Macaca nemestrina"
    assert record.genbank_common_name == "Pig-tailed macaque"


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "kwargs,match",
    [
        (
            {"common_names": ("Mouse",)},
            "Common name 'Mouse' .* must be lower-cased",
        ),
        (
            {"prefix": "Mus"},
            "Prefix 'Mus' .* must be lower-cased",
        ),
        (
            {"taxon_id": "abc"},
            "Taxon id 'abc' .* must be numeric",
        ),
        (
            {"taxon_id": ""},
            "Taxon id '' .* must be numeric",
        ),
        (
            {"name": ""},
            "Name '' .* must be non-empty",
        ),
        (
            {"name": "Mus musculus - "},
            "must be non-empty and have no leading or trailing whitespace",
        ),
        # An empty prefix starts every value, so the record would match every
        # lookup and break every other one.
        (
            {"prefix": ""},
            "Prefix of .* must not be empty",
        ),
        (
            {"common_names": ("",)},
            "Common name of .* must not be empty",
        ),
    ],
)
def test_species_record_rejects_malformed_entry(
    kwargs: dict[str, Any], match: str
) -> None:
    good = {
        "common_names": ("mouse",),
        "prefix": "mus",
        "taxon_id": "10090",
        "name": "Mus musculus - House mouse",
    }
    with pytest.raises(ValueError, match=match):
        SpeciesRecord(**{**good, **kwargs})


@pytest.mark.ai_generated
def test_species_record_rejects_non_tuple_common_names() -> None:
    """A dropped trailing comma leaves a `str`, which must not be accepted.

    Iterating it yields lower-cased characters, so every other check passes and
    each letter of the name would match this species while the name itself
    stops resolving.
    """
    with pytest.raises(TypeError, match="must be a tuple, got str"):
        SpeciesRecord(
            "mouse",  # type: ignore[arg-type]
            "mus",
            "10090",
            "Mus musculus - House mouse",
        )


@pytest.mark.ai_generated
def test_species_record_matching_methods() -> None:
    """The two methods the refactor exists to create, exercised directly."""
    record = SpeciesRecord(("mouse",), "mus", "10090", "Mus musculus - House mouse")

    assert record.matches_name("mus musculus - house mouse")
    assert record.matches_name("mus musculus")
    assert record.matches_name("house mouse")
    # The prefix matches only as a whole word, followed by a non-letter or nothing
    assert record.matches_name("mus")
    assert record.matches_name("mus_musculus")
    assert not record.matches_name("mushroom")
    assert not record.matches_name("mustela putorius furo")
    assert not record.matches_name("rattus norvegicus")

    assert record.matches_common_name("mouse")
    assert not record.matches_common_name("rat")

    # Both methods normalize, so an un-normalized caller gets the right answer.
    assert record.matches_name("  Mus Musculus  ")
    assert record.matches_common_name("  Mouse  ")


@pytest.mark.parametrize(
    "ndtypes,asset_dict",
    [
        (
            ["ElectricalSeries"],
            {
                "approach": ["electrophysiological approach"],
                "measurementTechnique": [
                    "multi electrode extracellular electrophysiology recording technique"
                ],
                "variableMeasured": ["ElectricalSeries"],
            },
        ),
        (
            ["SpikeEventSeries"],
            {
                "approach": ["electrophysiological approach"],
                "measurementTechnique": ["spike sorting technique"],
                "variableMeasured": ["SpikeEventSeries"],
            },
        ),
        (
            ["FeatureExtraction"],
            {
                "approach": ["electrophysiological approach"],
                "measurementTechnique": ["spike sorting technique"],
                "variableMeasured": ["FeatureExtraction"],
            },
        ),
        (
            ["LFP"],
            {
                "approach": ["electrophysiological approach"],
                "measurementTechnique": ["signal filtering technique"],
                "variableMeasured": ["LFP"],
            },
        ),
        (
            ["EventWaveform"],
            {
                "approach": ["electrophysiological approach"],
                "measurementTechnique": ["spike sorting technique"],
                "variableMeasured": ["EventWaveform"],
            },
        ),
        (
            ["EventDetection"],
            {
                "approach": ["electrophysiological approach"],
                "measurementTechnique": ["spike sorting technique"],
                "variableMeasured": ["EventDetection"],
            },
        ),
        (
            ["ElectrodeGroup"],
            {
                "approach": ["electrophysiological approach"],
                "measurementTechnique": ["surgical technique"],
                "variableMeasured": ["ElectrodeGroup"],
            },
        ),
        (
            ["PatchClampSeries"],
            {
                "approach": ["electrophysiological approach"],
                "measurementTechnique": ["patch clamp technique"],
                "variableMeasured": ["PatchClampSeries"],
            },
        ),
        (
            ["CurrentClampSeries"],
            {
                "approach": ["electrophysiological approach"],
                "measurementTechnique": ["current clamp technique"],
                "variableMeasured": ["CurrentClampSeries"],
            },
        ),
        (
            ["CurrentClampStimulusSeries"],
            {
                "approach": ["electrophysiological approach"],
                "measurementTechnique": ["current clamp technique"],
                "variableMeasured": ["CurrentClampStimulusSeries"],
            },
        ),
        pytest.param(
            ["IZeroClampSeries"],
            {
                "approach": ["electrophysiological approach"],
                "measurementTechnique": ["current clamp technique"],
                "variableMeasured": ["IZeroClampSeries"],
            },
            marks=pytest.mark.ai_generated,
        ),
        (
            ["VoltageClampSeries"],
            {
                "approach": ["electrophysiological approach"],
                "measurementTechnique": ["voltage clamp technique"],
                "variableMeasured": ["VoltageClampSeries"],
            },
        ),
        (
            ["VoltageClampStimulusSeries"],
            {
                "approach": ["electrophysiological approach"],
                "measurementTechnique": ["voltage clamp technique"],
                "variableMeasured": ["VoltageClampStimulusSeries"],
            },
        ),
        (
            ["TwoPhotonSeries"],
            {
                "approach": ["microscopy approach; cell population imaging"],
                "measurementTechnique": ["two-photon microscopy technique"],
                "variableMeasured": ["TwoPhotonSeries"],
            },
        ),
        (
            ["OpticalChannel"],
            {
                "approach": ["microscopy approach; cell population imaging"],
                "measurementTechnique": ["surgical technique"],
                "variableMeasured": ["OpticalChannel"],
            },
        ),
        (
            ["ImagingPlane"],
            {
                "approach": ["microscopy approach; cell population imaging"],
                "measurementTechnique": None,
                "variableMeasured": ["ImagingPlane"],
            },
        ),
        (
            ["PlaneSegmentation"],
            {
                "approach": ["microscopy approach; cell population imaging"],
                "measurementTechnique": None,
                "variableMeasured": ["PlaneSegmentation"],
            },
        ),
        pytest.param(
            ["RoiResponseSeries"],
            {
                "approach": ["microscopy approach; cell population imaging"],
                "measurementTechnique": None,
                "variableMeasured": ["RoiResponseSeries"],
            },
            marks=pytest.mark.ai_generated,
        ),
        (
            ["Position"],
            {
                "approach": ["behavioral approach"],
                "measurementTechnique": ["behavioral technique"],
                "variableMeasured": ["Position"],
            },
        ),
        (
            ["SpatialSeries"],
            {
                "approach": ["behavioral approach"],
                "measurementTechnique": ["behavioral technique"],
                "variableMeasured": ["SpatialSeries"],
            },
        ),
        (
            ["BehavioralEpochs"],
            {
                "approach": ["behavioral approach"],
                "measurementTechnique": ["behavioral technique"],
                "variableMeasured": ["BehavioralEpochs"],
            },
        ),
        (
            ["BehavioralEvents"],
            {
                "approach": ["behavioral approach"],
                "measurementTechnique": ["behavioral technique"],
                "variableMeasured": ["BehavioralEvents"],
            },
        ),
        (
            ["BehavioralTimeSeries"],
            {
                "approach": ["behavioral approach"],
                "measurementTechnique": ["behavioral technique"],
                "variableMeasured": ["BehavioralTimeSeries"],
            },
        ),
        (
            ["PupilTracking"],
            {
                "approach": ["behavioral approach"],
                "measurementTechnique": ["behavioral technique"],
                "variableMeasured": ["PupilTracking"],
            },
        ),
        (
            ["EyeTracking"],
            {
                "approach": ["behavioral approach"],
                "measurementTechnique": ["behavioral technique"],
                "variableMeasured": ["EyeTracking"],
            },
        ),
        (
            ["CompassDirection"],
            {
                "approach": ["behavioral approach"],
                "measurementTechnique": ["behavioral technique"],
                "variableMeasured": ["CompassDirection"],
            },
        ),
        (
            ["ProcessingModule"],
            {
                "approach": None,
                "measurementTechnique": ["analytical technique"],
                "variableMeasured": ["ProcessingModule"],
            },
        ),
        (
            ["RGBImage"],
            {
                "approach": None,
                "measurementTechnique": ["photographic technique"],
                "variableMeasured": ["RGBImage"],
            },
        ),
        (
            ["DecompositionSeries"],
            {
                "approach": None,
                "measurementTechnique": ["fourier analysis technique"],
                "variableMeasured": ["DecompositionSeries"],
            },
        ),
        (
            ["Units"],
            {
                "approach": ["electrophysiological approach"],
                "measurementTechnique": ["spike sorting technique"],
                "variableMeasured": ["Units"],
            },
        ),
        (
            ["Spectrum"],
            {
                "approach": None,
                "measurementTechnique": ["fourier analysis technique"],
                "variableMeasured": ["Spectrum"],
            },
        ),
        (
            ["OptogeneticStimulusSite"],
            {
                "approach": ["optogenetic approach"],
                "measurementTechnique": None,
                "variableMeasured": ["OptogeneticStimulusSite"],
            },
        ),
        (
            ["OptogeneticSeries"],
            {
                "approach": ["optogenetic approach"],
                "measurementTechnique": None,
                "variableMeasured": ["OptogeneticSeries"],
            },
        ),
        (
            # the tricky case of having number of instances of the data type
            # https://github.com/dandi/dandi-cli/issues/890
            ["CurrentClampSeries (94)"],
            {
                "approach": ["electrophysiological approach"],
                "measurementTechnique": ["current clamp technique"],
                "variableMeasured": ["CurrentClampSeries"],
            },
        ),
    ],
)
def test_ndtypes(ndtypes, asset_dict):
    metadata = BareAsset(
        contentSize=1,
        encodingFormat="application/x-nwb",
        digest={DigestType.dandi_etag: "0" * 32 + "-1"},
        path="test.nwb",
    )
    process_ndtypes(metadata, ndtypes)
    for key in ["approach", "measurementTechnique"]:
        if asset_dict.get(key) is None:
            assert getattr(metadata, key) == []
        else:
            assert getattr(metadata, key)[0].name == asset_dict.get(key)[0]
    key = "variableMeasured"
    assert metadata.variableMeasured[0].value == asset_dict.get(key)[0]


def _expected_simple2_asset(
    *,
    content_size: Any,
    digest_value: str,
    path: str,
    blob_date_modified: Any,
    strain: StrainType | None = None,
) -> BareAsset:
    participant_kwargs: dict[str, Any] = {}
    if strain is not None:
        participant_kwargs["strain"] = strain
    # Classes with ANY_AWARE_DATETIME fields need to be constructed with
    # model_construct()
    return BareAsset.model_construct(
        schemaVersion=DANDI_SCHEMA_VERSION,
        keywords=["keyword1", "keyword 2"],
        access=[
            AccessRequirements(
                schemaKey="AccessRequirements", status=AccessType.OpenAccess
            )
        ],
        wasGeneratedBy=[
            Session.model_construct(
                schemaKey="Session",
                identifier="session_id1",
                name="session_id1",
                description="session_description1",
                startDate=ANY_AWARE_DATETIME,
            ),
            Activity.model_construct(
                id=AnyFullmatch(
                    r"urn:uuid:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
                ),
                schemaKey="Activity",
                name="Metadata generation",
                description="Metadata generated by DANDI cli",
                startDate=ANY_AWARE_DATETIME,
                endDate=ANY_AWARE_DATETIME,
                wasAssociatedWith=[
                    Software(
                        schemaKey="Software",
                        identifier="RRID:SCR_019009",
                        name="DANDI Command Line Interface",
                        version=__version__,
                        url="https://github.com/dandi/dandi-cli",
                    )
                ],
            ),
        ],
        contentSize=content_size,
        encodingFormat="application/x-nwb",
        digest={DigestType.dandi_etag: digest_value},
        path=path,
        dateModified=ANY_AWARE_DATETIME,
        blobDateModified=blob_date_modified,
        wasAttributedTo=[
            Participant(
                identifier="mouse001",
                schemaKey="Participant",
                age=PropertyValue(
                    schemaKey="PropertyValue",
                    unitText="ISO-8601 duration",
                    value="P135DT43200S",
                    valueReference=PropertyValue(
                        schemaKey="PropertyValue",
                        value=AgeReferenceType.BirthReference,
                    ),
                ),
                sex=SexType(schemaKey="SexType", name="Unknown"),
                species=SpeciesType(
                    schemaKey="SpeciesType",
                    identifier="http://purl.obolibrary.org/obo/NCBITaxon_10090",
                    name="Mus musculus - House mouse",
                ),
                **participant_kwargs,
            ),
        ],
        variableMeasured=[],
        measurementTechnique=[],
        approach=[],
        relatedResource=[],
    )


@mark.skipif_no_network
def test_nwb2asset(simple2_nwb: Path) -> None:
    assert nwb2asset(simple2_nwb, digest=DUMMY_DANDI_ETAG) == _expected_simple2_asset(
        content_size=ANY_INT,
        digest_value="dddddddddddddddddddddddddddddddd-1",
        path=str(simple2_nwb),
        blob_date_modified=ANY_AWARE_DATETIME,
        strain=StrainType(schemaKey="StrainType", name="C57BL/6J"),
    )


@pytest.mark.timeout(120)
def test_nwb2asset_remote_asset(nwb_dandiset: SampleDandiset) -> None:
    pytest.importorskip("remfile")
    asset = nwb_dandiset.dandiset.get_asset_by_path("sub-mouse001/sub-mouse001.nwb")
    digest = asset.get_digest()
    mtime = ensure_datetime(asset.get_raw_metadata()["blobDateModified"])
    assert isinstance(asset, RemoteBlobAsset)
    r = asset.as_readable()
    assert nwb2asset(r, digest=digest) == _expected_simple2_asset(
        content_size=ByteSize(asset.size),
        digest_value=digest.value,
        path="sub-mouse001.nwb",
        blob_date_modified=mtime,
        strain=StrainType(schemaKey="StrainType", name="C57BL/6J"),
    )
