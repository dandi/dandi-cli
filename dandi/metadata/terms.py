"""
Ontology terms looked up online, and what came of those lookups

An ontology term given by its IRI and not found in a registry bundled with
dandi-cli (such as :file:`dandi/data/vocab/ncbitaxon.json`) is looked up in the
`Ontology Lookup Service <https://www.ebi.ac.uk/ols4>`_ (OLS).  A lookup that
fails does not raise: the extractor uses the IRI as the term's name, and the
failure is recorded, as one of the `TermStatus` values, for the rest of the
process.  Code that sends metadata to the archive finds the terms that were not
resolved with `find_unresolved_terms()`: uploading refuses metadata with any
(`check_terms_resolved()`), and ``dandi validate --schema`` reports them.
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
from ..exceptions import UnresolvedTermsError

lgr = get_logger()

#: The base URL of the API of the Ontology Lookup Service
OLS_API_URL = "https://www.ebi.ac.uk/ols4/api"

#: Seconds to wait for a connection to OLS, and for each read of its response
OLS_TIMEOUT = 10

#: How many times to ask OLS when it cannot be reached, answers with a server
#: error, or asks to slow down (429)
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


@dataclass(frozen=True)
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
# One lock per IRI, so that threads looking the same term up (e.g., uploading
# files of the same species) wait for one lookup instead of each making one.
# Like the lookups, the locks are kept for the rest of the process: there is
# one per term looked up, which is few.
_iri_locks: dict[str, Lock] = {}

#: What may help with a term that an ontology does not have, by ontology; the
#: term's ID within the ontology is substituted for ``{id}``
_NOT_FOUND_HINTS = {
    "ncbitaxon": (
        "if it is an old NCBI Taxonomy ID, it may have been merged into "
        "another: look it up at https://www.ncbi.nlm.nih.gov/datasets/taxonomy/{id}/"
    ),
}


def lookup_term(ontology: str, iri: str) -> OntologyTerm | None:
    """
    Look up an ontology term by its IRI in the Ontology Lookup Service

    What comes of a lookup is remembered for the rest of the process, except
    that a term that could not be verified is looked up again once
    `UNVERIFIED_RETRY_AFTER` seconds have passed.  Concurrent lookups of the
    same term wait for one query.  Each failed query is logged as a warning.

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
        iri_lock = _iri_locks.setdefault(iri, Lock())
    with iri_lock:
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


def check_terms_resolved(metadata: BaseModel | dict[str, Any]) -> None:
    """
    Raise `~dandi.exceptions.UnresolvedTermsError` if ``metadata`` has ontology
    terms that could not be resolved (see `find_unresolved_terms()`)

    This is called before any metadata is uploaded to the archive.
    """
    if unresolved := find_unresolved_terms(metadata):
        raise UnresolvedTermsError(
            "Ontology terms could not be resolved: "
            f"{describe_unresolved_terms(unresolved)}.  Correct a term that was "
            "not found; try again later for one that could not be verified.",
            unresolved,
        )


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
            # A fixed wait, even after a 429 with a Retry-After: with so few
            # attempts, a longer wait would only delay reporting the term as
            # unverified, and it is looked up again later anyway
            time.sleep(OLS_RETRY_WAIT)
        try:
            r = requests.get(url, params={"iri": iri}, timeout=OLS_TIMEOUT)
        except requests.RequestException as e:
            error = f"{type(e).__name__}: {e}"
            continue
        if r.status_code >= 500 or r.status_code == 429:
            error = f"OLS answered {r.status_code} {r.reason}"
            continue
        break
    else:
        assert error is not None
        return UnresolvedTerm(iri, TermStatus.UNVERIFIED, error)
    if r.status_code == 404:
        return _not_found(ontology, iri)
    try:
        r.raise_for_status()
        terms = r.json()["_embedded"]["terms"]
        data = next(t for t in terms if t["iri"] == iri)
        label = data["label"]
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f"label {label!r}")
        # A synonym in a form not understood may be the common name, and a
        # name made without it would differ from the one made with it
        raw_synonyms = data.get("obo_synonym") or []
        if not isinstance(raw_synonyms, list) or not all(
            isinstance(s, dict) and isinstance(s.get("name"), str) for s in raw_synonyms
        ):
            raise TypeError(f"obo_synonym {raw_synonyms!r}")
        synonyms = tuple(
            (s["name"], s.get("type") if isinstance(s.get("type"), str) else None)
            for s in raw_synonyms
        )
    except StopIteration:
        return _not_found(ontology, iri)
    except (
        requests.RequestException,
        ValueError,
        LookupError,
        TypeError,
        AttributeError,
    ) as e:
        return UnresolvedTerm(
            iri,
            TermStatus.UNVERIFIED,
            f"unexpected response from OLS: {type(e).__name__}: {e}",
        )
    if data.get("is_obsolete") is True:
        reason = f"obsolete in {ontology}"
        if replaced_by := data.get("term_replaced_by"):
            reason += f"; replaced by {replaced_by}"
        return UnresolvedTerm(iri, TermStatus.NOT_FOUND, reason)
    return OntologyTerm(iri=iri, label=label.strip(), synonyms=synonyms)


def _not_found(ontology: str, iri: str) -> UnresolvedTerm:
    reason = f"no such term in {ontology}"
    if hint := _NOT_FOUND_HINTS.get(ontology):
        reason += "; " + hint.format(id=iri.rsplit("_", 1)[-1])
    return UnresolvedTerm(iri, TermStatus.NOT_FOUND, reason)


def _reset() -> None:
    """Forget the lookups made so far; for tests"""
    with _lock:
        _resolved.clear()
        _failed.clear()
        _iri_locks.clear()
