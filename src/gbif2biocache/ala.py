"""What la-pipelines' own interpretation adds to GBIF's, and how it files it in the index.

la-pipelines interprets a record with GBIF's code and then with interpreters of its own
(`ALATemporalInterpreter`, `ALALocationInterpreter`, `ALATaxonomyInterpreter`), which add
checks and a few values. GBIF's Parquet has the first half. This module is the second: the
rules are read from those classes, and each function says which one.

It also knows which of GBIF's issues la-pipelines can raise at all. GBIF's interpretation is
newer and does more (institutions and collections of GRSciColl, the continent, its own
taxonomy); an issue from those steps would be in no index la-pipelines built.
"""

from __future__ import annotations

import functools
import json
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from importlib import resources

# -- GBIF's issues, by the record of la-pipelines they would be on ---------------------------

_LOCATION = (
    "COORDINATE_", "COUNTRY_", "DEPTH_", "ELEVATION_", "FOOTPRINT_", "GEODETIC_DATUM_",
    "PRESUMED_", "ZERO_COORDINATE", "GEOREFERENCED_DATE_",
)  # fmt: skip
_TEMPORAL = ("RECORDED_DATE_", "IDENTIFIED_DATE_", "MODIFIED_DATE_")
_BASIC = (
    "BASIS_OF_RECORD_", "INDIVIDUAL_COUNT_", "OCCURRENCE_STATUS_", "REFERENCES_URI_", "TYPE_STATUS_",
    "AGE_OR_STAGE_", "EON_OR_EONOTHEM_", "EPOCH_OR_SERIES_", "ERA_OR_ERATHEM_", "PERIOD_OR_SYSTEM_",
)  # fmt: skip
_MULTIMEDIA = ("MULTIMEDIA_",)
# GBIF's newer names for checks la-pipelines' version of the code does not have.
_NOT_IN_LA_PIPELINES = frozenset({"COORDINATE_PRECISION_UNCERTAINTY_MISMATCH"})


def group_of(issue: str) -> str | None:
    """The record of la-pipelines a GBIF issue belongs to ("location", "temporal", "basic",
    "multimedia"), or None for an issue of a step la-pipelines does not run."""
    if issue in _NOT_IN_LA_PIPELINES:
        return None
    for group, prefixes in (("location", _LOCATION), ("temporal", _TEMPORAL), ("basic", _BASIC), ("multimedia", _MULTIMEDIA)):
        if issue.startswith(prefixes):
            return group
    return None


def by_group(issues) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {"location": [], "temporal": [], "basic": [], "multimedia": []}
    for issue in issues or []:
        group = group_of(issue)
        if group and issue not in groups[group]:
            groups[group].append(issue)
    return groups


# -- reading the record as published ---------------------------------------------------------


def supplied(verb: dict, term: str) -> str | None:
    """A published value, or None when it is missing, blank or the text "null"."""
    value = verb.get(term)
    if value is None:
        return None
    text = str(value)
    if not text.strip() or text.strip().lower() == "null":
        return None
    return text


_UNITS = {
    "": 1.0, "m": 1.0, "metres": 1.0, "meters": 1.0, "km": 1000.0, "kilometres": 1000.0,
    "kilometers": 1000.0, "ft": 0.3048, "feet": 0.3048, "f": 0.3048, "in": 0.0254,
    "inch": 0.0254, "inches": 0.0254,
}  # fmt: skip
_UNIT = "(km|kilometres|kilometers|m|metres|meters|ft|feet|f|in|inch|inches)?"
_NUMBER = re.compile(rf"^(-?[0-9]+(?:\.[0-9]+)?){_UNIT}$")
_RANGE = re.compile(rf"(-?[0-9.]+){_UNIT}-([0-9.]+){_UNIT}")
_BOUND = re.compile(rf"[<>](-?[0-9.]+){_UNIT}")


def parse_distance(text: str) -> float:
    """Metres from a published distance, as la-pipelines' `DistanceParser`: a number with or
    without a unit, the upper end of a range, or the number after `<` or `>`. Raises
    ValueError for anything else."""
    normal = text.replace("[", "").replace(",", "").replace("]", "").lower().strip()
    found = _RANGE.search(normal)
    if found:
        number, unit = found.group(3), found.group(4)
    else:
        found = _BOUND.search(normal) or _NUMBER.match(normal)
        if not found:
            raise ValueError(f"not a distance: {text!r}")
        number, unit = found.group(1), found.group(2)
    return float(number) * _UNITS[unit or ""]


# -- ALATemporalInterpreter -------------------------------------------------------------------

_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
MIN_DATE = date(1600, 1, 1)


def _day(text) -> date | None:
    found = _ISO.match(str(text or "").strip())
    if not found:
        return None
    try:
        return date(*(int(part) for part in found.groups()))
    except ValueError:
        return None


# la-pipelines is told to read a date of numbers day first (`defaultDateFormat: DMYT,DMY`).
# GBIF is told no order, and leaves unread a date that can be read both ways ("08/04/2021").
# These are gbif-parsers' day-first forms with a year of four digits; the others (a year of
# two digits, "ddMMyyyy", backslashes, a time zone) are left as GBIF left them.
_DAY_FIRST = re.compile(
    r"^(\d{1,2})([/.\-\u2010\u2212])(\d{1,2})\2(\d{4})(?:[T ](\d{2})(?::?(\d{2})(?::?(\d{2})(?:\.(\d{1,3}))?)?)?)?$"
)
_ZERO_SECONDS = re.compile(r"(T\d\d:\d\d):00(\.0+)?$")


def java_date_text(text):
    """A date and time as Java writes it (`LocalDateTime.toString`): no seconds when they are
    zero. la-pipelines stores `modified`, `dateIdentified` and `georeferencedDate` like that."""
    return _ZERO_SECONDS.sub(r"\1", text) if isinstance(text, str) else text


def day_first(text) -> tuple[datetime, str] | None:
    """A date written day first ("8/4/2021", "08-04-2021 10:42:34"): its instant and the text
    la-pipelines stores for it (with "T" when it has a time), or None when it is not one."""
    text = str(text or "").strip()
    found = _DAY_FIRST.match(text)
    if not found:
        return None
    day, separator, month, year, hour, minute, second, fraction = found.groups()
    if hour is not None and separator == ".":
        return None  # the forms with dots have no time
    try:
        when = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0))
    except ValueError:
        return None
    if hour is None:
        return when, when.date().isoformat()
    written = when.isoformat(timespec="seconds")
    if fraction and int(fraction):
        written += "." + fraction.ljust(3, "0")
    return when, java_date_text(written)


_PARTIAL = re.compile(r"^(\d{4})(?:-(\d{1,2})(?:-(\d{1,2})(?:[T ].*)?)?)?$")


def _start(text) -> date | None:
    """The day a date starts, as la-pipelines takes it to compare two dates: `2012` is the
    1st of January of 2012 and `2021-02` the 1st of February, so a record of July 2012
    identified in "2012" was identified before it was collected. Reads a date written day
    first too ("13/11/2023")."""
    text = str(text or "").strip()
    found = _PARTIAL.match(text)
    if found:
        year, month, day = found.groups()
        try:
            return date(int(year), int(month or 1), int(day or 1))
        except ValueError:
            return None
    read = day_first(text)
    return read[0].date() if read else None


def temporal_checks(occ: dict, verb: dict) -> list[str]:
    """`checkRecordDateQuality`, `checkDateIdentified` and `checkGeoreferencedDate`."""
    issues = []
    if not any(str(verb.get(term) or "").strip() for term in ("year", "month", "day", "eventDate")):
        issues.append("MISSING_COLLECTION_DATE")
    year, month, day = occ.get("year"), occ.get("month"), occ.get("day")
    if day == 1:
        issues.append("FIRST_OF_MONTH")
    if month == 1 and day in (None, 1):
        issues.append("FIRST_OF_YEAR")
    if year is not None and year % 100 == 0 and day in (None, 1) and month in (None, 1):
        issues.append("FIRST_OF_CENTURY")
    event = _start(occ.get("eventDateGte"))
    if event is not None:
        identified = _start(occ.get("dateIdentified"))
        if identified is not None and event > identified:
            issues.append("ID_PRE_OCCURRENCE")
        georeferenced = _start(verb.get("georeferencedDate"))
        if georeferenced is not None and event < georeferenced:
            issues.append("GEOREFERENCE_POST_OCCURRENCE")
    return issues


def date_precision(interval) -> str:
    """`checkDatePrecision`, from the interval GBIF gives (`2004`, `2004-12-15`,
    `2020-06-30/2020-07-13`): how much of the date is known, and whether it is a range."""
    start, _, end = str(interval or "").strip().partition("/")
    if not start:
        return "NOT_SUPPLIED"
    if not end:
        return {4: "YEAR", 7: "MONTH"}.get(len(start), "DAY")
    if start[:10] == end[:10]:
        return {4: "YEAR", 7: "MONTH", 10: "DAY"}.get(len(end), "DAY_RANGE")
    if len(start) < 7 and len(end) < 7:
        return "YEAR_RANGE"
    if len(start) < 10 and len(end) < 10:
        return "MONTH_RANGE"
    return "DAY_RANGE"


# -- ALALocationInterpreter -------------------------------------------------------------------

MAX_UNCERTAINTY = 5_000_000.0  # la-pipelines: "5000 km seems safe"
_GEOREFERENCE_TERMS = {
    "georeferencedBy": "MISSING_GEOREFERENCEDBY",
    "georeferenceProtocol": "MISSING_GEOREFERENCEPROTOCOL",
    "georeferenceSources": "MISSING_GEOREFERENCESOURCES",
    "georeferenceVerificationStatus": "MISSING_GEOREFERENCEVERIFICATIONSTATUS",
}


def coordinate_uncertainty(verb: dict) -> tuple[float | None, list[str]]:
    """`interpretCoordinateUncertaintyInMeters`: the uncertainty in metres and its issues. A
    record without one gets its `coordinatePrecision` when that is over a metre, which is an
    uncertainty written in the wrong term."""
    issues = []
    metres = -1.0
    published = supplied(verb, "coordinateUncertaintyInMeters")
    if published is None:
        issues.append("COORDINATE_UNCERTAINTY_METERS_INVALID")
        precision = supplied(verb, "coordinatePrecision")
        if precision is not None:
            try:
                possible = parse_distance(precision)
            except ValueError:
                possible = -1.0
            if possible > 1:
                metres = possible
                issues.append("UNCERTAINTY_IN_PRECISION")
    else:
        try:
            metres = parse_distance(published)
        except ValueError:
            issues.append("COORDINATE_UNCERTAINTY_METERS_INVALID")
    if 0 < metres < MAX_UNCERTAINTY:
        return metres, issues
    if "COORDINATE_UNCERTAINTY_METERS_INVALID" not in issues:
        issues.append("COORDINATE_UNCERTAINTY_METERS_INVALID")
    return None, issues


_CONTINENTS = ("AFRICA", "ANTARCTICA", "ASIA", "EUROPE", "NORTH_AMERICA", "OCEANIA", "SOUTH_AMERICA")
_NOT_A_VALUE = frozenset(
    {"N/A", "N.A.", "N.A", "N / A", "#N/A", "[N/A]", "(N/A)", "N/K", "N.K.", "N.K", "N / K", "#N/K", "[N/K]", "(N/K)", "UNK.", "UNK"}
)  # fmt: skip


def _continent_key(text: str) -> str | None:
    """gbif-parsers' `EnumParser.normalize`: without accents, letters only, in capitals."""
    if text.upper() in _NOT_A_VALUE:
        return None
    plain = "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char))
    return "".join(char for char in plain if char.isalpha() or char in "♀♂").upper() or None


@functools.cache
def _continent_names() -> dict[str, str]:
    names = {}
    for continent in _CONTINENTS:
        names[_continent_key(continent)] = continent  # also the key of its title, "North America"
    text = resources.files("gbif2biocache.data").joinpath("continent-names.tsv").read_text(encoding="utf-8")
    for line in text.splitlines():
        name, _, continent = line.partition("\t")
        if continent.strip() in _CONTINENTS and _continent_key(name):
            names.setdefault(_continent_key(name), continent.strip())
    return names


# -- year, month and day, as the la-pipelines the node runs reads them --------------------


def _whole_number(text: str | None) -> int | None:
    """`DatePartsNormalizer`: "7.0" is 7, and anything Java's `Integer.valueOf` does not read
    is nothing."""
    if text is None:
        return None
    text = text.strip()
    if ".0" in text:
        try:
            if float(text) == int(float(text)):
                text = str(int(float(text)))
        except (ValueError, OverflowError):
            pass
    return int(text) if re.fullmatch(r"[+-]?[0-9]+", text) else None


def columns_read(year: str | None, month: str | None, day: str | None) -> bool | None:
    """Whether gbif-parsers 0.63 (la-pipelines 2.19) makes a date of the published `year`,
    `month` and `day`. It makes none without a year, with a day and no month, with a day 0,
    or with a day the month does not have (the 31st of November); GBIF now takes what it can
    of them (1982-10 from 1982, 10, 0). None when this cannot tell: a month by its name or
    out of 1-12 (production has the year of 1884, 18), a year outside 1000-9999."""
    y, m, d = _whole_number(year), _whole_number(month), _whole_number(day)
    if month is not None and month.strip() and m is None:
        return None
    if y is None or (m is None and d is not None):
        return False
    if y == 0 and m == 0 and d == 0:
        return False  # seen in production: 0, 0, 0 is no date and RECORDED_DATE_INVALID
    if not 1000 <= y <= 9999:
        return None
    if m is not None and not 1 <= m <= 12:
        return False if (m == 0 and d == 0) else None
    try:
        date(y, 1 if m is None else m, 1 if d is None else d)
    except ValueError:
        return False
    return True


_ISO_PLAIN = re.compile(r"^([0-9]{4})(?:-([0-9]{2})(?:-([0-9]{2}))?)?$")


def iso_plain(text: str | None) -> tuple[int, int | None, int | None] | None:
    """The year, month and day of a text that is `2001`, `2001-08` or `2001-08-01` and
    nothing else, and a date of the calendar: what any reader of dates reads the same."""
    found = _ISO_PLAIN.match((text or "").strip())
    if not found:
        return None
    y, m, d = (int(part) if part else None for part in found.groups())
    try:
        date(y, 1 if m is None else m, 1 if d is None else d)  # a 00 is not a missing part
    except ValueError:
        return None
    return (y, m, d) if y >= 1000 else None


def day_of_year_is_a_date(verb: dict) -> bool:
    """A `startDayOfYear` or `endDayOfYear` that is not a number ("2015-09-01"). GBIF reads
    the two terms and gives RECORDED_DATE_INVALID for it; la-pipelines 2 reads neither."""
    published = [supplied(verb, term) for term in ("startDayOfYear", "endDayOfYear")]
    return any(value is not None and _whole_number(value) is None for value in published)


def plain_dates(text: str | None) -> bool:
    """A text that is one plain date or a range of two ("2017-09-05/2017-09-09")."""
    parts = (text or "").strip().split("/")
    return len(parts) <= 2 and all(iso_plain(part) for part in parts)


# -- sex and typeStatus, as the la-pipelines the node runs reads them ----------------------
#
# la-pipelines 2.19 reads both with gbif-parsers 0.63 (`SexParser`, `TypeStatusParser`), not
# with GBIF's vocabularies as GBIF and la-pipelines 3 do. It reads less of one (a type
# status of "P" is nothing there) and more of the other (", Macho" and "♂" are MALE).

_SEXES = ("NONE", "MALE", "FEMALE", "HERMAPHRODITE")  # gbif-api's `Sex`, as that version has it
_TYPE_STATUSES = frozenset(
    """TYPE TYPE_SPECIES TYPE_GENUS ALLOLECTOTYPE ALLONEOTYPE ALLOTYPE COTYPE EPITYPE EXEPITYPE EXHOLOTYPE EXISOTYPE
    EXLECTOTYPE EXNEOTYPE EXPARATYPE EXSYNTYPE EXTYPE HAPANTOTYPE HOLOTYPE HYPOTYPE ICONOTYPE ISOLECTOTYPE ISONEOTYPE
    ISOPARATYPE ISOSYNTYPE ISOTYPE LECTOTYPE NEOTYPE NOTATYPE ORIGINALMATERIAL PARALECTOTYPE PARANEOTYPE PARATYPE
    PLASTOHOLOTYPE PLASTOISOTYPE PLASTOLECTOTYPE PLASTONEOTYPE PLASTOPARATYPE PLASTOSYNTYPE PLASTOTYPE PLESIOTYPE
    SECONDARYTYPE SUPPLEMENTARYTYPE SYNTYPE TOPOTYPE""".split()
)  # gbif-api's `TypeStatus`, likewise
_OF_A_NAME = re.compile(r"^(.+) (OF|FOR)")  # TypeStatusParser.NAME_SEPARATOR: "HOLOTYPE OF Aus bus"


def _type_status_key(text: str) -> str:
    """`TypeStatusParser.normalize`: capitals, up to " OF" or " FOR", letters only."""
    text = text.upper().strip()
    found = _OF_A_NAME.search(text)
    if found:
        text = found.group(1)
    plain = "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char))
    return "".join(char for char in plain if char.isalpha())


def _dictionary(file: str, values, key) -> dict[str, str]:
    """A parser's names: the values themselves, then its file, a later line over an earlier."""
    names = {key(value): value for value in values}
    for line in resources.files("gbif2biocache.data").joinpath(file).read_text(encoding="utf-8").splitlines():
        name, _, value = line.partition("\t")
        if value.strip() in values and key(name):
            names[key(name)] = value.strip()
    return names


@functools.cache
def _sex_names() -> dict[str, str]:
    return _dictionary("sex-names.tsv", _SEXES, _continent_key)


@functools.cache
def _type_status_names() -> dict[str, str]:
    return _dictionary("type-status-names.tsv", _TYPE_STATUSES, _type_status_key)


def sex(published: str | None) -> str | None:
    """`SexParser` on the published `sex`: MALE, FEMALE, HERMAPHRODITE, NONE, or nothing."""
    if published is None:
        return None
    return _sex_names().get(_continent_key(published) or "")


def type_status(published: str | None) -> tuple[list[str], bool]:
    """`TypeStatusParser` on each value of the published `typeStatus` (`a | b`): the ones
    it reads, and whether one was not read (TYPE_STATUS_INVALID). The values are taken as a
    Java `HashSet` gives them back, which is the order la-pipelines writes them in."""
    if not published:
        return [], False
    from .images import hash_set_order

    read: list[str] = []
    invalid = False
    for value in hash_set_order([part.strip() for part in published.split("|") if part.strip()]):
        found = _type_status_names().get(_type_status_key(value))
        if found is None:
            invalid = True
        elif found not in read:
            read.append(found)
    return read, invalid


@functools.cache
def _country_continents() -> dict[str, tuple[str, ...]]:
    """The continents each country is in, by its two-letter code (gbif/pipelines'
    `CountryContinentMaps`)."""
    codes = json.loads(resources.files("gbif2biocache.data").joinpath("country-codes.json").read_text(encoding="utf-8"))
    by_iso3 = {entry["iso3"]: code for code, entry in codes.items() if entry.get("iso3")}
    found: dict[str, list[str]] = {}
    text = resources.files("gbif2biocache.data").joinpath("country-continents.txt").read_text(encoding="utf-8")
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        iso3, _, continent = line.partition(",")
        code = by_iso3.get(iso3.strip().upper())
        if code:
            found.setdefault(code, []).append(continent.strip().upper())
    return {code: tuple(continents) for code, continents in found.items()}


def continent(published: str | None, has_point: bool, country_code: str | None) -> tuple[str | None, list[str]]:
    """`ContinentParser.parseContinent` as la-pipelines runs it: the continent and its issues.

    la-pipelines gives it the portal's own layers, which name no continent, so every point is
    "in the ocean" to it: a record with coordinates has no continent, and the one it was
    published with is a mismatch. Without coordinates the continent is the published one, or
    the one of a country that is in one continent only."""
    issues = []
    parsed = None
    if published is not None:
        parsed = _continent_names().get(_continent_key(published) or "")
        if parsed is None:
            issues.append("CONTINENT_INVALID")
    of_country = _country_continents().get(country_code or "", ())
    if country_code and parsed and parsed not in of_country:
        issues.append("CONTINENT_COUNTRY_MISMATCH")
    if has_point:
        if parsed:
            issues.append("CONTINENT_COORDINATE_MISMATCH")
        return None, sorted(issues)
    if country_code and parsed is None:
        if len(of_country) == 1:
            return of_country[0], sorted([*issues, "CONTINENT_DERIVED_FROM_COUNTRY"])
        return None, []  # the parse that failed is given back, and its issue is not recorded
    if country_code and parsed not in of_country:
        return parsed, sorted(issues)
    return parsed, []  # likewise: only what the parse itself said, which is nothing


def location_checks(occ: dict, verb: dict, today: date | None = None) -> list[str]:
    """The checks of `CoordinatesParser`, `interpretGeoreferencedDate` and
    `interpretGeoreferenceTerms`. Those that need the portal's own layers (the state a point
    is in, the centre of a country) are not here."""
    issues = []
    if occ.get("decimalLatitude") is None or occ.get("decimalLongitude") is None:
        issues.append("LOCATION_NOT_SUPPLIED")
    elif not str(verb.get("geodeticDatum") or ""):
        issues.append("MISSING_GEODETICDATUM")
    published = str(verb.get("georeferencedDate") or "")
    if not published:
        issues.append("MISSING_GEOREFERENCE_DATE")
    else:
        georeferenced = _day(published)
        latest = (today or datetime.now().date()) + timedelta(days=1)
        if georeferenced is not None and not (MIN_DATE <= georeferenced <= latest):
            issues.append("GEOREFERENCED_DATE_UNLIKELY")
    issues += [issue for term, issue in _GEOREFERENCE_TERMS.items() if supplied(verb, term) is None]
    return issues


# -- ALATaxonomyInterpreter -------------------------------------------------------------------

# Issues the names service reports with a match, and la-pipelines' name for each.
MATCH_ISSUES = {
    "affinitySpecies": "TAXON_AFFINITY_SPECIES",
    "associatedNameExcluded": "TAXON_EXCLUDED_ASSOCIATED",
    "conferSpecies": "TAXON_CONFER_SPECIES",
    "excludedSpecies": "TAXON_EXCLUDED",
    "genericError": "TAXON_ERROR",
    "hintMismatch": "TAXON_SCOPE_MISMATCH",
    "homonym": "TAXON_HOMONYM",
    "indeterminateSpecies": "TAXON_INDETERMINATE_SPECIES",
    "matchedToMisappliedName": "TAXON_MISAPPLIED_MATCHED",
    "misappliedName": "TAXON_MISAPPLIED",
    "noMatch": "TAXON_MATCH_NONE",
    "parentChildSynonym": "TAXON_PARENT_CHILD_SYNONYM",
    "questionSpecies": "TAXON_QUESTION_SPECIES",
    "speciesPlural": "TAXON_SPECIES_PLURAL",
}
_NOT_A_NAME = frozenset({"NO_NAME", "INFORMAL", "PLACEHOLDER"})


def taxon_checks(verb: dict, matched: dict | None, match_issues, kingdom_known: bool | None = None) -> list[str]:
    """`alaSourceQualityChecks`, the issues of the match and `alaResultQualityChecks`.

    `verb` already has the data resource's default values. `match_issues` are the ones the
    names service sent; `kingdom_known` is its answer about the published kingdom."""
    issues = []
    if verb.get("taxonRank") is None:
        issues.append("MISSING_TAXONRANK")
    if verb.get("scientificName") is None and verb.get("vernacularName") is None:
        issues.append("NAME_NOT_SUPPLIED")
    if verb.get("kingdom") is not None and kingdom_known is False:
        issues.append("UNKNOWN_KINGDOM")
    if matched is None:
        issues.append("TAXON_MATCH_NONE")
    for issue in match_issues or []:
        if issue == "noIssue":
            continue
        issues.append(MATCH_ISSUES.get(issue, "TAXON_ERROR"))
    if matched is not None:
        if matched.get("matchType") == "fuzzyMatch":
            issues.append("TAXON_MATCH_FUZZY")
        if matched.get("matchType") == "higherMatch":
            issues.append("TAXON_MATCH_HIGHERRANK")
        if matched.get("nameType") in _NOT_A_NAME:
            issues.append("INVALID_SCIENTIFIC_NAME")
    return list(dict.fromkeys(issues))


# -- values ---------------------------------------------------------------------------------

# GBIF's vocabulary for occurrenceStatus, in the two words la-pipelines indexes.
def first_of_year(year: int, zone) -> datetime:
    """The first instant of a year as la-pipelines writes `occurrenceYear`: with Java's old
    date classes, which know no local mean time. For a year before the zone's clocks were
    set to a standard (1901 in Madrid) they give the zone's standard time of today, where
    the newer classes, which read `eventDate`, give the mean time of the place."""
    if zone is None:
        return datetime(year, 1, 1, tzinfo=timezone.utc)
    moment = datetime(year, 1, 1, tzinfo=zone)
    if moment.tzname() == "LMT":
        today = datetime.now(zone)
        moment = moment.replace(tzinfo=timezone(today.utcoffset() - (today.dst() or timedelta(0))))
    return moment


def vocabulary_terms(occ: dict, verb: dict | None = None, sex_reading: str = "la-pipelines", type_reading: str = "la-pipelines") -> dict:
    """Terms of a GBIF vocabulary, as the portal's index holds them.

    `sex` and `typeStatus` are read from the published record with the parsers of the
    la-pipelines the node runs (see `sex` and `type_status`), unless GBIF's reading is asked
    for, or there is no published record at hand (`verb`). They are there in capitals (TYPE,
    MALE). GBIF also finds `sex` and `lifeStage` in other terms (a "larva" in
    `dynamicProperties`); la-pipelines reads them from the term of that name alone, so
    GBIF's reading is kept only when the term was published.

    `lifeStage` is the whole concept as text, `{"concept": "Adult", "lineage": ["Adult"]}`:
    la-pipelines copies the record's fields it has no rule for as text, and that is the text
    of a concept. It is what the portal's facet shows today, so it is kept;
    `establishmentMeans` and `degreeOfEstablishment` have a rule there and are the concept
    alone.

    `type_status_invalid` says, with la-pipelines' reading, whether TYPE_STATUS_INVALID is
    the record's; None leaves GBIF's own issue."""
    terms: dict = {}

    def published(term: str) -> bool:
        return verb is None or bool(str(verb.get(term) or "").strip())

    if verb is not None and type_reading == "la-pipelines":
        read, terms["type_status_invalid"] = type_status(verb.get("typeStatus"))
        if read:
            terms["typeStatus"] = read
    else:
        types = occ.get("typeStatus")
        if types:
            terms["typeStatus"] = [str(item).upper() for item in (types if isinstance(types, list) else [types])]
    if verb is not None and sex_reading == "la-pipelines":
        read_sex = sex(supplied(verb, "sex"))
        if read_sex:
            terms["sex"] = read_sex
    elif occ.get("sex") and published("sex"):
        terms["sex"] = str(occ["sex"]).upper()
    stage = occ.get("lifeStage")
    if stage and published("lifeStage"):
        terms["lifeStage"] = json.dumps({"concept": stage, "lineage": occ.get("lifeStageLineage") or [stage]}, ensure_ascii=False)
    return terms


OCCURRENCE_STATUS = {"DETECTED": "PRESENT", "NOT_DETECTED": "ABSENT", "PRESENT": "PRESENT", "ABSENT": "ABSENT"}
