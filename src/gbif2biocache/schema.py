"""The target: the biocache Solr schema.

Every field a document carries is checked against this schema before it is sent, so a
document Solr would refuse is caught here, with the name of the field, and not as an HTTP 400
in the middle of a load.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from importlib import resources
from pathlib import Path
from xml.etree import ElementTree

# The schema la-docker-compose pins for biocache-service 3.8.1 and la-pipelines 3.2.22:
# AtlasOfLivingAustralia/pipelines@ede867d7, livingatlas/solr/conf/managed-schema.
PINNED_SCHEMA_SHA256 = "251d68de329ed9c29c01f111f60034081d662c4b70e70d48451930b590eba2a6"

# Solr refuses a string term longer than this many bytes; la-pipelines drops the value too.
MAX_STRING_BYTES = 32765

_KINDS = {
    "string": "str",
    "int": "int",
    "long": "int",
    "double": "float",
    "float": "float",
    "boolean": "bool",
    "date": "date",
}


@dataclass(frozen=True)
class Field:
    name: str
    type: str
    multi: bool

    @property
    def kind(self) -> str:
        """How values are coerced: str, int, float, bool or date. Text types are str."""
        return _KINDS.get(self.type, "str")


class SolrSchema:
    def __init__(self, fields: dict[str, Field], dynamic: list[Field], copy_dests: set[str]):
        self.fields = fields
        self.dynamic = dynamic
        self.copy_dests = copy_dests
        # A conversion asks for the same few hundred names millions of times.
        self._resolved: dict[str, Field | None] = {}

    @classmethod
    def from_xml(cls, text: str) -> SolrSchema:
        root = ElementTree.fromstring(text)
        fields: dict[str, Field] = {}
        dynamic: list[Field] = []
        for el in root.iter("field"):
            name = el.get("name")
            fields[name] = Field(name, el.get("type", "string"), el.get("multiValued") == "true")
        for el in root.iter("dynamicField"):
            dynamic.append(
                Field(el.get("name"), el.get("type", "string"), el.get("multiValued") == "true")
            )
        copy_dests = {el.get("dest") for el in root.iter("copyField")}
        return cls(fields, dynamic, copy_dests)

    @classmethod
    def load(cls, path: str | Path | None = None) -> SolrSchema:
        """The schema in `path`, or the pinned one that ships with this package."""
        if path is None:
            text = resources.files("gbif2biocache").joinpath("data/biocache-schema.xml").read_text()
        else:
            text = Path(path).read_text()
        return cls.from_xml(text)

    def resolve(self, name: str) -> Field | None:
        """The field a document key lands in: a declared field, or the first dynamic field
        whose pattern matches. None when Solr would refuse the key."""
        try:
            return self._resolved[name]
        except KeyError:
            pass
        found = self.fields.get(name)
        if found is None:
            for dyn in self.dynamic:
                pattern = dyn.name
                if (pattern.endswith("*") and name.startswith(pattern[:-1])) or (
                    pattern.startswith("*") and name.endswith(pattern[1:])
                ):
                    found = Field(name, dyn.type, dyn.multi)
                    break
        if len(self._resolved) < 100_000:  # dynamicProperties_* names come from the data
            self._resolved[name] = found
        return found

    def writable(self, name: str) -> bool:
        """False for fields Solr fills in itself: copyField targets and its internal fields."""
        return not name.startswith("_") and name not in self.copy_dests

    def coerce(self, field: Field, value, distinct: bool = True):
        """`value` as Solr expects it for `field`, or None when there is nothing to send.
        The values of a field with several are sent once each, unless `distinct` is off."""
        if value is None:
            return None
        if field.multi:
            items = value if isinstance(value, (list, tuple)) else [value]
            out = []
            for item in items:
                one = _coerce_one(field.kind, item)
                if one is not None and (not distinct or one not in out):
                    out.append(one)
            return out or None
        if isinstance(value, (list, tuple)):
            if field.kind == "str":
                parts = [p for p in (_coerce_one("str", v) for v in value) if p is not None]
                return _fit("|".join(parts)) if parts else None
            value = value[0] if value else None
        return _coerce_one(field.kind, value)


def _fit(text: str) -> str | None:
    if len(text) * 4 < MAX_STRING_BYTES:  # a character is at most 4 bytes in UTF-8
        return text
    return text if len(text.encode("utf-8")) < MAX_STRING_BYTES else None


def _coerce_one(kind: str, value):
    if value is None:
        return None
    if kind == "str":
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        text = str(value)
        return _fit(text) if text.strip() else None
    if kind == "int":
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return int(number) if number.is_integer() else None
    if kind == "float":
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None
    if kind == "bool":
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        return {"true": True, "false": False}.get(text)
    if kind == "date":
        return solr_date(value)
    return None


_DATE = re.compile(
    r"^(\d{4})(?:-(\d{2})(?:-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?"
    r"(Z|[+-]\d{2}:?\d{2})?)?)?)?$"
)


def solr_date(value, zone=None) -> str | None:
    """A Solr date (`2004-12-15T08:34:32Z`) from a datetime, a date or GBIF's date strings:
    `2004`, `2004-12`, `2004-12-15`, `2004-12-15T08:34:32`, with or without an offset.

    A time without an offset is taken as UTC, or in `zone` (a `tzinfo`) when one is given.
    la-pipelines takes it in the time zone of the machine that runs it, so its dates are
    some hours earlier than UTC's east of Greenwich (see docs/DESIGN.md).
    """
    zone = zone or timezone.utc
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=zone)
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day, tzinfo=zone)
    else:
        match = _DATE.match(str(value).strip())
        if not match:
            return None
        year, month, day, hour, minute, second, offset = match.groups()
        try:
            moment = datetime(
                int(year),
                int(month or 1),
                int(day or 1),
                int(hour or 0),
                int(minute or 0),
                int(second or 0),
                tzinfo=zone if not offset else timezone.utc,
            )
        except ValueError:
            return None
        if offset and offset != "Z":
            sign = 1 if offset[0] == "+" else -1
            digits = offset[1:].replace(":", "")
            moment -= sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
