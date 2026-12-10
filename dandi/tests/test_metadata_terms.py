from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
import time
from typing import Any
from unittest.mock import Mock

from dandischema.consts import DANDI_SCHEMA_VERSION
from dandischema.models import BareAsset
import numpy as np
import pynwb
import pytest
import requests
import responses
import zarr

from .fixtures import FakeOLS
from ..exceptions import UnresolvedTermsError
from ..files import LocalAsset, dandi_file
from ..metadata import terms
from ..metadata.terms import (
    OntologyTerm,
    TermStatus,
    UnresolvedTerm,
    check_terms_resolved,
    describe_unresolved_terms,
    find_unresolved_terms,
    get_term_status,
    lookup_term,
)
from ..metadata.util import extract_species
from ..pynwb_utils import make_nwb_file
from ..validate._types import Severity

FERRET = "http://purl.obolibrary.org/obo/NCBITaxon_9669"
BULBOSUS = "http://purl.obolibrary.org/obo/NCBITaxon_1234175"
OLS_TERMS_URL = f"{terms.OLS_API_URL}/ontologies/ncbitaxon/terms"


def ols_body(iri: str, **fields: Any) -> dict[str, Any]:
    """A response of OLS to a lookup of one term, as OLS4 gives it"""
    term = {
        "iri": iri,
        "label": "Mustela putorius furo",
        "is_obsolete": False,
        "term_replaced_by": None,
        "obo_synonym": [
            {
                "name": "black ferret",
                "scope": "hasExactSynonym",
                "type": "layperson synonym",
            },
            {
                "name": "domestic ferret",
                "scope": "hasExactSynonym",
                "type": "genbank common name",
            },
            {"name": "Mustela furo", "scope": "hasRelatedSynonym", "type": "synonym"},
        ],
        "ontology_name": "ncbitaxon",
    }
    term.update(fields)
    return {
        "_embedded": {"terms": [term]},
        "page": {"size": 20, "totalElements": 1, "totalPages": 1, "number": 0},
    }


@pytest.fixture
def ols(monkeypatch: pytest.MonkeyPatch) -> Iterator[responses.RequestsMock]:
    """Mock the OLS API, with no lookups remembered and no waits between attempts"""
    monkeypatch.setattr(terms, "OLS_RETRY_WAIT", 0)
    terms._reset()
    with responses.RequestsMock() as rsps:
        yield rsps
    terms._reset()


@pytest.mark.ai_generated
def test_lookup_term(ols: responses.RequestsMock) -> None:
    ols.get(
        OLS_TERMS_URL,
        match=[responses.matchers.query_param_matcher({"iri": FERRET})],
        json=ols_body(FERRET),
    )
    term = lookup_term("ncbitaxon", FERRET)
    assert term == OntologyTerm(
        iri=FERRET,
        label="Mustela putorius furo",
        synonyms=(
            ("black ferret", "layperson synonym"),
            ("domestic ferret", "genbank common name"),
            ("Mustela furo", "synonym"),
        ),
    )
    assert term.synonym_of_type("genbank common name") == "domestic ferret"
    assert term.synonym_of_type("equivalent name") is None
    assert get_term_status(FERRET) is None
    # remembered for the rest of the process
    assert lookup_term("ncbitaxon", FERRET) is term
    assert len(ols.calls) == 1


@pytest.mark.ai_generated
def test_lookup_term_no_synonyms(ols: responses.RequestsMock) -> None:
    ols.get(
        OLS_TERMS_URL,
        json=ols_body(BULBOSUS, label=" Cyperus bulbosus ", obo_synonym=None),
    )
    assert lookup_term("ncbitaxon", BULBOSUS) == OntologyTerm(
        iri=BULBOSUS, label="Cyperus bulbosus"
    )


@pytest.mark.ai_generated
def test_lookup_term_not_found(
    ols: responses.RequestsMock, caplog: pytest.LogCaptureFixture
) -> None:
    iri = "http://purl.obolibrary.org/obo/NCBITaxon_999999999"
    ols.get(OLS_TERMS_URL, status=404, json={"error": "Not Found"})
    assert lookup_term("ncbitaxon", iri) is None
    status = get_term_status(iri)
    assert status is not None
    assert status.status is TermStatus.NOT_FOUND
    # e.g. NCBITaxon_77150, merged into NCBITaxon_9669
    assert status.reason == (
        "no such term in ncbitaxon; an old NCBI Taxonomy ID may have been merged "
        "into another, which NCBI Taxonomy tells"
    )
    assert f"Ontology term {iri} was not found" in caplog.text
    # not looked up again, however long the process runs
    assert lookup_term("ncbitaxon", iri) is None
    assert len(ols.calls) == 1


@pytest.mark.ai_generated
def test_lookup_term_other_iri_in_response(ols: responses.RequestsMock) -> None:
    ols.get(OLS_TERMS_URL, json=ols_body(FERRET))
    assert lookup_term("ncbitaxon", BULBOSUS) is None
    status = get_term_status(BULBOSUS)
    assert status is not None and status.status is TermStatus.NOT_FOUND


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "replaced_by,reason",
    [
        (None, "obsolete in ncbitaxon"),
        (
            "http://purl.obolibrary.org/obo/NCBITaxon_9669",
            "obsolete in ncbitaxon; replaced by http://purl.obolibrary.org/obo/NCBITaxon_9669",
        ),
    ],
)
def test_lookup_term_obsolete(
    ols: responses.RequestsMock, replaced_by: str | None, reason: str
) -> None:
    iri = "http://purl.obolibrary.org/obo/NCBITaxon_1"
    ols.get(
        OLS_TERMS_URL,
        json=ols_body(
            iri, label="obsolete x", is_obsolete=True, term_replaced_by=replaced_by
        ),
    )
    assert lookup_term("ncbitaxon", iri) is None
    assert get_term_status(iri) == UnresolvedTerm(iri, TermStatus.NOT_FOUND, reason)


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ConnectionError("no network"),
        requests.exceptions.ConnectTimeout("timed out"),
        requests.exceptions.ReadTimeout("timed out"),
    ],
)
def test_lookup_term_unreachable(
    ols: responses.RequestsMock, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    ols.get(OLS_TERMS_URL, body=error)
    assert lookup_term("ncbitaxon", FERRET) is None
    status = get_term_status(FERRET)
    assert status is not None
    assert status.status is TermStatus.UNVERIFIED
    assert status.reason.startswith(f"{type(error).__name__}: ")
    assert len(ols.calls) == terms.OLS_ATTEMPTS
    assert f"Could not verify ontology term {FERRET}" in caplog.text


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "status,reason",
    [
        (503, "Service Unavailable"),
        (500, "Internal Server Error"),
        (429, "Too Many Requests"),
    ],
)
def test_lookup_term_server_error(
    ols: responses.RequestsMock, status: int, reason: str
) -> None:
    ols.get(OLS_TERMS_URL, status=status)
    assert lookup_term("ncbitaxon", FERRET) is None
    assert get_term_status(FERRET) == UnresolvedTerm(
        FERRET, TermStatus.UNVERIFIED, f"OLS answered {status} {reason}"
    )
    assert len(ols.calls) == terms.OLS_ATTEMPTS


@pytest.mark.ai_generated
def test_lookup_term_server_error_then_success(ols: responses.RequestsMock) -> None:
    ols.get(OLS_TERMS_URL, status=502)
    ols.get(OLS_TERMS_URL, json=ols_body(FERRET))
    term = lookup_term("ncbitaxon", FERRET)
    assert term is not None and term.label == "Mustela putorius furo"
    assert get_term_status(FERRET) is None
    assert len(ols.calls) == 2


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "kwargs",
    [
        {"body": "<html>Maintenance</html>", "content_type": "text/html"},
        {"json": {"page": {"totalElements": 0}}},
        {"json": ols_body(FERRET, label=None)},
        {"json": ols_body(FERRET, label="  ")},
        {"json": ols_body(FERRET, obo_synonym=["domestic ferret"])},
        {"json": ols_body(FERRET, obo_synonym={"name": "domestic ferret"})},
        {"json": ols_body(FERRET, obo_synonym=[{"name": None}])},
        {"json": {"_embedded": {"terms": ["x"]}}},
        {"json": ["x"]},
        {"status": 400, "json": {"error": "Bad Request"}},
    ],
    ids=[
        "not-json",
        "no-terms",
        "no-label",
        "blank-label",
        "synonym-strings",
        "synonyms-dict",
        "synonym-no-name",
        "term-string",
        "json-list",
        "client-error",
    ],
)
def test_lookup_term_unexpected_response(
    ols: responses.RequestsMock, kwargs: dict[str, Any]
) -> None:
    ols.get(OLS_TERMS_URL, **kwargs)
    assert lookup_term("ncbitaxon", FERRET) is None
    status = get_term_status(FERRET)
    assert status is not None
    assert status.status is TermStatus.UNVERIFIED
    assert status.reason.startswith("unexpected response from OLS: ")
    assert len(ols.calls) == 1


@pytest.mark.ai_generated
def test_lookup_term_concurrent(monkeypatch: pytest.MonkeyPatch) -> None:
    # Threads looking up the same term (e.g., uploading files of one species)
    # wait for one query
    queries = []
    started = threading.Event()

    def slow_query(ontology: str, iri: str) -> UnresolvedTerm:
        queries.append(iri)
        started.set()
        time.sleep(0.2)
        return UnresolvedTerm(iri, TermStatus.UNVERIFIED, "down")

    terms._reset()
    monkeypatch.setattr(terms, "_query_ols", slow_query)
    try:
        with ThreadPoolExecutor(8) as pool:
            results = list(
                pool.map(lambda _: lookup_term("ncbitaxon", FERRET), range(8))
            )
    finally:
        terms._reset()
    assert results == [None] * 8
    assert queries == [FERRET]


@pytest.mark.ai_generated
def test_lookup_term_unverified_expires(
    ols: responses.RequestsMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    ols.get(OLS_TERMS_URL, body=requests.exceptions.ConnectionError("no network"))
    assert lookup_term("ncbitaxon", FERRET) is None
    # within UNVERIFIED_RETRY_AFTER, the failure is remembered
    assert lookup_term("ncbitaxon", FERRET) is None
    assert len(ols.calls) == terms.OLS_ATTEMPTS
    # after it, the term is looked up again
    monkeypatch.setattr(terms, "UNVERIFIED_RETRY_AFTER", 0)
    ols.replace(responses.GET, OLS_TERMS_URL, json=ols_body(FERRET))
    term = lookup_term("ncbitaxon", FERRET)
    assert term is not None
    assert len(ols.calls) == terms.OLS_ATTEMPTS + 1
    # The failure is still reported, for metadata obtained before
    status = get_term_status(FERRET)
    assert status is not None and status.status is TermStatus.UNVERIFIED


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ConnectionError("no network"),
        requests.exceptions.ReadTimeout("too slow"),
    ],
    ids=["connection-error", "timeout"],
)
def test_species_unknown_iri_lookup_fails(
    ols: responses.RequestsMock, error: Exception
) -> None:
    # An NCBITaxon IRI not in species_map whose label cannot be looked up
    # still gets a name, as dandischema requires one, and is reported as not
    # verified.  requests raises its own ConnectionError, which is not the
    # builtin one that the ontobee lookup used to catch.
    iri = "http://purl.obolibrary.org/obo/NCBITaxon_999999999"
    ols.get(OLS_TERMS_URL, body=error)
    species_rec = extract_species({"species": iri})
    assert species_rec is not None
    assert str(species_rec.identifier) == iri
    assert species_rec.name == iri
    assert len(ols.calls) == terms.OLS_ATTEMPTS
    (unresolved,) = find_unresolved_terms(
        {"species": species_rec.model_dump(mode="json")}
    )
    assert unresolved.iri == iri
    assert unresolved.status is TermStatus.UNVERIFIED
    assert type(error).__name__ in unresolved.reason


@pytest.mark.ai_generated
def test_find_unresolved_terms_after_retry(
    fake_ols: FakeOLS, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Metadata extracted while OLS was down has the IRI for the name and is
    # reported; metadata extracted once it is back has the term's name and is
    # not, though the IRI's earlier failure is still recorded
    fake_ols.add_failure(BULBOSUS, TermStatus.UNVERIFIED, "OLS answered 503")
    before = extract_species({"species": BULBOSUS})
    assert before is not None and before.name == BULBOSUS
    monkeypatch.setattr(terms, "UNVERIFIED_RETRY_AFTER", 0)
    fake_ols.add_term(BULBOSUS, "Cyperus bulbosus")
    after = extract_species({"species": BULBOSUS})
    assert after is not None and after.name == "Cyperus bulbosus"
    assert find_unresolved_terms({"species": before.model_dump(mode="json")}) == [
        UnresolvedTerm(BULBOSUS, TermStatus.UNVERIFIED, "OLS answered 503")
    ]
    assert find_unresolved_terms({"species": after.model_dump(mode="json")}) == []


@pytest.mark.ai_generated
def test_find_unresolved_terms(fake_ols: FakeOLS) -> None:
    other = "http://purl.obolibrary.org/obo/NCBITaxon_999999999"
    fake_ols.add_failure(BULBOSUS, TermStatus.UNVERIFIED, "down")
    assert lookup_term("ncbitaxon", BULBOSUS) is None
    assert lookup_term("ncbitaxon", other) is None
    metadata = {
        "wasAttributedTo": [
            {"species": {"identifier": BULBOSUS, "name": BULBOSUS}},
            {"species": {"identifier": BULBOSUS, "name": BULBOSUS}},
        ],
        "about": [{"identifier": other, "name": other, "schemaKey": "Anatomy"}],
        # the term's name, so not from the failed lookup
        "wasDerivedFrom": [
            {"species": {"identifier": BULBOSUS, "name": "Cyperus bulbosus"}}
        ],
        # an IRI for a name, but one that was not looked up
        "approach": [{"identifier": FERRET, "name": FERRET}],
    }
    unresolved = find_unresolved_terms(metadata)
    assert unresolved == [
        UnresolvedTerm(BULBOSUS, TermStatus.UNVERIFIED, "down"),
        UnresolvedTerm(other, TermStatus.NOT_FOUND, "no such term in ncbitaxon"),
    ]
    assert describe_unresolved_terms(unresolved) == (
        f"{BULBOSUS} unverified (down); {other} not found (no such term in ncbitaxon)"
    )


@pytest.mark.ai_generated
def test_find_unresolved_terms_model(fake_ols: FakeOLS) -> None:
    fake_ols.add_failure(BULBOSUS, TermStatus.UNVERIFIED)
    species = extract_species({"species": BULBOSUS})
    asset = BareAsset(
        contentSize=0,
        encodingFormat="application/x-nwb",
        digest={"dandi:dandi-etag": "0" * 32 + "-1"},
        path="sub-1/sub-1.nwb",
        wasAttributedTo=[{"identifier": "1", "species": species}],
    )
    (unresolved,) = find_unresolved_terms(asset)
    assert unresolved.iri == BULBOSUS


@pytest.mark.ai_generated
@pytest.mark.parametrize(
    "status,severity,validation_id",
    [
        (TermStatus.NOT_FOUND, Severity.ERROR, "DANDI.TERM_NOT_FOUND"),
        (TermStatus.UNVERIFIED, Severity.WARNING, "DANDI.TERM_UNVERIFIED"),
    ],
)
def test_validate_unresolved_species(
    fake_ols: FakeOLS,
    simple1_nwb_metadata: dict[str, Any],
    tmp_path: Path,
    status: TermStatus,
    severity: Severity,
    validation_id: str,
) -> None:
    fake_ols.add_failure(BULBOSUS, status, "test failure")
    path = make_nwb_file(
        tmp_path / "sub-1.nwb",
        subject=pynwb.file.Subject(
            subject_id="1", age="P30D", sex="M", species=BULBOSUS
        ),
        **simple1_nwb_metadata,
    )
    results = [
        r
        for r in dandi_file(path).get_validation_errors(
            schema_version=DANDI_SCHEMA_VERSION
        )
        if r.id is not None and r.id.startswith("DANDI.TERM_")
    ]
    assert [(r.id, r.severity, r.path) for r in results] == [
        (validation_id, severity, path)
    ]
    assert BULBOSUS in (results[0].message or "")
    assert "test failure" in (results[0].message or "")


@pytest.mark.ai_generated
def test_validate_resolved_species(
    fake_ols: FakeOLS, simple1_nwb_metadata: dict[str, Any], tmp_path: Path
) -> None:
    fake_ols.add_term(BULBOSUS, "Cyperus bulbosus")
    path = make_nwb_file(
        tmp_path / "sub-1.nwb",
        subject=pynwb.file.Subject(
            subject_id="1", age="P30D", sex="M", species=BULBOSUS
        ),
        **simple1_nwb_metadata,
    )
    assert not [
        r
        for r in dandi_file(path).get_validation_errors(
            schema_version=DANDI_SCHEMA_VERSION
        )
        if r.id is not None and r.id.startswith("DANDI.TERM_")
    ]
    assert fake_ols.queries == [BULBOSUS]


@pytest.mark.ai_generated
def test_check_terms_resolved(fake_ols: FakeOLS) -> None:
    fake_ols.add_failure(BULBOSUS, TermStatus.UNVERIFIED, "down")
    species = extract_species({"species": BULBOSUS})
    assert species is not None
    check_terms_resolved(
        {"species": {"identifier": BULBOSUS, "name": "Cyperus bulbosus"}}
    )
    with pytest.raises(UnresolvedTermsError) as excinfo:
        check_terms_resolved({"species": species.model_dump(mode="json")})
    assert excinfo.value.terms == [
        UnresolvedTerm(BULBOSUS, TermStatus.UNVERIFIED, "down")
    ]
    assert str(excinfo.value).startswith(
        f"Ontology terms could not be resolved: {BULBOSUS} unverified (down)."
    )


@pytest.mark.ai_generated
@pytest.mark.parametrize("kind", ["nwb", "zarr"])
def test_iter_upload_refuses_unresolved_terms(
    fake_ols: FakeOLS, simple1_nwb_metadata: dict[str, Any], tmp_path: Path, kind: str
) -> None:
    # Code that uploads with the library rather than with `dandi upload` cannot
    # send metadata with unresolved terms either
    fake_ols.add_failure(BULBOSUS, TermStatus.NOT_FOUND, "no such term")
    if kind == "nwb":
        path = make_nwb_file(
            tmp_path / "sub-1.nwb",
            subject=pynwb.file.Subject(
                subject_id="1", age="P30D", sex="M", species=BULBOSUS
            ),
            **simple1_nwb_metadata,
        )
        metadata = (
            dandi_file(path).get_metadata().model_dump(mode="json", exclude_none=True)
        )
    else:
        path = tmp_path / "sample.zarr"
        zarr.save(path, np.arange(10))
        species = extract_species({"species": BULBOSUS})
        assert species is not None
        metadata = {"wasAttributedTo": [{"species": species.model_dump(mode="json")}]}
    dfile = dandi_file(path)
    assert isinstance(dfile, LocalAsset)
    dandiset = Mock()
    with pytest.raises(UnresolvedTermsError):
        next(dfile.iter_upload(dandiset, metadata))
    assert dandiset.mock_calls == []
