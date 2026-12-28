"""Comparing the converted documents with the same records in a running biocache-service
whose index la-pipelines built: the same record on both sides, field by field.

It reads the service's public search API; it writes nothing.

Differences that are expected are listed in KNOWN with their reason. They are still counted
and shown as differences: nothing is left out of the result.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

TIMEOUT = 60

# Name in the service's search results -> field of the Solr document.
FIELDS = {
    "scientificName": "scientificName",
    "taxonConceptID": "taxonConceptID",
    "taxonRank": "taxonRank",
    "taxonRankID": "taxonRankID",
    "kingdom": "kingdom",
    "phylum": "phylum",
    "classs": "class",
    "order": "order",
    "family": "family",
    "genus": "genus",
    "species": "species",
    "genusGuid": "genusID",
    "speciesGuid": "speciesID",
    "namesLsid": "names_and_lsid",
    "subspecies": "subspecies",
    "subspeciesGuid": "subspeciesID",
    "left": "lft",
    "right": "rgt",
    "speciesGroups": "speciesGroup",
    "vernacularName": "vernacularName",
    "decimalLatitude": "decimalLatitude",
    "decimalLongitude": "decimalLongitude",
    "coordinateUncertaintyInMeters": "coordinateUncertaintyInMeters",
    "latLong": "lat_long",
    "point1": "point-1",
    "point01": "point-0.1",
    "point001": "point-0.01",
    "point0001": "point-0.001",
    "point00001": "point-0.0001",
    "country": "country",
    "stateProvince": "stateProvince",
    "spatiallyValid": "spatiallyValid",
    "year": "year",
    "month": "month",
    "eventDate": "eventDate",
    "basisOfRecord": "basisOfRecord",
    "raw_scientificName": "raw_scientificName",
    "raw_basisOfRecord": "raw_basisOfRecord",
    "raw_catalogNumber": "catalogNumber",
    "raw_institutionCode": "institutionCode",
    "raw_collectionCode": "collectionCode",
    "raw_countryCode": "raw_countryCode",
    "recordedBy": "recordedBy",
    "license": "license",
    "assertions": "assertions",
    "dataResourceUid": "dataResourceUid",
    "dataProviderUid": "dataProviderUid",
    "institutionUid": "institutionUid",
    "collectionUid": "collectionUid",
}

# speciesSubgroup is not here: biocache-service indexes it but its search answer leaves it out,
# so it can only be compared through a facet (docs/DESIGN.md, "Names index").
# Keys of the other side that are not a value to compare: its record id, the key the record
# was found by, and copies biocache-service makes of fields compared above.
NOT_COMPARED = frozenset(
    {"uuid", "occurrenceID", "geospatialKosher", "collector", "collectors", "images", "image",
     "imageUrl", "largeImageUrl", "smallImageUrl", "thumbnailUrl", "imageUrls", "imageMetadata"}
)  # fmt: skip

_TAXON = (
    "this tool has the accepted taxon, as GBIF gives it; the portal may hold a synonym of it (Larus "
    "audouinii, accepted as Ichthyaetus audouinii) or no match (incertae sedis). It can only differ in "
    "records counted under 'another taxon'"
)

KNOWN = {
    **{name: _TAXON for name in (
        "scientificName", "taxonConceptID", "taxonRank", "taxonRankID", "kingdom", "phylum", "classs",
        "order", "family", "genus", "species", "genusGuid", "speciesGuid", "namesLsid", "subspecies",
        "subspeciesGuid",
    )},  # fmt: skip
    "spatiallyValid": "la-pipelines runs its own coordinate checks (PRESUMED_NEGATED_LONGITUDE and others); this tool has GBIF's",
    "raw_catalogNumber": "probably how that data resource was loaded: there the catalogue number holds the publisher's occurrenceID",
    "eventDate": "la-pipelines reads a date without a time zone in the zone of the machine it runs on; this tool reads it as UTC. Give that zone (their_zone) and the dates must agree",
    "left": "from the portal's names index: only with --namematching, and then only records counted under 'another taxon' may differ",
    "right": "as left",
    "speciesGroups": "as left; the names service must also load the portal's own groups.json, which names the taxa of each group",
    "vernacularName": "as left",
    "dataProviderUid": "from the collectory: only when the attribution map gives it (gbif2biocache attribution, or --collectory)",
    "institutionUid": "only with --collectory, from the record's institution and collection codes; differs when the portal loaded the resource from an archive with other codes",
    "collectionUid": "as institutionUid",
    "dataResourceUid": "the uid given to the conversion",
    "assertions": "la-pipelines adds its own checks (MISSING_*, and others) to GBIF's issues; this tool has GBIF's only",
    "license": "the licence the record was published with, named as la-pipelines names it, else the collectory's; differs when the archive the portal loaded has a licence per record and the publisher's has none, or without an attribution map",
    "stateProvince": "la-pipelines sets it from the portal's own layers; this tool has GBIF's value",
    "country": "la-pipelines sets it from the portal's own layers; this tool has the name GBIF gives the country code",
    "raw_institutionCode": "the archive the portal loaded has other codes than the publisher's; the data resource's default values only fill in a record that has none",
    "raw_collectionCode": "as raw_institutionCode",
    "raw_scientificName": "depends on what the portal loaded: the publisher's archive, or a GBIF download where names are already GBIF's",
    "raw_basisOfRecord": "as raw_scientificName",
    "raw_countryCode": "as raw_scientificName",
}

OUTCOMES = ("equal", "different", "only_ours", "only_theirs")


def _normal(name: str, value, zone: str | None = None):
    """A value in a form both sides can be compared in.

    `zone` is the time zone the other side's la-pipelines ran in: its instants are read back
    as the wall-clock time la-pipelines started from.
    """
    if value is None or value == "" or value == []:
        return None
    if name == "eventDate":
        if isinstance(value, (int, float)):
            moment = datetime.fromtimestamp(value / 1000, tz=ZoneInfo(zone) if zone else timezone.utc)
            return moment.strftime("%Y-%m-%dT%H:%M:%SZ")
        return str(value)
    if name in ("year", "month", "taxonRankID"):
        try:
            return int(value)
        except (TypeError, ValueError):
            return str(value)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return round(float(value), 9)
    if isinstance(value, (list, tuple)):
        return tuple(sorted(str(item) for item in value))
    if name == "recordedBy":
        return (str(value),)
    return str(value)


def compare(doc: dict, record: dict, their_zone: str | None = None) -> dict[str, tuple[str, object, object]]:
    """For each compared field: (outcome, our value, their value). Fields neither side has
    are left out."""
    result = {}
    for theirs_name, ours_name in FIELDS.items():
        ours = _normal(theirs_name, doc.get(ours_name))
        theirs = _normal(theirs_name, record.get(theirs_name), their_zone)
        if ours is None and theirs is None:
            continue
        if ours == theirs:
            outcome = "equal"
        elif theirs is None:
            outcome = "only_ours"
        elif ours is None:
            outcome = "only_theirs"
        else:
            outcome = "different"
        result[theirs_name] = (outcome, ours, theirs)
    return result


@dataclass
class Tally:
    looked_up: int = 0
    found: int = 0
    fields: dict[str, Counter] = field(default_factory=dict)
    examples: dict[str, list] = field(default_factory=dict)
    not_compared: Counter = field(default_factory=Counter)  # keys only the other side has a name for
    sensitive: int = 0  # records the other side generalised as sensitive: left out, and said so
    another_taxon: int = 0  # records matched to a different taxon on each side

    def add(self, key: str, comparison: dict, record: dict | None = None) -> None:
        for name in record or {}:
            if name not in FIELDS and name not in NOT_COMPARED:
                self.not_compared[name] += 1
        if comparison.get("taxonConceptID", ("equal",))[0] == "different":
            self.another_taxon += 1
        for name, (outcome, ours, theirs) in comparison.items():
            self.fields.setdefault(name, Counter())[outcome] += 1
            if outcome != "equal" and len(self.examples.setdefault(name, [])) < 3:
                self.examples[name].append({"record": key, "ours": ours, "theirs": theirs})

    def agreement(self, name: str) -> float | None:
        counts = self.fields.get(name)
        total = sum(counts.values()) if counts else 0
        return counts["equal"] / total if total else None

    def as_dict(self) -> dict:
        return {
            "looked_up": self.looked_up,
            "found": self.found,
            "sensitive_on_the_other_side": self.sensitive,
            "another_taxon": self.another_taxon,
            "not_compared": dict(sorted(self.not_compared.items())),
            "fields": {
                name: {
                    **{outcome: counts.get(outcome, 0) for outcome in OUTCOMES},
                    "known_difference": KNOWN.get(name),
                    "examples": self.examples.get(name, []),
                }
                for name, counts in self.fields.items()
            },
        }

    def lines(self) -> list[str]:
        out = [f"{self.found} of {self.looked_up} records found on the other side"]
        if self.sensitive:
            out.append(
                f"{self.sensitive} more are generalised as sensitive there (coordinates rounded, dates "
                "removed) and are not compared: this tool does NOT generalise them"
            )
        if self.another_taxon:
            out.append(f"{self.another_taxon} of the compared records are matched to another taxon there")
        for name in FIELDS:
            counts = self.fields.get(name)
            if not counts:
                continue
            total = sum(counts.values())
            line = f"{name:32} {counts['equal']:5}/{total:<5} equal"
            rest = ", ".join(f"{counts[o]} {o}" for o in OUTCOMES[1:] if counts[o])
            if rest:
                line += f"  ({rest})"
                line += "  [known]" if name in KNOWN else "  [UNEXPLAINED]"
            out.append(line)
        if self.not_compared:
            names = ", ".join(f"{name} ({count})" for name, count in sorted(self.not_compared.items()))
            out.append(f"the other side also returns, not compared: {names}")
        return out


def ws_lookup(ws_url: str, fq: str | None = None, field_name: str = "occurrenceID") -> Callable:
    """A function that finds a record in a biocache-service by one field's value."""

    def lookup(value: str) -> dict | None:
        params = {"q": f'{field_name}:"{value}"', "pageSize": 1, "facet": "off"}
        if fq:
            params["fq"] = fq
        url = f"{ws_url.rstrip('/')}/occurrences/search?{urllib.parse.urlencode(params)}"
        with urllib.request.urlopen(url, timeout=TIMEOUT) as response:
            found = json.loads(response.read().decode("utf-8")).get("occurrences") or []
        return found[0] if found else None

    return lookup


def run(
    docs: Iterable[dict],
    lookup: Callable,
    key: str = "gbifid",
    sample: int = 200,
    their_zone: str | None = None,
) -> Tally:
    """Compare up to `sample` documents that have a counterpart.

    `key` says which value identifies a record on the other side: "gbifid" (the portal
    loaded the record from GBIF and kept its gbifID) or "occurrenceid".
    """
    tally = Tally()
    for doc in docs:
        if tally.found >= sample or tally.looked_up >= sample * 5:
            break
        value = doc.get("dynamicProperties_gbifID") if key == "gbifid" else doc.get("occurrenceID")
        if not value:
            continue
        tally.looked_up += 1
        record = lookup(value)
        if record is None:
            continue
        if record.get("sensitive"):
            tally.sensitive += 1
            continue
        tally.found += 1
        tally.add(str(value), compare(doc, record, their_zone), record)
    return tally
