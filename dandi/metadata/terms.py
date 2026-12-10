"""
Ontology terms looked up online, and what came of those lookups

An ontology term given by its IRI and not found in a registry bundled with
dandi-cli (such as :file:`dandi/data/vocab/ncbitaxon.json`) is looked up in the
`Ontology Lookup Service <https://www.ebi.ac.uk/ols4>`_ (OLS).  A lookup that
fails does not raise: the extractor uses the IRI as the term's name, and the
failure is recorded, as one of the `TermStatus` values, for the rest of the
process.  Code that sends metadata to the archive finds the terms that were not
resolved with `find_unresolved_terms()`, and refuses the metadata if there are
any; ``dandi validate --schema`` reports them.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum
from threading import Lock
import time
from typing import Any

from pydantic import BaseModel
import requests

from .. import get_logger

lgr = get_logger()

#: The base URL of the API of the Ontology Lookup Service
OLS_API_URL = "https://www.ebi.ac.uk/ols4/api"

#: Seconds to wait for a response from OLS
OLS_TIMEOUT = 30

#: How many times to ask OLS when it cannot be reached or answers with a
#: server error
OLS_ATTEMPTS = 2

#: Seconds to wait before asking OLS again
OLS_RETRY_WAIT = 2.0

#: Seconds after which a term that could not be verified is looked up again,
#: so that a transient failure does not affect the rest of a long-running
#: process
UNVERIFIED_RETRY_AFTER = 300.0


class TermStatus(Enum):
    """Why an ontology term could not be resolved"""

    #: The ontology service answered that there is no such term, or that the
    #: term is obsolete
    NOT_FOUND = "not found"

    #: The ontology service could not be reached, or failed to answer
    UNVERIFIED = "unverified"


@dataclass(frozen=True)
class OntologyTerm:
    """An ontology term, as the ontology service describes it"""

    #: The term's IRI
    iri: str
    #: The term's label (``rdfs:label``)
    label: str
    #: The term's synonyms, as pairs of the synonym and its type (e.g.,
    #: ``"genbank common name"`` in NCBITaxon), if any
    synonyms: tuple[tuple[str, str | None], ...] = ()

    def synonym_of_type(self, synonym_type: str) -> str | None:
        """Return the first of the term's synonyms of the given type, if any"""
        return next((s for s, t in self.synonyms if t == synonym_type), None)


@dataclass(frozen=True)
class UnresolvedTerm:
    """An ontology term that could not be resolved"""

    #: The term's IRI
    iri: str
    #: Why it could not be resolved
    status: TermStatus
    #: What went wrong, for messages
    reason: str


@dataclass
class _Failure:
    term: UnresolvedTerm
    #: When the lookup failed, as `time.monotonic()`
    when: float


# What came of the lookups made in this process, by IRI.  A term that was
# resolved stays in `_resolved`; one that was not stays in `_failed`, even if a
# later lookup resolves it, so that metadata obtained from the failed lookup can
# still be told apart (see `find_unresolved_terms()`).
_resolved: dict[str, OntologyTerm] = {}
_failed: dict[str, _Failure] = {}
_lock = Lock()


def lookup_term(ontology: str, iri: str) -> OntologyTerm | None:
    """
    Look up an ontology term by its IRI in the Ontology Lookup Service

    What comes of a lookup is remembered for the rest of the process, except
    that a term that could not be verified is looked up again once
    `UNVERIFIED_RETRY_AFTER` seconds have passed.  A failed lookup is logged
    (once per IRI) as a warning.

    Parameters
    ----------
    ontology : str
        The OLS identifier of the ontology, e.g., ``"ncbitaxon"``
    iri : str
        The term's IRI, e.g., ``"http://purl.obolibrary.org/obo/NCBITaxon_9669"``

    Returns
    -------
    OntologyTerm | None
        The term, or `None` if it could not be resolved; `get_term_status()`
        then says why
    """
    with _lock:
        if (term := _resolved.get(iri)) is not None:
            return term
        failure = _failed.get(iri)
        if failure is not None and (
            failure.term.status is TermStatus.NOT_FOUND
            or time.monotonic() - failure.when < UNVERIFIED_RETRY_AFTER
        ):
            return None
    result = _query_ols(ontology, iri)
    with _lock:
        if isinstance(result, OntologyTerm):
            _resolved[iri] = result
            return result
        _failed[iri] = _Failure(result, time.monotonic())
    if result.status is TermStatus.NOT_FOUND:
        lgr.warning("Ontology term %s was not found: %s", iri, result.reason)
    else:
        lgr.warning(
            "Could not verify ontology term %s (%s); using its IRI as its name",
            iri,
            result.reason,
        )
    return None


def get_term_status(iri: str) -> UnresolvedTerm | None:
    """
    Return why the ontology term with the given IRI could not be resolved, or
    `None` if it has not failed to be resolved in this process

    A term that failed to be resolved is reported even if a later lookup
    resolved it, so this tells nothing about metadata obtained after that;
    `find_unresolved_terms()` does.
    """
    with _lock:
        failure = _failed.get(iri)
    return None if failure is None else failure.term


def find_unresolved_terms(metadata: BaseModel | dict[str, Any]) -> list[UnresolvedTerm]:
    """
    Return the ontology terms in ``metadata`` that could not be resolved

    These are the terms (records with an ``identifier`` and a ``name``) that
    have their IRI for a name because looking them up failed in this process.
    Metadata with such terms must not be sent to the archive, as their names
    are not the ones the archive would otherwise get for those IRIs.

    Parameters
    ----------
    metadata : pydantic.BaseModel | dict
        Metadata, e.g., a `dandischema.models.BareAsset`, or such as dumped
        in JSON mode

    Returns
    -------
    list[UnresolvedTerm]
        The unresolved terms, each listed once, in the order found
    """
    if isinstance(metadata, BaseModel):
        metadata = metadata.model_dump(mode="json", exclude_none=True)
    found: dict[str, UnresolvedTerm] = {}
    for record in _iter_records(metadata):
        iri = record.get("identifier")
        if not isinstance(iri, str) or record.get("name") != iri or iri in found:
            continue
        if (term := get_term_status(iri)) is not None:
            found[iri] = term
    return list(found.values())


def describe_unresolved_terms(terms: list[UnresolvedTerm]) -> str:
    """Return a message describing why the given terms could not be resolved"""
    return "; ".join(f"{t.iri} {t.status.value} ({t.reason})" for t in terms)


def _iter_records(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for v in value.values():
            yield from _iter_records(v)
    elif isinstance(value, list):
        for v in value:
            yield from _iter_records(v)


def _query_ols(ontology: str, iri: str) -> OntologyTerm | UnresolvedTerm:
    url = f"{OLS_API_URL}/ontologies/{ontology}/terms"
    error: str | None = None
    for attempt in range(OLS_ATTEMPTS):
        if attempt:
            time.sleep(OLS_RETRY_WAIT)
        try:
            r = requests.get(url, params={"iri": iri}, timeout=OLS_TIMEOUT)
        except requests.RequestException as e:
            error = f"{type(e).__name__}: {e}"
            continue
        if r.status_code >= 500:
            error = f"OLS answered {r.status_code} {r.reason}"
            continue
        break
    else:
        assert error is not None
        return UnresolvedTerm(iri, TermStatus.UNVERIFIED, error)
    if r.status_code == 404:
        return UnresolvedTerm(iri, TermStatus.NOT_FOUND, f"no such term in {ontology}")
    try:
        r.raise_for_status()
        terms = r.json()["_embedded"]["terms"]
        data = next(t for t in terms if t["iri"] == iri)
        label = data["label"]
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f"label {label!r}")
        synonyms = tuple(
            (s["name"], s.get("type"))
            for s in data.get("obo_synonym") or []
            if isinstance(s.get("name"), str)
        )
    except StopIteration:
        return UnresolvedTerm(iri, TermStatus.NOT_FOUND, f"no such term in {ontology}")
    except (requests.RequestException, ValueError, LookupError, TypeError) as e:
        return UnresolvedTerm(
            iri,
            TermStatus.UNVERIFIED,
            f"unexpected response from OLS: {type(e).__name__}: {e}",
        )
    if data.get("is_obsolete"):
        reason = f"obsolete in {ontology}"
        if replaced_by := data.get("term_replaced_by"):
            reason += f"; replaced by {replaced_by}"
        return UnresolvedTerm(iri, TermStatus.NOT_FOUND, reason)
    return OntologyTerm(iri=iri, label=label.strip(), synonyms=synonyms)


def _reset() -> None:
    """Forget the lookups made so far; for tests"""
    with _lock:
        _resolved.clear()
        _failed.clear()
