from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
import re
from typing import Any, TypedDict, TypeVar
from uuid import uuid4
from xml.dom.minidom import parseString

from dandischema import models
import requests
import tenacity
from yarl import URL

from .brain_areas import locations_to_ccf_mouse_anatomy
from .. import __version__
from ..utils import ensure_datetime


def _parse_iso8601(age: str) -> list[str]:
    """checking if age is proper iso8601, additional formatting"""
    # allowing for comma instead of ., e.g. P1,5D
    age = age.replace(",", ".")
    pattern = (
        r"^P(?!$)(\d+(?:\.\d+)?Y)?(\d+(?:\.\d+)?M)?(\d+(?:\.\d+)?W)?(\d+(?:\.\d+)?D)?"
        r"(T(?=\d)(\d+(?:\.\d+)?H)?(\d+(?:\.\d+)?M)?(\d+(?:\.\d+)?S)?)?$"
    )
    m = re.match(pattern, age, flags=re.I)
    if m:
        age_f = ["P"] + [m[i] for i in range(1, 6) if m[i]]
        # expanding the Time part (todo: can be done already in pattern)
        if "T" in age_f[-1]:
            mT = re.match(
                r"^T(\d+(?:\.\d+)?H)?(\d+(?:\.\d+)?M)?(\d+(?:\.\d+)?S)?",
                age_f[-1],
                flags=re.I,
            )
            if mT is None:
                raise ValueError(
                    f"Failed to parse the trailing part of age {age_f[-1]!r}"
                )
            age_f = age_f[:-1] + ["T"] + [mT[i] for i in range(1, 3) if mT[i]]
        # checking if there are decimal parts in the higher order components
        _check_decimal_parts(age_f)
        return age_f
    else:
        raise ValueError(f"ISO 8601 expected, but {age!r} was received")


def _parse_age_re(age: str, unit: str, tp: str = "date") -> tuple[str, str | None]:
    """finding parts that have <value> <unit> in various forms"""

    if unit == "Y":
        pat_un = "y(ear)?"
    elif unit == "M" and tp == "date":
        pat_un = "(month|mon|mo|m)"
    elif unit == "W":
        pat_un = "w(eek)?"
    elif unit == "D":
        pat_un = "d(ay)?"
    elif unit == "H":
        pat_un = "h(our)?"
    elif unit == "M" and tp == "time":
        pat_un = "(min|m(inute)?)"
    elif unit == "S":
        pat_un = "(sec|s(econd)?)"
    else:
        raise AssertionError(f"Unexpected unit: {unit!r}")

    m = re.match(rf"(\d+\.?\d*)\s*({pat_un}s?)", age, flags=re.I)
    swap_flag = False
    if m is None:
        # checking pattern with "unit" word
        m = re.match(rf"(\d+\.?\d*)\s*units?:?\s*({pat_un}s?)", age, flags=re.I)
        if m is None:
            # checking pattern with swapped order
            m = re.match(rf"({pat_un}s?)\s*(\d+\.?\d*)", age, flags=re.I)
            swap_flag = True
            if m is None:
                return age, None
    qty = m[3 if swap_flag else 1]
    if "." in qty:
        qty = float(qty)
        if int(qty) == qty:
            qty = int(qty)
    else:
        qty = int(qty)
    return (age[: m.start()] + age[m.end() :]).strip(), f"{qty}{unit}"


def _parse_hours_format(age: str) -> tuple[str, list[str]]:
    """parsing format 0:30:10"""
    m = re.match(r"\s*(\d\d?):(\d\d):(\d\d)", age)
    if m:
        time_part = ["T", f"{int(m[1])}H", f"{int(m[2])}M", f"{int(m[3])}S"]
        return (age[: m.start()] + age[m.end() :]).strip(), time_part
    else:
        return age, []


def _check_decimal_parts(age_parts: list[str]) -> None:
    """checking if decimal parts are only in the lowest order component"""
    # if the last part is the T component I have to separate the parts
    decim_part = ["." in el for el in age_parts]
    if len(decim_part) > 1 and any(decim_part[:-1]):
        raise ValueError("Decimal fraction allowed in the lowest order part only.")


def _check_range_limits(limits: list[list[str]]) -> None:
    """checking if the upper limit is bigger than the lower limit"""
    ok = True
    units_t = dict(zip(["S", "M", "H"], range(3)))
    units_d = dict(zip(["D", "W", "M", "Y"], range(4)))
    lower, upper = limits
    units_order = units_d
    for ii, el in enumerate(upper):
        if ii == len(lower):  # nothing to compare in the lower limit
            break
        if el == "T":  # changing to the time-related unit order
            if lower[ii] != "T":  # lower unit still has
                ok = False
                break
            units_order = units_t
        elif el == lower[ii]:
            continue
        else:  # comparing the first element that differs
            if el[-1] == lower[ii][-1]:  # the same unit
                if float(el[:-1]) > float(lower[ii][:-1]):
                    break
                elif float(el[:-1]) == float(
                    lower[ii][:-1]
                ):  # in case having 2.D and 2D
                    continue
                else:
                    ok = False
                    break
            elif units_order[el[-1]] > units_order[lower[ii][-1]]:
                break
            else:  # lower limit has higher unit
                ok = False
                break
    if len(lower) > len(upper):  # lower has still more elements
        ok = False
    if not ok:
        raise ValueError(
            "The upper limit has to be larger than the lower limit, "
            "and they should have consistent units."
        )


def parse_age(age: str | None) -> tuple[str, str]:
    """
    Parsing age field and converting into an ISO 8601 duration

    Parameters
    ----------
    age : str

    Returns
    -------
    tuple[str, str]
    """

    if not age:
        raise ValueError("Age is empty")

    age_orig = age

    if age.lower().startswith("gestation"):
        age = re.sub("^gest[a-z]*", "", age, flags=re.I)
        ref = "Gestational"
    else:
        ref = "Birth"

    age = age.strip()

    if "/" in age and len(age.split("/")) == 2:  # age as a range
        age = age.replace(" ", "")
        limits = []
        for el in age.split("/"):
            if el.startswith("P"):
                limits.append(_parse_iso8601(el))
            elif el == "":  # start or end of range is unknown
                limits.append([""])
            else:
                raise ValueError(
                    f"Ages that use / for range need to use ISO8601 format, "
                    f"but {el!r} found."
                )
        age_f = limits[0] + ["/"] + limits[1]
        # if both limits provided checking if the upper limit is bigegr than the lower
        if limits[0][0] and limits[1][0]:
            _check_range_limits(limits)
    elif age.startswith("P"):
        age_f = _parse_iso8601(age)
    else:  # trying to figure out any free form
        # removing some symbols
        for symb in [",", ";", "(", ")"]:
            age = age.replace(symb, " ")
        age = age.strip()
        if not age:
            raise ValueError("Age doesn't have any information")

        date_f: list[str] = []
        for unit in ["Y", "M", "W", "D"]:
            if not age:
                break
            age, part_f = _parse_age_re(age, unit)
            if part_f and date_f:
                date_f.append(part_f)
            elif part_f:
                date_f = ["P", part_f]

        if ref == "Birth":
            time_f: list[str] = []
            for un in ["H", "M", "S"]:
                if not age:
                    break
                age, part_f = _parse_age_re(age, un, tp="time")
                if part_f and time_f:
                    time_f.append(part_f)
                elif part_f:
                    time_f = ["T", part_f]
            # trying to find formats 00:00:00 for time
            if not time_f:
                age, time_f = _parse_hours_format(age)

            age_f = date_f + time_f
        elif ref == "Gestational":
            # ignore time formats for Gestational (unless it is needed in the future)
            age_f = date_f
        if set(age) - {" ", ".", ",", ":", ";"}:
            raise ValueError(
                f"Cannot parse age {age_orig!r}: no rules to convert {age!r}"
            )
        # checking if there are decimal parts in the higher order components
        _check_decimal_parts(age_f)

    return "".join(age_f), ref


def extract_age(metadata: dict) -> models.PropertyValue | None:
    try:
        dob = ensure_datetime(metadata["date_of_birth"])
        start = ensure_datetime(metadata["session_start_time"])
    except (KeyError, TypeError, ValueError):
        if metadata.get("age") is not None:
            duration, ref = parse_age(metadata["age"])
            if metadata.get("age__reference") == "gestational":
                ref = "Gestational"
        else:
            return None
    else:
        duration, ref = timedelta2duration(start - dob), "Birth"
    return models.PropertyValue(
        value=duration,
        unitText="ISO-8601 duration",
        valueReference=models.PropertyValue(
            value=getattr(models.AgeReferenceType, f"{ref}Reference")
        ),
    )


def timedelta2duration(delta: timedelta) -> str:
    """
    Convert a datetime.timedelta to ISO 8601 duration format

    Parameters
    ----------
    delta : datetime.timedelta

    Returns
    -------
    str
    """
    s = "P"
    if delta.days:
        s += f"{delta.days}D"
    if delta.seconds or delta.microseconds:
        sec: int | float = delta.seconds
        if delta.microseconds:
            # Don't add when microseconds is 0, so that sec will be an int then
            sec += delta.microseconds / 1e6
        s += f"T{sec}S"
    if s == "P":
        s += "0D"
    return s


# Names for the sex IRIs which ``extract_sex`` produces itself
SEX_NAMES_BY_IRI = {
    "http://purl.obolibrary.org/obo/PATO_0000384": "Male",
    "http://purl.obolibrary.org/obo/PATO_0000383": "Female",
    "http://purl.obolibrary.org/obo/PATO_0001340": "Hermaphrodite",
}


def _is_c_elegans(species: Any) -> bool:
    """Whether NWB ``subject.species`` designates *Caenorhabditis elegans*"""
    if not isinstance(species, str):
        return False
    species = species.strip().lower()
    return (
        species in ("c. elegans", "caenorhabditis elegans")
        or species.startswith("caenorhabditis elegans ")
        or species.endswith("/ncbitaxon_6239")
    )


def extract_sex(metadata: dict) -> models.SexType | None:
    value = metadata.get("sex", None)
    c_elegans_sex = metadata.get("c_elegans_sex")
    is_c_elegans = _is_c_elegans(metadata.get("species"))
    if (
        isinstance(c_elegans_sex, str)
        and c_elegans_sex.strip().lower() in ("xx", "xo")
        and (value is None or value.strip().lower() in ("", "o", "other"))
    ):
        # CElegansSubject of ndx-subjects records the sex there and fixes
        # `sex` to "O"
        value = c_elegans_sex
        is_c_elegans = True
    if value is not None and value != "":
        value_orig = value.strip()
        value = value_orig.lower()
        if value in ["m", "male"]:
            value_id = "http://purl.obolibrary.org/obo/PATO_0000384"
            value = "Male"
        elif value in ["f", "female"]:
            value_id = "http://purl.obolibrary.org/obo/PATO_0000383"
            value = "Female"
        elif value == "hermaphrodite":
            value_id = "http://purl.obolibrary.org/obo/PATO_0001340"
            value = "Hermaphrodite"
        elif value in ["xx", "xo"] and is_c_elegans:
            # nwbinspector requires XX (hermaphrodite) or XO (male) for C. elegans
            if value == "xx":
                value_id = "http://purl.obolibrary.org/obo/PATO_0001340"
                value = "Hermaphrodite"
            else:
                value_id = "http://purl.obolibrary.org/obo/PATO_0000384"
                value = "Male"
        elif value in ["unknown", "u"]:
            value_id = None
            value = "Unknown"
        elif value in ["other", "o"]:
            value_id = None
            value = "Other"
        elif value.startswith("http"):
            value_id = value_orig
            # dandischema requires a name; fall back to the IRI itself
            value = {k.lower(): v for k, v in SEX_NAMES_BY_IRI.items()}.get(
                value, value_id
            )
        else:
            raise ValueError(f"Cannot interpret sex field: {value}")
        return models.SexType(identifier=value_id, name=value)
    else:
        return None


def extract_strain(metadata: dict) -> models.StrainType | None:
    value = metadata.get("strain", None)
    if value:
        # Don't assign cell lines to strain
        if value.lower().startswith("cellline:"):
            return None
        return models.StrainType(name=value)
    else:
        return None


def extract_cellLine(metadata: dict) -> str | None:
    value: str = metadata.get("strain", "")
    if value and value.lower().startswith("cellline:"):
        return value.split(":", 1)[1].strip()
    else:
        return None


NCBITAXON_URI_TEMPLATE = "http://purl.obolibrary.org/obo/NCBITaxon_{}"

#: Separator between the current scientific name and the GenBank common name
#: within `SpeciesRecord.name`
SPECIES_NAME_SEPARATOR = " - "


@dataclass(frozen=True)
class SpeciesRecord:
    """A single species entry of the `species_map` lookup table.

    Attributes
    ----------
    common_names : tuple of str
        Additional lower-cased names the species may be referred to by.  These
        are only consulted if no record matched on `name` or `prefix`.
    prefix : str or None
        If not `None`, a lower-cased prefix such that any value starting with
        it as a whole word identifies this species, e.g. ``"mus"`` for
        *Mus musculus*, which matches ``"Mus musculus"`` but not
        ``"Mustela putorius furo"``.
    taxon_id : str
        The numeric NCBITaxon identifier, e.g. ``"10090"``.  The `uri` is
        derived from it so a record cannot carry a PURL that `extract_species`
        would fail to match.
    name : str
        The canonical DANDI name, formatted as
        ``"{current scientific name} - {GenBank common name}"``.
    """

    common_names: tuple[str, ...]
    prefix: str | None
    taxon_id: str
    name: str

    def __post_init__(self) -> None:
        # `common_names` is a tuple of one element for most entries, so a dropped
        # trailing comma leaves a plain `str` here. That is hashable, iterates as
        # lower-cased characters and therefore passes every other check below,
        # while making each of its letters match this species. Reject the type
        # rather than coercing it, since `tuple("mouse")` would silently produce
        # exactly that character tuple.
        if not isinstance(self.common_names, tuple):
            raise TypeError(
                f"Common names {self.common_names!r} of {self.uri} must be a "
                f"tuple, got {type(self.common_names).__name__}"
            )
        for common_name in self.common_names:
            if not common_name:
                raise ValueError(f"Common name of {self.uri} must not be empty")
            if common_name != common_name.lower():
                raise ValueError(
                    f"Common name {common_name!r} of {self.uri} must be lower-cased"
                )
        # An empty prefix starts every value, so such a record would match every
        # lookup and turn every other one into a "multiple species matched" error.
        if self.prefix is not None:
            if not self.prefix:
                raise ValueError(f"Prefix of {self.uri} must not be empty")
            if self.prefix != self.prefix.lower():
                raise ValueError(
                    f"Prefix {self.prefix!r} of {self.uri} must be lower-cased"
                )
        # `extract_species` recovers the id with `NCBITaxon_([0-9]+)`, so a
        # non-numeric id would build a URI that can never be matched back.
        if not self.taxon_id.isdigit():
            raise ValueError(
                f"Taxon id {self.taxon_id!r} of {self.name!r} must be numeric"
            )
        if SPECIES_NAME_SEPARATOR not in self.name:
            raise ValueError(
                f"Name {self.name!r} of {self.uri} must be formatted as "
                f"'{{scientific name}}{SPECIES_NAME_SEPARATOR}{{common name}}'"
            )

    @property
    def uri(self) -> str:
        """The NCBITaxon PURL for the species, see `NCBITAXON_URI_TEMPLATE`"""
        return NCBITAXON_URI_TEMPLATE.format(self.taxon_id)

    @property
    def scientific_name(self) -> str:
        """The current scientific name, i.e. the part of `name` before the separator"""
        return self.name.split(SPECIES_NAME_SEPARATOR, 1)[0]

    @property
    def genbank_common_name(self) -> str:
        """The GenBank common name, i.e. the part of `name` after the separator"""
        return self.name.split(SPECIES_NAME_SEPARATOR, 1)[1]

    def matches_name(self, value: str) -> bool:
        """Whether `value` identifies this species by its full `name`, either
        half of that name, or its `prefix`

        `value` is normalized here, so callers need not pre-normalize it.
        """
        value = value.strip().lower()
        return (
            value == self.name.lower()
            or (
                self.prefix is not None
                and re.match(rf"{re.escape(self.prefix)}(?![a-z])", value) is not None
            )
            or value == self.scientific_name.lower()
            or value == self.genbank_common_name.lower()
        )

    def matches_common_name(self, value: str) -> bool:
        """Whether `value` is one of this species' `common_names`

        `value` is normalized here, so callers need not pre-normalize it.
        """
        value = value.strip().lower()
        return any(value == common_name for common_name in self.common_names)


species_map = [
    SpeciesRecord(
        ("mouse",),
        "mus",
        "10090",
        "Mus musculus - House mouse",
    ),
    SpeciesRecord(
        ("human",),
        "homo",
        "9606",
        "Homo sapiens - Human",
    ),
    SpeciesRecord(
        ("brown rat", "rat", "norvegicus"),
        None,
        "10116",
        "Rattus norvegicus - Norway rat",
    ),
    SpeciesRecord(
        ("rattus rattus",),
        None,
        "10117",
        "Rattus rattus - Black rat",
    ),
    SpeciesRecord(
        ("mulatta", "rhesus"),
        None,
        "9544",
        "Macaca mulatta - Rhesus monkey",
    ),
    SpeciesRecord(
        ("jacchus",),
        None,
        "9483",
        "Callithrix jacchus - Common marmoset",
    ),
    SpeciesRecord(
        ("melanogaster", "fruit fly"),
        None,
        "7227",
        "Drosophila melanogaster - Fruit fly",
    ),
    SpeciesRecord(
        ("danio", "zebrafish", "zebra fish"),
        None,
        "7955",
        "Danio rerio - Zebra fish",
    ),
    SpeciesRecord(
        ("c. elegans", "caenorhabditis elegans"),
        "caenorhabditis",
        "6239",
        "Caenorhabditis elegans - Roundworm",
    ),
    SpeciesRecord(
        ("pig-tailed macaque", "pigtail monkey", "pigtail macaque"),
        None,
        "9545",
        "Macaca nemestrina - Pig-tailed macaque",
    ),
    SpeciesRecord(
        ("bonnet macaque", "bonnet monkey", "radiata"),
        None,
        "9548",
        "Macaca radiata - Bonnet macaque",
    ),
    SpeciesRecord(
        ("mongolian gerbil", "mongolian jird"),
        None,
        "10047",
        "Meriones unguiculatus - Mongolian gerbil",
    ),
    SpeciesRecord(
        ("common paper wasp",),
        None,
        "30207",
        "Polistes fuscatus - Common paper wasp",
    ),
    SpeciesRecord(
        ("ferret", "mustela furo"),
        None,
        "9669",
        "Mustela putorius furo - Domestic ferret",
    ),
]


@lru_cache(maxsize=None)  # type: ignore[arg-type]
@tenacity.retry(
    reraise=True,
    stop=tenacity.stop_after_attempt(3),
    wait=tenacity.wait_exponential(exp_base=1.25, multiplier=1.25),
)
def parse_purlobourl(
    url: str, lookup: tuple[str, ...] | None = None
) -> dict[str, str] | None:
    """Parse an Ontobee URL to return properties of a Class node

    :param url: Ontobee URL
    :param lookup: list of XML nodes to lookup
    :return: dictionary containing found nodes
    """

    if url.startswith(NCBITAXON_URI_TEMPLATE.format("")):
        rdf_content_url = f"https://ontobee.org/ontology/rdf/NCBITaxon?iri={url}"
        req = requests.get(rdf_content_url, allow_redirects=True, timeout=30)
    else:
        req = requests.get(url, allow_redirects=True, timeout=30)
    req.raise_for_status()
    doc = parseString(req.text)
    for elfound in doc.getElementsByTagName("Class"):
        about = elfound.attributes.getNamedItem("rdf:about")
        if about is not None and about.value == url:
            break
    else:
        return None
    values = {}
    if lookup is None:
        lookup = ("rdfs:label", "oboInOwl:hasExactSynonym")
    for key in lookup:
        elchild = elfound.getElementsByTagName(key)
        if elchild:
            elchild0 = elchild[0]
            node_value = elchild0.childNodes[0].nodeValue
            if node_value is not None:
                values[key] = node_value.capitalize()
    return values


def extract_species(metadata: dict) -> models.SpeciesType | None:
    value_orig = metadata.get("species", None)
    value_matches: list[tuple[str, str | None]] = []  # of (value_id, value)
    if value_orig is not None and value_orig != "":
        if m := re.fullmatch(
            r"https?://purl\.obolibrary\.org/obo/NCBITaxon_([0-9]+)/?",
            value_orig,
            flags=re.I,
        ):
            normed_value = NCBITAXON_URI_TEMPLATE.format(m[1])
            for record in species_map:
                if record.uri == normed_value:
                    value_matches.append((record.uri, record.name))
                    break
            else:
                value_id = value_orig
                lookup = ("rdfs:label", "oboInOwl:hasExactSynonym")
                try:
                    result: dict[str, str] | None = parse_purlobourl(
                        value_orig, lookup=lookup
                    )
                except ConnectionError:
                    value = None
                else:
                    value = None
                    if result is not None:
                        value = " - ".join(
                            [result[key] for key in lookup if key in result]
                        )
                # dandischema requires a name; fall back to the IRI itself
                value_matches.append((value_id, value or value_id))
        else:
            lower_value = value_orig.lower().strip()
            for record in species_map:
                if record.matches_name(lower_value):
                    value_matches.append((record.uri, record.name))
            # only if no matches -- try to match by common names within common names
            if not value_matches:
                for record in species_map:
                    if record.matches_common_name(lower_value):
                        value_matches.append((record.uri, record.name))

        value_matches = list(set(value_matches))  # unique values
        if not value_matches:
            raise ValueError(
                f"Cannot interpret species field: {value_orig}. Please "
                "contact help@dandiarchive.org to add your species. "
                "You can also put the entire url from NCBITaxon "
                "(http://www.ontobee.org/ontology/NCBITaxon) into "
                "your species field in your NWB file. For example: "
                "http://purl.obolibrary.org/obo/NCBITaxon_9606 is the "
                "url for the species Homo sapiens. Please note that "
                "this url is case sensitive."
            )
        elif len(value_matches) > 1:
            raise ValueError(
                f"Got multiple ({len(value_matches)}) species matched for "
                f"{value_orig}: {value_matches}.  Should not happen. "
                "Either you need to be more specific or our code needs "
                "fixing - contact help@dandiarchive.org."
            )
        value_id, value = value_matches[0]
        return models.SpeciesType(identifier=value_id, name=value)
    else:
        return None


def extract_assay_type(metadata: dict) -> list[models.AssayType] | None:
    if "assayType" in metadata:
        return [models.AssayType(identifier="assayType", name=metadata["assayType"])]
    else:
        return None


def extract_anatomy(metadata: dict) -> list[models.Anatomy] | None:
    # Anatomy is now populated via wasDerivedFrom BioSample.
    # This extractor is kept only as a fallback for the top-level "anatomy" field.
    if "anatomy" in metadata:
        return [models.Anatomy(identifier="anatomy", name=metadata["anatomy"])]
    else:
        return None


M = TypeVar("M", bound=models.DandiBaseModel)


def extract_model(modelcls: type[M], metadata: dict, **kwargs: Any) -> M:
    m = modelcls.model_construct()
    for field in modelcls.model_fields.keys():
        value = kwargs.get(field, extract_field(field, metadata))
        if value is not None:
            setattr(m, field, value)
    # I can't figure out why mypy doesn't like this line:
    return m  # type: ignore[return-value]


def extract_model_list(
    modelcls: type[M], id_field: str, id_source: str, **kwargs: Any
) -> Callable[[dict], list[M]]:
    def func(metadata: dict) -> list[M]:
        m = extract_model(
            modelcls, metadata, **{id_field: metadata.get(id_source)}, **kwargs
        )
        if all(v is None for k, v in m.model_dump().items() if k != "schemaKey"):
            return []
        else:
            return [m]

    return func


def extract_wasDerivedFrom(metadata: dict) -> list[models.BioSample] | None:
    derived_from: list[models.BioSample] | None = None
    # Track the deepest (tissue-level) BioSample in the chain.
    # The loop iterates tissue → slice → cell; each new sample wraps the
    # previous one via wasDerivedFrom, so the first sample created is the
    # deepest (tissue).  Anatomy is attached there because it describes the
    # physical origin of the sample.
    deepest: models.BioSample | None = None
    for field, sample_name in [
        ("tissue_sample_id", "tissuesample"),
        ("slice_id", "slice"),
        ("cell_id", "cell"),
    ]:
        if metadata.get(field) is not None:
            sample = models.BioSample(
                identifier=metadata[field],
                wasDerivedFrom=derived_from,
                sampleType=models.SampleType(name=sample_name),
            )
            derived_from = [sample]
            if deepest is None:
                deepest = sample

    # Compute anatomy from brain locations (mouse only)
    anatomy = _extract_brain_anatomy(metadata)
    if anatomy:
        if deepest is not None:
            deepest.anatomy = anatomy
        else:
            # No tissue/slice/cell IDs but we do have brain locations —
            # create a synthetic BioSample to carry the anatomy.  The
            # identifier is a fixed placeholder; it won't collide with
            # real NWB object IDs (which are UUIDs).
            derived_from = [
                models.BioSample(
                    identifier="brain-region-sample",
                    sampleType=models.SampleType(name="tissuesample"),
                    anatomy=anatomy,
                )
            ]

    return derived_from


_MOUSE_URI = NCBITAXON_URI_TEMPLATE.format("10090")


def _extract_brain_anatomy(metadata: dict) -> list[models.Anatomy]:
    """Extract brain anatomy from metadata, if the species is mouse."""
    if not (locations := metadata.get("brain_locations")):
        return []

    species = extract_species(metadata)
    if species is None or str(species.identifier) != _MOUSE_URI:
        return []

    return locations_to_ccf_mouse_anatomy(locations)


extract_wasAttributedTo = extract_model_list(
    models.Participant, "identifier", "subject_id", id=None
)


def extract_session(metadata: dict) -> list[models.Session] | None:
    probe_ids = metadata.get("probe_ids", [])
    if isinstance(probe_ids, str):
        probe_ids = [probe_ids]
    probes = [
        models.Equipment(identifier=f"probe:{val}", name="Ecephys Probe")
        for val in probe_ids
    ] or None
    session_id = None
    if metadata.get("session_id") is not None:
        session_id = str(metadata["session_id"])
    if (session_id or metadata.get("session_start_time") or probes) is None:
        return None
    return [
        models.Session(
            identifier=session_id,
            name=session_id or "Acquisition session",
            description=metadata.get("session_description"),
            startDate=metadata.get("session_start_time"),
            endDate=metadata.get("session_end_time"),
            used=probes,
        )
    ]


def extract_digest(metadata: dict) -> dict[models.DigestType, str] | None:
    if "digest" in metadata:
        return {models.DigestType[metadata["digest_type"]]: metadata["digest"]}
    else:
        return None


def extract_related_resource(metadata: dict) -> list[models.Resource] | None:
    pubs = metadata.get("related_publications")
    if not isinstance(pubs, (list, tuple)):
        return None
    related = []
    for v in pubs:
        if not isinstance(v, str):
            continue
        try:
            u = URL(v)
        except ValueError:
            continue
        if u.scheme not in ("http", "https") or u.host != "doi.org":
            continue
        related.append(
            models.Resource(
                identifier=v,
                relation=models.RelationType.IsDescribedBy,
            )
        )
    return related


FIELD_EXTRACTORS: dict[str, Callable[[dict], Any]] = {
    "wasDerivedFrom": extract_wasDerivedFrom,
    "wasAttributedTo": extract_wasAttributedTo,
    "wasGeneratedBy": extract_session,
    "age": extract_age,
    "sex": extract_sex,
    "strain": extract_strain,
    "cellLine": extract_cellLine,
    "assayType": extract_assay_type,
    "anatomy": extract_anatomy,
    "digest": extract_digest,
    "species": extract_species,
    "relatedResource": extract_related_resource,
}


def extract_field(field: str, metadata: dict) -> Any:
    if field in FIELD_EXTRACTORS:
        return FIELD_EXTRACTORS[field](metadata)
    else:
        return metadata.get(field)


class Neurodatum(TypedDict):
    module: str
    neurodata_type: str
    technique: str | None
    approach: str | None


neurodata_typemap: dict[str, Neurodatum] = {
    "ElectricalSeries": {
        "module": "ecephys",
        "neurodata_type": "ElectricalSeries",
        "technique": "multi electrode extracellular electrophysiology recording technique",
        "approach": "electrophysiological approach",
    },
    "SpikeEventSeries": {
        "module": "ecephys",
        "neurodata_type": "SpikeEventSeries",
        "technique": "spike sorting technique",
        "approach": "electrophysiological approach",
    },
    "FeatureExtraction": {
        "module": "ecephys",
        "neurodata_type": "FeatureExtraction",
        "technique": "spike sorting technique",
        "approach": "electrophysiological approach",
    },
    "LFP": {
        "module": "ecephys",
        "neurodata_type": "LFP",
        "technique": "signal filtering technique",
        "approach": "electrophysiological approach",
    },
    "EventWaveform": {
        "module": "ecephys",
        "neurodata_type": "EventWaveform",
        "technique": "spike sorting technique",
        "approach": "electrophysiological approach",
    },
    "EventDetection": {
        "module": "ecephys",
        "neurodata_type": "EventDetection",
        "technique": "spike sorting technique",
        "approach": "electrophysiological approach",
    },
    "ElectrodeGroup": {
        "module": "ecephys",
        "neurodata_type": "ElectrodeGroup",
        "technique": "surgical technique",
        "approach": "electrophysiological approach",
    },
    "PatchClampSeries": {
        "module": "icephys",
        "neurodata_type": "PatchClampSeries",
        "technique": "patch clamp technique",
        "approach": "electrophysiological approach",
    },
    "CurrentClampSeries": {
        "module": "icephys",
        "neurodata_type": "CurrentClampSeries",
        "technique": "current clamp technique",
        "approach": "electrophysiological approach",
    },
    "CurrentClampStimulusSeries": {
        "module": "icephys",
        "neurodata_type": "CurrentClampStimulusSeries",
        "technique": "current clamp technique",
        "approach": "electrophysiological approach",
    },
    "IZeroClampSeries": {
        "module": "icephys",
        "neurodata_type": "IZeroClampSeries",
        "technique": "current clamp technique",
        "approach": "electrophysiological approach",
    },
    "VoltageClampSeries": {
        "module": "icephys",
        "neurodata_type": "VoltageClampSeries",
        "technique": "voltage clamp technique",
        "approach": "electrophysiological approach",
    },
    "VoltageClampStimulusSeries": {
        "module": "icephys",
        "neurodata_type": "VoltageClampStimulusSeries",
        "technique": "voltage clamp technique",
        "approach": "electrophysiological approach",
    },
    "TwoPhotonSeries": {
        "module": "ophys",
        "neurodata_type": "TwoPhotonSeries",
        "technique": "two-photon microscopy technique",
        "approach": "microscopy approach; cell population imaging",
    },
    "OnePhotonSeries": {
        "module": "ophys",
        "neurodata_type": "OnePhotonSeries",
        "technique": "one-photon microscopy technique",
        "approach": "microscopy approach; cell population imaging",
    },
    "OpticalChannel": {
        "module": "ophys",
        "neurodata_type": "OpticalChannel",
        "technique": "surgical technique",
        "approach": "microscopy approach; cell population imaging",
    },
    "ImagingPlane": {
        "module": "ophys",
        "neurodata_type": "ImagingPlane",
        "technique": None,
        "approach": "microscopy approach; cell population imaging",
    },
    "PlaneSegmentation": {
        "module": "ophys",
        "neurodata_type": "PlaneSegmentation",
        "technique": None,
        "approach": "microscopy approach; cell population imaging",
    },
    "RoiResponseSeries": {
        "module": "ophys",
        "neurodata_type": "RoiResponseSeries",
        "technique": None,
        "approach": "microscopy approach; cell population imaging",
    },
    "Position": {
        "module": "behavior",
        "neurodata_type": "Position",
        "technique": "behavioral technique",
        "approach": "behavioral approach",
    },
    "SpatialSeries": {
        "module": "behavior",
        "neurodata_type": "SpatialSeries",
        "technique": "behavioral technique",
        "approach": "behavioral approach",
    },
    "BehavioralEpochs": {
        "module": "behavior",
        "neurodata_type": "BehavioralEpochs",
        "technique": "behavioral technique",
        "approach": "behavioral approach",
    },
    "BehavioralEvents": {
        "module": "behavior",
        "neurodata_type": "BehavioralEvents",
        "technique": "behavioral technique",
        "approach": "behavioral approach",
    },
    "BehavioralTimeSeries": {
        "module": "behavior",
        "neurodata_type": "BehavioralTimeSeries",
        "technique": "behavioral technique",
        "approach": "behavioral approach",
    },
    "PupilTracking": {
        "module": "behavior",
        "neurodata_type": "PupilTracking",
        "technique": "behavioral technique",
        "approach": "behavioral approach",
    },
    "EyeTracking": {
        "module": "behavior",
        "neurodata_type": "EyeTracking",
        "technique": "behavioral technique",
        "approach": "behavioral approach",
    },
    "CompassDirection": {
        "module": "behavior",
        "neurodata_type": "CompassDirection",
        "technique": "behavioral technique",
        "approach": "behavioral approach",
    },
    "ProcessingModule": {
        "module": "base",
        "neurodata_type": "ProcessingModule",
        "technique": "analytical technique",
        "approach": None,
    },
    "RGBImage": {
        "module": "image",
        "neurodata_type": "RGBImage",
        "technique": "photographic technique",
        "approach": None,
    },
    "DecompositionSeries": {
        "module": "misc",
        "neurodata_type": "DecompositionSeries",
        "technique": "fourier analysis technique",
        "approach": None,
    },
    "Units": {
        "module": "misc",
        "neurodata_type": "Units",
        "technique": "spike sorting technique",
        "approach": "electrophysiological approach",
    },
    "Spectrum": {
        "module": "ndx-spectrum",
        "neurodata_type": "Spectrum",
        "technique": "fourier analysis technique",
        "approach": None,
    },
    "OptogeneticStimulusSite": {
        "module": "ogen",
        "neurodata_type": "OptogeneticStimulusSite",
        "technique": "surgical technique",
        "approach": "optogenetic approach",
    },
    "OptogeneticSeries": {
        "module": "ogen",
        "neurodata_type": "OptogeneticSeries",
        "technique": "optogenetic stimulation technique",
        "approach": "optogenetic approach",
    },
    "PoseEstimationSeries": {
        "module": "motion",
        "neurodata_type": "PoseEstimationSeries",
        "technique": "pose estimation technique",
        "approach": "behavioral approach",
    },
    "PoseEstimation": {
        "module": "motion",
        "neurodata_type": "PoseEstimation",
        "technique": "pose estimation technique",
        "approach": "behavioral approach",
    },
    "PoseTraining": {
        "module": "motion",
        "neurodata_type": "PoseTraining",
        "technique": "pose estimation training technique",
        "approach": "behavioral approach",
    },
    # defined by both the deprecated ndx-photometry and ndx-fiber-photometry
    "FiberPhotometryResponseSeries": {
        "module": "fiberphotometry",
        "neurodata_type": "FiberPhotometryResponseSeries",
        "technique": "fiber photometry technique",
        "approach": "fiber photometry approach",
    },
    "FiberPhotometry": {
        "module": "fiberphotometry",
        "neurodata_type": "FiberPhotometry",
        "technique": None,
        "approach": "fiber photometry approach",
    },
    "CommandedVoltageSeries": {
        "module": "fiberphotometry",
        "neurodata_type": "CommandedVoltageSeries",
        "technique": "fiber photometry technique",
        "approach": "fiber photometry approach",
    },
    # defined by the deprecated ndx-photometry
    "FibersTable": {
        "module": "fiberphotometry",
        "neurodata_type": "FibersTable",
        "technique": "surgical technique",
        "approach": "fiber photometry approach",
    },
    "ExcitationSourcesTable": {
        "module": "fiberphotometry",
        "neurodata_type": "ExcitationSourcesTable",
        "technique": None,
        "approach": "fiber photometry approach",
    },
    "PhotodetectorsTable": {
        "module": "fiberphotometry",
        "neurodata_type": "PhotodetectorsTable",
        "technique": None,
        "approach": "fiber photometry approach",
    },
    "FluorophoresTable": {
        "module": "fiberphotometry",
        "neurodata_type": "FluorophoresTable",
        "technique": None,
        "approach": "fiber photometry approach",
    },
    "DeconvolvedFiberPhotometryResponseSeries": {
        "module": "fiberphotometry",
        "neurodata_type": "DeconvolvedFiberPhotometryResponseSeries",
        "technique": "fiber photometry technique",
        "approach": "fiber photometry approach",
    },
    "MultiCommandedVoltage": {
        "module": "fiberphotometry",
        "neurodata_type": "MultiCommandedVoltage",
        "technique": "fiber photometry technique",
        "approach": "fiber photometry approach",
    },
    # defined by ndx-fiber-photometry
    "FiberPhotometryTable": {
        "module": "fiberphotometry",
        "neurodata_type": "FiberPhotometryTable",
        "technique": "surgical technique",
        "approach": "fiber photometry approach",
    },
    "FiberPhotometryIndicators": {
        "module": "fiberphotometry",
        "neurodata_type": "FiberPhotometryIndicators",
        "technique": None,
        "approach": "fiber photometry approach",
    },
    "FiberPhotometryViruses": {
        "module": "fiberphotometry",
        "neurodata_type": "FiberPhotometryViruses",
        "technique": None,
        "approach": "fiber photometry approach",
    },
    "FiberPhotometryVirusInjections": {
        "module": "fiberphotometry",
        "neurodata_type": "FiberPhotometryVirusInjections",
        "technique": None,
        "approach": "fiber photometry approach",
    },
}


def process_ndtypes(metadata: models.BareAsset, nd_types: Iterable[str]) -> None:
    approach = set()
    technique = set()
    variables = set()
    for val in nd_types:
        val = val.split()[0]
        if val not in neurodata_typemap:
            continue
        if neurodata_typemap[val]["approach"]:
            approach.add(neurodata_typemap[val]["approach"])
        if neurodata_typemap[val]["technique"]:
            technique.add(neurodata_typemap[val]["technique"])
        variables.add(val)
    metadata.approach = [models.ApproachType(name=val) for val in approach]
    metadata.measurementTechnique = [
        models.MeasurementTechniqueType(name=val) for val in technique
    ]
    metadata.variableMeasured = [models.PropertyValue(value=val) for val in variables]


def get_generator(start_time: datetime, end_time: datetime) -> models.Activity:
    return models.Activity(
        id=uuid4().urn,
        name="Metadata generation",
        description="Metadata generated by DANDI cli",
        wasAssociatedWith=[
            models.Software(
                identifier="RRID:SCR_019009",
                name="DANDI Command Line Interface",
                version=__version__,
                url="https://github.com/dandi/dandi-cli",
                schemaKey="Software",
            )
        ],
        startDate=start_time,
        endDate=end_time,
    )
