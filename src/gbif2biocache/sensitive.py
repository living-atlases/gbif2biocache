"""Sensitive species: what the portal's sensitive data service says to hide of a record.

la-pipelines asks ala-sensitive-data-service about every record, with the same three calls
this module makes:

- `GET api/generalisations`: the portal's rules, in order (generalise the coordinates, clear
  the locality, add a note, raise the uncertainty…);
- `POST api/isSensitive` with the record's name and taxon: whether the species is in a
  sensitive list at all. One call per taxon;
- `POST api/report`, for the records of those species only, with the data resource, country
  and province: the instances that apply (which list, which zone, to how many metres).

The rules are then applied here, as la-pipelines applies them on its own machines with the
classes of the service's client (`au.org.ala.sds.generalise`, `GeneralisationRule`,
`SensitiveDataInterpreter`), which this ports line by line: the result has to be the same
text, down to the rounding.

A service that does not answer stops the conversion: a record whose species could not be
checked must not be indexed as if it were not sensitive.
"""

from __future__ import annotations

import json
import math
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal

from . import net
from .mapping import java_double

TIMEOUT = 60

DEGREE_TO_METRES = 111132.9  # GeneralisationRule.DEGREE_TO_METRES
UNALTERED = 0.000001  # SensitiveDataInterpreter.UNALTERED: a point that did not move
WITHHOLD_METRES = 1_000_000

LATITUDE, LONGITUDE = "decimalLatitude", "decimalLongitude"
DATA_GENERALIZATIONS, INFORMATION_WITHHELD = "dataGeneralizations", "informationWithheld"
IN_METRES, TO_APPLY_IN_METRES = "generalisationInMetres", "generalisationToApplyInMetres"

_GENERALISATION = re.compile(r"\s*(\d+)\s*(m|km)\s*", re.ASCII)
_JAVA_INT = re.compile(r"[+-]?\d+", re.ASCII)
_JAVA_DOUBLE = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?[dDfF]?", re.ASCII)
_JAVA_BLANK = "".join(map(chr, range(33)))  # what String.trim() removes
_INT_MIN, _INT_MAX = -(2**31), 2**31 - 1

_SKIP = object()  # a rule that leaves the field as it is


class SensitiveDataError(Exception):
    pass


def simple(term: str) -> str:
    """`dwc:locality` or `http://unknown.org/bbox` as the plain name of the term."""
    return re.split(r"[/:#]", term)[-1]


def java_round(value: float) -> int:
    """Java's Math.round: halves go up, also below zero."""
    return math.floor(value + 0.5)


def parse_double(text) -> float | None:
    """A number as Double.parseDouble reads it, or None."""
    if text is None:
        return None
    stripped = str(text).strip(_JAVA_BLANK)
    if not _JAVA_DOUBLE.fullmatch(stripped):
        return None
    return float(stripped.rstrip("dDfF"))


def parse_int(text: str) -> int | None:
    """A number as Integer.parseInt reads it, or None: `500` yes, `500.0` and ` 500` no."""
    if not _JAVA_INT.fullmatch(text):
        return None
    value = int(text)
    return value if _INT_MIN <= value <= _INT_MAX else None


def message_format(pattern: str, arguments: list) -> str:
    """Java's MessageFormat, for text arguments: `{0}` is the first one, a quote starts
    text taken as it is, two quotes are one."""
    out: list[str] = []
    quoted = False
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "'":
            if pattern[index + 1 : index + 2] == "'":
                out.append("'")
                index += 2
                continue
            quoted = not quoted
        elif char == "{" and not quoted:
            end = pattern.find("}", index)
            number = pattern[index + 1 : end].split(",")[0].strip() if end > 0 else ""
            if not number.isdigit():
                raise SensitiveDataError(f"cannot read the message of a generalisation: {pattern!r}")
            position = int(number)
            value = arguments[position] if position < len(arguments) else "{" + number + "}"
            out.append("null" if value is None else str(value))
            index = end
        else:
            out.append(char)
        index += 1
    return "".join(out)


class Rule:
    """`10km`, `1km`, `100m` or `WITHHOLD`: how far the coordinates are generalised
    (GeneralisationRule)."""

    def __init__(self, text: str):
        self.text = text
        self.withhold = text.upper() == "WITHHOLD"
        if self.withhold:
            self.metres = WITHHOLD_METRES
        else:
            match = _GENERALISATION.fullmatch(text)
            if not match:
                raise SensitiveDataError(f"the service gave a generalisation that cannot be read: {text!r}")
            self.metres = int(match.group(1)) * (1000 if match.group(2) == "km" else 1)
        if self.metres <= 1000:
            self.precision, self.decimals = 0.01, 2
        elif self.metres <= 10000:
            self.precision, self.decimals = 0.1, 1
        else:
            self.precision, self.decimals = 1, 0

    def latitude(self, latitude: float, longitude: float) -> float:
        latitude = java_round(latitude * DEGREE_TO_METRES / self.metres) * self.metres / DEGREE_TO_METRES
        return java_round(latitude / self.precision) * self.precision

    def longitude(self, latitude: float, longitude: float) -> float:
        if -89.9 <= latitude <= 89.9:
            conversion = DEGREE_TO_METRES * math.cos(latitude * math.pi / 180.0)
            longitude = java_round(longitude * conversion / self.metres) * self.metres / conversion
        return java_round(longitude / self.precision) * self.precision

    def format(self, value: float) -> str:
        """As DecimalFormat("0.0") writes it: always that many decimals."""
        return format(Decimal(value).quantize(Decimal(1).scaleb(-self.decimals), rounding=ROUND_HALF_EVEN), "f")


@dataclass
class Instance:
    """One list that makes the taxon sensitive in a zone (SensitivityInstance)."""

    authority: str | None = None
    category: str | None = None
    zone: str | None = None
    reason: str | None = None
    remarks: str | None = None
    rule: Rule | None = None

    @classmethod
    def from_json(cls, found: dict) -> Instance:
        generalisation = (found.get("generalisation") or {}).get("generalisation")
        return cls(
            authority=found.get("authority"),
            category=(found.get("category") or {}).get("value"),
            zone=(found.get("zone") or {}).get("name"),
            reason=found.get("reason"),
            remarks=found.get("remarks"),
            rule=Rule(generalisation) if generalisation is not None else None,
        )

    @property
    def withhold(self) -> bool:
        return self.rule is not None and self.rule.withhold

    def latitude(self, latitude: float, longitude: float) -> float:
        return latitude if self.rule is None else self.rule.latitude(latitude, longitude)

    def longitude(self, latitude: float, longitude: float) -> float:
        # without a rule the service's client returns the latitude here; so does this
        return latitude if self.rule is None else self.rule.longitude(latitude, longitude)

    def format(self, value: float) -> str:
        return java_double(value) if self.rule is None else self.rule.format(value)


@dataclass
class Outcome:
    """What la-pipelines keeps of a sensitive record (ALASensitivityRecord). `original` has
    the values before, `altered` the values after: None is a value taken away."""

    sensitive: str | None = None  # "generalised", "alreadyGeneralised"; None: not sensitive
    original: dict = field(default_factory=dict)
    altered: dict = field(default_factory=dict)
    issues: list = field(default_factory=list)

    @property
    def data_generalizations(self) -> str | None:
        return _present(self.altered, DATA_GENERALIZATIONS)

    @property
    def information_withheld(self) -> str | None:
        return _present(self.altered, INFORMATION_WITHHELD)

    @property
    def generalisation_in_metres(self) -> str | None:
        return _present(self.altered, IN_METRES)


def _present(values: dict, term: str) -> str | None:
    """A value that is there and not empty (FieldAccessor.get)."""
    value = values.get(term)
    return None if value is None or value == "" else value


def _fields(rule: dict) -> list[str]:
    if rule.get("action") == "latLong":
        return [simple(rule["latitudeField"]), simple(rule["longitudeField"])]
    return [simple(rule["field"])]


def _lat_long(rule: dict, supplied: dict, original: dict, updated: dict, instance: Instance) -> None:
    lat_term, lng_term = _fields(rule)
    has_lat, has_lng = lat_term in updated, lng_term in updated
    if has_lat and has_lng:
        return
    lat_text, lng_text = _present(supplied, lat_term), _present(supplied, lng_term)
    if instance.withhold:
        original[lat_term], updated[lat_term] = lat_text, None
        original[lng_term], updated[lng_term] = lng_text, None
        return
    lat, lng = parse_double(lat_text), parse_double(lng_text)
    if not has_lat:
        moved = None if lat is None else instance.latitude(lat, 0.0 if lng is None else lng)
        original[lat_term], updated[lat_term] = lat_text, None if moved is None else instance.format(moved)
    if not has_lng:
        moved = None if lng is None else instance.longitude(0.0 if lat is None else lat, lng)
        original[lng_term], updated[lng_term] = lng_text, None if moved is None else instance.format(moved)


def _message(rule: dict, supplied: str | None, instance: Instance):
    trigger = rule.get("trigger") or "ANY"
    withheld = instance.rule is not None and instance.rule.withhold
    if trigger == "GENERALISE" and (instance.rule is None or withheld):
        return _SKIP
    if trigger == "WITHHOLD" and (instance.rule is None or not withheld):
        return _SKIP
    text = message_format(
        rule.get("message") or "",
        [
            instance.authority,
            instance.category or "",
            instance.zone or "",
            instance.rule.text if instance.rule is not None else "",
            instance.reason,
            instance.remarks,
        ],
    )
    if rule.get("append", True) and supplied is not None:
        text = f"{supplied} {text}"
    return text.strip(_JAVA_BLANK) or None


def _add(rule: dict, supplied: str | None, instance: Instance):
    value = 0
    if supplied is not None:
        parsed = parse_int(supplied)
        if parsed is not None:
            value = parsed
        elif rule.get("retainUnparsable", True):
            return _SKIP
    if rule.get("useSensitivity", True) and instance.rule is not None:
        value += instance.rule.metres
    return str(value + int(rule.get("add") or 0))


_SINGLE = {
    "clear": lambda rule, supplied, instance: None,
    "retain": lambda rule, supplied, instance: _SKIP,
    "message": _message,
    "add": _add,
}
_WORKS_ON_NOTHING = {"message", "add"}  # rules that also apply to a field without a value
ACTIONS = frozenset({"latLong", *_SINGLE})


def apply(rules: list[dict], supplied: dict, instances: list[Instance]) -> tuple[dict, dict]:
    """The values before and after the rules. Every rule goes through every instance, and
    the first instance that changes a field is the one that counts for it."""
    original: dict = {}
    updated: dict = {}
    for rule in rules:
        action = rule.get("action")
        for instance in instances:
            if action == "latLong":
                _lat_long(rule, supplied, original, updated, instance)
                continue
            term = simple(rule["field"])
            if term in updated:
                continue
            value = _present(supplied, term)
            if value is None and action not in _WORKS_ON_NOTHING:
                continue
            result = _SINGLE[action](rule, value, instance)
            if result is not _SKIP:
                original[term], updated[term] = value, result
    return original, updated


def _http_json(url: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", "Accept": "application/json"})
    return json.loads(net.read(request, TIMEOUT).decode("utf-8"))  # all three calls only read


class SensitiveData:
    """The portal's sensitive data service. `answers` (taxonomy.Answers) keeps what it said
    between runs; delete that file when the portal's sensitive lists change, because an old
    answer can say a species is not sensitive when it now is."""

    def __init__(self, base_url: str, http_json=_http_json, answers=None):
        self.base = base_url.rstrip("/")
        self.http_json = http_json
        self.answers = answers
        self._rules: list[dict] | None = None
        self._species: dict[tuple, bool] = {}
        self._reports: dict[str, dict] = {}
        self.requests = 0

    def _ask(self, path: str, body: dict | None = None, kept: bool = True):
        url = f"{self.base}/{path}"
        question = url if body is None else f"{url}\n{json.dumps(body, sort_keys=True, ensure_ascii=False)}"
        if kept and self.answers is not None:
            known, answer = self.answers.get(question)
            if known:
                return answer
        self.requests += 1
        try:
            answer = self.http_json(url, body)
        except (OSError, ValueError) as error:  # URLError and HTTPError are OSError
            raise SensitiveDataError(f"the sensitive data service did not answer ({url}): {error}") from error
        if kept and self.answers is not None:
            self.answers.put(question, answer)
        return answer

    def rules(self) -> list[dict]:
        """The portal's generalisations, in the order they are applied. Asked once a run,
        and never taken from the file of kept answers: they are the portal's settings."""
        if self._rules is None:
            rules = self._ask("api/generalisations", kept=False)
            if not isinstance(rules, list) or not rules:
                raise SensitiveDataError(f"{self.base}/api/generalisations gave no rules")
            for rule in rules:
                if not isinstance(rule, dict) or rule.get("action") not in ACTIONS:
                    raise SensitiveDataError(f"a rule of {self.base} this cannot apply: {rule!r}")
            self._rules = rules
        return self._rules

    def fields(self) -> list[str]:
        """The terms the rules read or change."""
        return list(dict.fromkeys(term for rule in self.rules() for term in _fields(rule)))

    def is_sensitive(self, scientific_name: str | None, taxon_id: str | None) -> bool:
        """Whether the species is in a sensitive list at all, wherever the record is."""
        key = (scientific_name, taxon_id)
        if key not in self._species:
            answer = self._ask("api/isSensitive", {"scientificName": scientific_name, "taxonId": taxon_id})
            if not isinstance(answer, bool):
                raise SensitiveDataError(f"{self.base}/api/isSensitive gave {answer!r} for {scientific_name!r}")
            self._species[key] = answer
        return self._species[key]

    def report(self, scientific_name, taxon_id, data_resource, state_province, country) -> dict:
        query = {
            "scientificName": scientific_name, "taxonId": taxon_id, "dataResourceUid": data_resource,
            "stateProvince": state_province, "country": country,
        }  # fmt: skip
        query = {name: value for name, value in query.items() if value is not None}
        key = json.dumps(query, sort_keys=True, ensure_ascii=False)
        if key not in self._reports:
            answer = self._ask("api/report", query)
            if not isinstance(answer, dict) or not isinstance(answer.get("sensitive"), bool):
                raise SensitiveDataError(f"{self.base}/api/report gave {answer!r} for {scientific_name!r}")
            self._reports[key] = answer
        return self._reports[key]

    def generalise(self, data_resource: str | None, supplied: dict, already_noted: bool) -> Outcome:
        """What to change in a record of a species `is_sensitive` said yes to.

        `supplied` has the record's values by term, as text; `already_noted` says the record
        was published with a note of its own in dataGeneralizations or informationWithheld."""
        report = self.report(
            supplied.get("scientificName"), supplied.get("taxonConceptID"), data_resource,
            supplied.get("stateProvince"), supplied.get("country"),
        )  # fmt: skip
        outcome = Outcome()
        if not report.get("valid"):
            outcome.issues.append("SENSITIVITY_REPORT_INVALID")
        if not report.get("loadable"):
            outcome.issues.append("SENSITIVITY_REPORT_NOT_LOADABLE")
        if not report["sensitive"]:
            return outcome
        try:
            found = report["report"]["taxon"]["instances"] or []
            instances = [Instance.from_json(instance) for instance in found]
        except (KeyError, TypeError, AttributeError) as error:
            raise SensitiveDataError(f"{self.base}/api/report: a sensitive report without instances: {report!r}") from error
        outcome.original, outcome.altered = apply(self.rules(), supplied, instances)

        already = already_noted
        note = outcome.data_generalizations
        if note is not None:
            already = already or "already generalised" in note or "already generalized" in note
        before = parse_double(_present(outcome.original, LATITUDE)), parse_double(_present(outcome.original, LONGITUDE))
        after = parse_double(_present(outcome.altered, LATITUDE)), parse_double(_present(outcome.altered, LONGITUDE))
        if None not in before and None not in after:
            if abs(before[0] - after[0]) < UNALTERED and abs(before[1] - after[1]) < UNALTERED:
                already = True
        outcome.sensitive = "alreadyGeneralised" if already else "generalised"
        return outcome
