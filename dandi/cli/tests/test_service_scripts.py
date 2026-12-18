from __future__ import annotations

from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from typing import Any

import anys
import click
from click.testing import CliRunner
from dandischema.models import ID_PATTERN
import pynwb
import pytest
import responses

from dandi import __version__
from dandi.metadata import terms
from dandi.metadata.terms import TermStatus
from dandi.pynwb_utils import make_nwb_file
from dandi.tests.fixtures import FakeOLS, SampleDandiset

from .. import cmd_service_scripts
from ..cmd_service_scripts import (
    DOI_CSL_ACCEPT,
    DOI_REGEX,
    check_doi_fields,
    example_doi,
    fetch_doi_citation_metadata,
    normalize_doi,
    service_scripts,
)

DATA_DIR = Path(__file__).with_name("data")


@pytest.mark.xfail(
    "nfsmount" in os.environ.get("TMPDIR", ""),
    reason="https://github.com/dandi/dandi-cli/issues/1507",
)
def test_reextract_metadata(
    monkeypatch: pytest.MonkeyPatch, nwb_dandiset: SampleDandiset
) -> None:
    pytest.importorskip("remfile")
    asset_id = nwb_dandiset.dandiset.get_asset_by_path(
        "sub-mouse001/sub-mouse001.nwb"
    ).identifier
    nwb_dandiset.api.monkeypatch_set_api_key_env(monkeypatch)
    r = CliRunner().invoke(
        service_scripts,
        ["reextract-metadata", "--when=always", nwb_dandiset.dandiset.version_api_url],
    )
    assert r.exit_code == 0
    asset_id2 = nwb_dandiset.dandiset.get_asset_by_path(
        "sub-mouse001/sub-mouse001.nwb"
    ).identifier
    assert asset_id2 != asset_id


@pytest.mark.ai_generated
def test_reextract_metadata_unresolved_species(
    monkeypatch: pytest.MonkeyPatch,
    new_dandiset: SampleDandiset,
    simple1_nwb_metadata: dict[str, Any],
    fake_ols: FakeOLS,
) -> None:
    pytest.importorskip("remfile")
    iri = "http://purl.obolibrary.org/obo/NCBITaxon_1234175"
    fake_ols.add_term(iri, "Cyperus bulbosus")
    (new_dandiset.dspath / "sub-1").mkdir()
    make_nwb_file(
        new_dandiset.dspath / "sub-1" / "sub-1.nwb",
        subject=pynwb.file.Subject(subject_id="1", age="P30D", sex="M", species=iri),
        **simple1_nwb_metadata,
    )
    new_dandiset.upload()
    asset = new_dandiset.dandiset.get_asset_by_path("sub-1/sub-1.nwb")
    # In a later process, the species cannot be looked up: the asset's metadata
    # must not be replaced with metadata having the IRI for the species' name
    terms._reset()
    fake_ols.add_failure(iri, TermStatus.UNVERIFIED, "test failure")
    new_dandiset.api.monkeypatch_set_api_key_env(monkeypatch)
    r = CliRunner().invoke(
        service_scripts,
        ["reextract-metadata", "--when=always", new_dandiset.dandiset.version_api_url],
    )
    assert r.exit_code == 1, r.output
    assert "Metadata of 1 asset(s) not updated" in r.output
    assert "sub-1/sub-1.nwb" in r.output
    asset2 = new_dandiset.dandiset.get_asset_by_path("sub-1/sub-1.nwb")
    assert asset2.identifier == asset.identifier
    assert asset2.get_raw_metadata()["wasAttributedTo"][0]["species"]["name"] == (
        "Cyperus bulbosus"
    )


def record_only_doi_requests(request):
    if request.host in ("doi.org", "api.crossref.org"):
        # We need to capture api.crossref.org requests as doi.org redirects
        # there.
        return request
    else:
        return None


@pytest.mark.xfail(
    sys.version_info < (3, 10),
    reason="Some difference in VCR tape: https://github.com/dandi/dandi-cli/pull/1337",
)
@pytest.mark.parametrize(
    "doi,name",
    [
        ("10.1101/2020.01.17.909838", "biorxiv"),
        ("10.1523/JNEUROSCI.6157-08.2009", "jneurosci"),
        ("10.1016/j.neuron.2019.10.012", "neuron"),
        ("10.7554/eLife.48198", "elife"),
        ("10.1038/s41467-023-37704-5", "nature"),
    ],
)
def test_update_dandiset_from_doi(
    doi: str,
    name: str,
    new_dandiset: SampleDandiset,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dandiset_id = new_dandiset.dandiset_id
    repository = new_dandiset.api.instance.gui
    new_dandiset.api.monkeypatch_set_api_key_env(monkeypatch)
    if os.environ.get("DANDI_TESTS_NO_VCR", "") or sys.version_info <= (3, 10):
        # Older vcrpy has an issue with Python 3.9 and newer urllib2 >= 2
        # But we require newer urllib2 for more correct operation, and
        # do still support 3.9.  Remove when 3.9 support is dropped
        ctx = nullcontext()
    else:
        import vcr

        ctx = vcr.use_cassette(
            str(DATA_DIR / "update_dandiset_from_doi" / f"{name}.vcr.yaml"),
            before_record_request=record_only_doi_requests,
        )
    with ctx:
        r = CliRunner().invoke(
            service_scripts,
            [
                "update-dandiset-from-doi",
                "--dandiset",
                dandiset_id,
                "--dandi-instance",
                new_dandiset.api.instance_id,
                "--existing=overwrite",
                "--yes",
                doi,
            ],
        )
    assert r.exit_code == 0
    metadata = new_dandiset.dandiset.get_raw_metadata()
    # The DANDI schema version in the metadata under test is the server's,
    # not this client's.
    server_schema_version = new_dandiset.client.get("/info/")["schema_version"]
    with (DATA_DIR / "update_dandiset_from_doi" / f"{name}.json").open() as fp:
        expected = json.load(fp)
    expected["id"] = anys.AnyFullmatch(rf"{ID_PATTERN}:{dandiset_id}/draft")
    expected["url"] = f"{repository}/dandiset/{dandiset_id}/draft"
    expected["@context"] = (
        "https://raw.githubusercontent.com/dandi/schema/master/releases"
        f"/{server_schema_version}/context.json"
    )
    expected["identifier"] = anys.AnyFullmatch(rf"{ID_PATTERN}:{dandiset_id}")
    expected["repository"] = repository
    expected["dateCreated"] = anys.ANY_AWARE_DATETIME_STR
    expected["schemaVersion"] = server_schema_version
    expected["wasGeneratedBy"][0]["id"] = anys.AnyFullmatch(
        r"urn:uuid:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    )
    expected["wasGeneratedBy"][0]["endDate"] = anys.ANY_AWARE_DATETIME_STR
    expected["wasGeneratedBy"][0]["startDate"] = anys.ANY_AWARE_DATETIME_STR
    expected["wasGeneratedBy"][0]["wasAssociatedWith"][0]["version"] = __version__
    expected["manifestLocation"][
        0
    ] = f"{new_dandiset.api.api_url}/dandisets/{dandiset_id}/versions/draft/assets/"
    citation = re.sub(
        r"\S+\Z",
        f"{repository}/dandiset/{dandiset_id}/draft",
        expected["citation"],
    )
    if m := re.search(r"\(\d{4}\)", citation):
        citation_rgx = (
            re.escape(citation[: m.start()])
            + r"\(\d{4}\)"
            + re.escape(citation[m.end() :])
        )
        expected["citation"] = anys.AnyFullmatch(citation_rgx)
    else:
        expected["citation"] = citation
    assert metadata == expected


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "given",
    [
        "10.48324/dandi.001827/0.260505.1322",
        "  10.48324/dandi.001827/0.260505.1322  ",
        "doi:10.48324/dandi.001827/0.260505.1322",
        "DOI:10.48324/dandi.001827/0.260505.1322",
        "https://doi.org/10.48324/dandi.001827/0.260505.1322",
        "http://doi.org/10.48324/dandi.001827/0.260505.1322",
        "https://dx.doi.org/10.48324/dandi.001827/0.260505.1322",
        "doi.org/10.48324/dandi.001827/0.260505.1322",
    ],
)
def test_normalize_doi(given: str) -> None:
    assert normalize_doi(given) == "10.48324/dandi.001827/0.260505.1322"


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "given",
    [
        "",
        "not a doi",
        "https://doi.org/",
        "https://example.com/10.1234/foo",
        "10.1/too-short-prefix",
        "10.123/too-short-prefix",
    ],
)
def test_normalize_doi_rejects_non_doi(given: str) -> None:
    with pytest.raises(ValueError, match="does not look like a DOI"):
        normalize_doi(given)


@pytest.mark.ai_generated
def test_example_doi_default_is_a_dandi_doi(monkeypatch: pytest.MonkeyPatch) -> None:
    # An unvendored instance has no DOI prefix of its own
    monkeypatch.setattr(
        cmd_service_scripts,
        "get_instance_config",
        lambda: SimpleNamespace(instance_name="DANDI-ADHOC", doi_prefix=None),
    )
    assert example_doi() == "10.48324/dandi.001827/0.260505.1322"
    assert DOI_REGEX.fullmatch(example_doi())


@pytest.mark.ai_generated
def test_example_doi_uses_instance_doi_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cmd_service_scripts,
        "get_instance_config",
        lambda: SimpleNamespace(instance_name="LINC", doi_prefix="10.80507"),
    )
    assert example_doi() == "10.80507/linc.000001/0.240101.1234"
    assert DOI_REGEX.fullmatch(example_doi())
    with pytest.raises(
        ValueError, match=re.escape("'10.80507/linc.000001/0.240101.1234'")
    ):
        normalize_doi("not a doi")


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "given,expected",
    [
        # The DOI Handbook allows the registrant to subdivide the prefix.
        ("10.1000.10/123", "10.1000.10/123"),
        ("https://doi.org/10.1000.10/123", "10.1000.10/123"),
        ("10.1000.10.5/123", "10.1000.10.5/123"),
        # A resolver URL copied from a browser can carry a query string or
        # fragment.  Those belong to the URL, not to the DOI.
        ("https://doi.org/10.1234/foo?locatt=mode:legacy", "10.1234/foo"),
        ("https://doi.org/10.1234/foo#section", "10.1234/foo"),
        ("http://dx.doi.org/10.1234/foo?x=1#y", "10.1234/foo"),
        # A bare or doi:-prefixed DOI keeps them, since they are legal in a DOI.
        ("10.1234/foo?bar", "10.1234/foo?bar"),
        ("doi:10.1234/foo#bar", "10.1234/foo#bar"),
    ],
)
def test_normalize_doi_prefix_and_url_suffix(given: str, expected: str) -> None:
    assert normalize_doi(given) == expected


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "fields,record,missing",
    [
        ({"contributor"}, {"title": "T"}, "author"),
        ({"relatedResource"}, {"author": []}, "title"),
        ({"contributor", "relatedResource"}, {}, "author"),
    ],
)
def test_check_doi_fields_missing(fields: set[str], record: dict, missing: str) -> None:
    with pytest.raises(click.ClickException, match=re.escape(repr(missing))):
        check_doi_fields("10.1234/foo", record, fields)


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "fields,record",
    [
        # Only the requested fields are required.
        ({"name"}, {}),
        ({"description"}, {}),
        ({"contributor"}, {"author": []}),
        ({"contributor", "relatedResource"}, {"author": [], "title": "T"}),
    ],
)
def test_check_doi_fields_ok(fields: set[str], record: dict) -> None:
    check_doi_fields("10.1234/foo", record, fields)


@pytest.mark.ai_generated
@responses.activate
def test_fetch_doi_citation_metadata_404_from_agency() -> None:
    # doi.org 302s a registered DOI to its registration agency, which can 404
    # even though the DOI exists.  That must not be reported as unregistered.
    doi = "10.1234/registered-but-no-csl"
    responses.add(
        responses.GET,
        f"https://doi.org/{doi}",
        status=302,
        headers={"Location": "https://data.crossref.org/nope"},
    )
    responses.add(responses.GET, "https://data.crossref.org/nope", status=404)
    with pytest.raises(click.ClickException) as excinfo:
        fetch_doi_citation_metadata(doi)
    msg = str(excinfo.value)
    assert "is registered but no citation metadata" in msg
    # assert the whole redirect target, not a bare hostname substring, which
    # CodeQL flags as incomplete URL sanitization
    assert "https://data.crossref.org/nope" in msg
    assert "not registered" not in msg


@pytest.mark.ai_generated
@responses.activate
def test_fetch_doi_citation_metadata_404_from_resolver() -> None:
    # A 404 straight from doi.org does mean the DOI is not registered.
    doi = "10.1234/does-not-exist"
    responses.add(responses.GET, f"https://doi.org/{doi}", status=404)
    with pytest.raises(click.ClickException, match="is not registered"):
        fetch_doi_citation_metadata(doi)


@pytest.mark.ai_generated
@responses.activate
def test_fetch_doi_citation_metadata_non_json() -> None:
    # doi.org falls back to redirecting to the landing page when the
    # registration agency cannot serve CSL JSON, so we get HTML with a 200.
    # See https://github.com/dandi/dandi-cli/issues/1855
    doi = "10.48324/dandi.001827/0.260505.1322"
    responses.add(
        responses.GET,
        f"https://doi.org/{doi}",
        body="<!DOCTYPE html><html><body>Dandiset 001827</body></html>",
        status=200,
        content_type="text/html; charset=utf-8",
    )
    with pytest.raises(click.ClickException) as excinfo:
        fetch_doi_citation_metadata(doi)
    message = str(excinfo.value)
    assert doi in message
    assert "did not resolve to citation metadata" in message
    assert "text/html" in message


@pytest.mark.ai_generated
@responses.activate
def test_fetch_doi_citation_metadata_not_found() -> None:
    doi = "10.48324/dandi.999999/0.000000.0000"
    responses.add(
        responses.GET,
        f"https://doi.org/{doi}",
        body="DOI Not Found",
        status=404,
        content_type="text/plain",
    )
    with pytest.raises(click.ClickException) as excinfo:
        fetch_doi_citation_metadata(doi)
    assert "is not registered" in str(excinfo.value)


@pytest.mark.ai_generated
@responses.activate
def test_fetch_doi_citation_metadata_ok() -> None:
    doi = "10.1101/2020.01.17.909838"
    responses.add(
        responses.GET,
        f"https://doi.org/{doi}",
        json={"title": "A paper", "author": []},
        status=200,
    )
    assert fetch_doi_citation_metadata(doi) == {"title": "A paper", "author": []}


@pytest.mark.ai_generated
@responses.activate
def test_fetch_doi_citation_metadata_requests_csl_json() -> None:
    # The CSL Accept header used to be set on the session only, where
    # `RESTFullAPIClient.request()` overrode it with "application/json" while
    # building a JSON request.  See https://github.com/dandi/dandi-cli/issues/1855
    doi = "10.1101/2020.01.17.909838"
    responses.add(
        responses.GET, f"https://doi.org/{doi}", json={"title": "A paper"}, status=200
    )
    fetch_doi_citation_metadata(doi)
    assert responses.calls[0].request.headers["Accept"] == DOI_CSL_ACCEPT


@pytest.mark.ai_generated
def test_update_dandiset_from_doi_bad_doi() -> None:
    r = CliRunner().invoke(
        service_scripts,
        ["update-dandiset-from-doi", "-d", "000001", "not-a-doi"],
    )
    assert r.exit_code == 2
    assert "does not look like a DOI" in r.output
    assert "Traceback" not in r.output
