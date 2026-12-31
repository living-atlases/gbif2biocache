"""From one GBIF record (a row of `occurrence` and its row of `verbatim`) to one biocache
Solr document.

The rules follow what la-pipelines does in `IndexRecordTransform.createIndexRecord`, read at
AtlasOfLivingAustralia/pipelines (livingatlas module). Where this module departs from it, the
reason is in docs/DESIGN.md.
"""

from __future__ import annotations

import calendar
import json
import math
import re
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from importlib import resources

from zoneinfo import ZoneInfo

from . import ala, geocode
from .ids import key_of
from .licence import name_of as licence_name
from .schema import SolrSchema, solr_date

# Field names of the interpreted records la-pipelines builds (LocationRecord, BasicRecord,
# TemporalRecord, ALATaxonRecord, ALAAttributionRecord, ALASensitivityRecord), as
# `IndexRecordTransform.getAddedValues()` collects them. A verbatim term in this set is
# indexed as `raw_<term>`, because its plain name holds the interpreted value.
INTERPRETED = frozenset(
    """
    id coreId parentId created continent waterBody country countryCode publishingCountry
    gbifRegion publishedByGbifRegion stateProvince minimumElevationInMeters
    maximumElevationInMeters elevation elevationAccuracy minimumDepthInMeters
    maximumDepthInMeters depth depthAccuracy minimumDistanceAboveSurfaceInMeters
    maximumDistanceAboveSurfaceInMeters decimalLatitude decimalLongitude
    coordinateUncertaintyInMeters coordinatePrecision hasCoordinate repatriated
    hasGeospatialIssue locality georeferencedDate gadm footprintWKT biome
    distanceFromCentroidInMeters higherGeography georeferencedBy issues
    earliestEonOrLowestEonothem latestEonOrHighestEonothem earliestEraOrLowestErathem
    latestEraOrHighestErathem earliestPeriodOrLowestSystem latestPeriodOrHighestSystem
    earliestEpochOrLowestSeries latestEpochOrHighestSeries earliestAgeOrLowestStage
    latestAgeOrHighestStage lowestBiostratigraphicZone highestBiostratigraphicZone group
    formation member bed startAge endAge basisOfRecord sex lifeStage establishmentMeans
    degreeOfEstablishment pathway individualCount typeStatus typifiedName sampleSizeValue
    sampleSizeUnit organismQuantityType relativeOrganismQuantity references license
    identifiedByIds identifiedBy recordedByIds occurrenceStatus datasetID datasetName
    otherCatalogNumbers preparations samplingProtocol projectId geologicalContext isSequenced
    associatedSequences gte lte interval year month day eventDate startDayOfYear endDayOfYear
    modified dateIdentified datePrecision scientificName scientificNameAuthorship
    taxonConceptID taxonRank taxonRankID lft rgt matchType nameType kingdom kingdomID phylum
    phylumID classs classID order orderID family familyID genus genusID species speciesID
    vernacularName speciesGroup speciesSubgroup dataResourceUid dataResourceName
    dataProviderUid dataProviderName collectionUid collectionName institutionUid
    institutionName licenseType licenseVersion provenance hasDefaultValues hubMembership
    contentTypes isSensitive sensitive dataGeneralizations informationWithheld
    generalisationToApplyInMetres generalisationInMetres original altered class geodeticDatum
    associatedOccurrences identifiedByID recordedByID stateConservation countryConservation
    """.split()
)

# Columns of `verbatim` that are keys of the export, not Darwin Core terms.
VERBATIM_KEYS = frozenset({"gbifID", "id", "coreId", "gbif_gbifID"})

# Columns of `occurrence` that never become a field under their own name, and why. The
# explicit rules below read some of them.
# Fields la-pipelines writes a value into once per source, even when the value is the same:
# a taxon that two items of one species list resolve to is in that list twice, and a record with
# two addresses of a file the image-service holds once has that image's id twice.
REPEATED = frozenset({"speciesListUid", "imageIDs", "soundIDs", "videoIDs"})

OCCURRENCE_SKIP = {
    "gbifID": "key of the record; kept as dynamicProperties_gbifID and used to derive the id",
    "id": "id of the record in the publisher's archive",
    "coreId": "id of the core record in the publisher's archive",
    "continent": "la-pipelines' own reading of it, which has no layer of continents (ala.continent)",
    "higherGeography": "la-pipelines never fills it: the published one is `raw_higherGeography`",
    "georeferencedBy": "la-pipelines does not interpret it; the published value is raw_georeferencedBy",
    "isInCluster": "GBIF's clustering is not la-pipelines'; false unless `cluster` found the record a duplicate",
    "lifeStageLineage": "la-pipelines writes the lineage inside lifeStage, never in this field (no record of the node's index has it)",
    "coordinateUncertaintyInMeters": "worked out from the published value, as la-pipelines does",
    "occurrenceStatus": "GBIF's vocabulary, in the two words la-pipelines indexes",
    "eventDate": "an interval as text: it says whether the date names its day, and gives the end of a range (eventDateEnd); eventDate itself comes from eventDateGte",
    "recordedBy": "la-pipelines indexes the verbatim recordedBy, not the processed list",
    "organismQuantity": "la-pipelines indexes the verbatim organismQuantity",
    "license": "set by the licence rule: the published licence by la-pipelines' name, the collectory's, or GBIF's",
    "country": "set from countryCode",
    "dataGeneralizations": "la-pipelines keeps this name for the note of its own sensitive data step; the published one is raw_dataGeneralizations",
    "informationWithheld": "as dataGeneralizations: the published one is raw_informationWithheld",
    "class": "set by the taxonomy rule",
}

# Darwin Core taxon terms. In `occurrence` their unprefixed columns mix the publisher's
# values with GBIF's match against its default checklist, so they are taken from `verbatim`
# only; the matched taxonomy comes from the columns of the chosen checklist (`gbif_*`).
TAXON_TERMS = frozenset(
    """
    taxonID scientificNameID acceptedNameUsageID parentNameUsageID originalNameUsageID
    nameAccordingToID namePublishedInID taxonConceptID scientificName acceptedNameUsage
    parentNameUsage originalNameUsage nameAccordingTo namePublishedIn namePublishedInYear
    higherClassification kingdom phylum class order superfamily family subfamily tribe
    subtribe genus genericName subgenus infragenericEpithet specificEpithet
    infraspecificEpithet cultivarEpithet taxonRank verbatimTaxonRank scientificNameAuthorship
    vernacularName nomenclaturalCode taxonomicStatus nomenclaturalStatus taxonRemarks species
    """.split()
)

# The interpreted records la-pipelines shows to the sensitive data service before the
# published ones (LocationRecord, TemporalRecord and ALATaxonRecord, by their fields).
SENSITIVE_SOURCES = frozenset(
    """
    continent waterBody country countryCode publishingCountry gbifRegion publishedByGbifRegion
    stateProvince minimumElevationInMeters maximumElevationInMeters elevation elevationAccuracy
    minimumDepthInMeters maximumDepthInMeters depth depthAccuracy
    minimumDistanceAboveSurfaceInMeters maximumDistanceAboveSurfaceInMeters decimalLatitude
    decimalLongitude coordinateUncertaintyInMeters coordinatePrecision locality
    georeferencedDate footprintWKT biome distanceFromCentroidInMeters higherGeography
    georeferencedBy year month day eventDate eventDateEnd startDayOfYear endDayOfYear modified
    dateIdentified datePrecision scientificNameAuthorship taxonRank taxonRankID lft rgt
    matchType nameType kingdom kingdomID phylum phylumID classs classID order orderID family
    familyID genus genusID species speciesID vernacularName speciesGroup speciesSubgroup
    """.split()
)
# The interpreted values this module can change for a sensitive record: plain fields that
# nothing else is worked out from, or (the coordinates) whose derived fields are redone.
SENSITIVE_ALTERABLE = {
    "decimalLatitude": float,
    "decimalLongitude": float,
    "coordinateUncertaintyInMeters": float,
    "locality": str,
    "footprintWKT": str,
}
# What la-pipelines writes from its sensitivity record, and not from the changed values.
SENSITIVITY_RECORD = frozenset({"dataGeneralizations", "informationWithheld", "generalisationInMetres", "generalisationToApplyInMetres"})
GRID_FIELDS = ("geodeticDatum", "lat_long", "point-1", "point-0.1", "point-0.01", "point-0.02", "point-0.001", "point-0.0001")


class UnsupportedGeneralisation(Exception):
    """The portal's sensitive data rules change a value this converter cannot change."""


# Internal terms GBIF adds to a record; they say nothing about the occurrence.
GBIF_INTERNAL_NAMESPACE = "http://unknown.org/"

LINNEAN = ("kingdom", "phylum", "class", "order", "family", "genus", "species")

# Rank ids of ala-name-matching (au.org.ala.names.model.RankType).
RANK_IDS = {
    "domain": 800, "kingdom": 1000, "subkingdom": 1200, "infrakingdom": 1400,
    "superphylum": 1800, "phylum": 2000, "subphylum": 2200, "infraphylum": 2400,
    "superclass": 2800, "class": 3000, "subclass": 3200, "infraclass": 3350,
    "superorder": 3800, "order": 4000, "suborder": 4200, "infraorder": 4350,
    "parvorder": 4400, "superfamily": 4500, "family": 5000, "subfamily": 5500,
    "infrafamily": 5525, "supertribe": 5550, "tribe": 5600, "subtribe": 5700,
    "genus": 6000, "subgenus": 6400, "species": 7000, "subspecies": 8000,
    "variety": 8010, "subvariety": 8015, "form": 8020, "subform": 8025,
    "cultivar": 8050, "unranked": 0,
}  # fmt: skip
SUBSPECIES_RANK_ID = 8000

GEODETIC_DATUM = "EPSG:4326"

# Length of a date that names its day (`2004-12-15`): shorter ones are a year or a month.
DAY_PRECISION = 10

DATASET_KEY_FIELD = "dynamicProperties_gbifDatasetKey"
ATTEMPT_FIELD = "dynamicProperties_gbifAttempt"
SUCCESS_AT_FIELD = "dynamicProperties_gbifSuccessAt"

# The UUID of a record is the version 5 UUID of this URL followed by its gbifID, so anyone
# can work it out again from the gbifID alone.
OCCURRENCE_URL = "https://www.gbif.org/occurrence/"


def record_uuid(gbif_id) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{OCCURRENCE_URL}{gbif_id}"))


def _countries() -> dict[str, str]:
    text = resources.files("gbif2biocache").joinpath("data/countries.json").read_text()
    return json.loads(text)


def format_java(value: float, decimals: int) -> str:
    """`value` as Java's `DecimalFormat("#.##")` with HALF_UP writes it: rounded on the exact
    binary value, no trailing zeros, and `-0` when a negative number rounds to zero."""
    rounded = Decimal(value).quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
    text = format(rounded, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def point(lat: float, lon: float, decimals: int) -> str:
    return f"{format_java(lat, decimals)},{format_java(lon, decimals)}"


def point_step(lat: float, lon: float, step: float, decimals: int = 2) -> str:
    def snap(value: float) -> float:
        return math.floor(value / step + 0.5) * step  # Java's Math.round

    return f"{format_java(snap(lat), decimals)},{format_java(snap(lon), decimals)}"


def java_double(value: float) -> str:
    """A double as Java's `Double.toString` writes it: `41.15`, and with an exponent below
    a thousandth or from ten million up (`-2.0E-5`)."""
    value = float(value)
    if value == 0 or 1e-3 <= abs(value) < 1e7 or math.isinf(value) or math.isnan(value):
        return repr(value)
    sign, digits, exponent = Decimal(repr(value)).normalize().as_tuple()
    rest = "".join(map(str, digits[1:])) or "0"
    return f"{'-' if sign else ''}{digits[0]}.{rest}E{len(digits) - 1 + exponent}"


def java_text(value) -> str | None:
    """A value as Java's toString writes it."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return java_double(value)
    return str(value)


def sanitize(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "_", key)


@dataclass
class Options:
    checklist: str = "gbif"  # prefix of the checklist columns the taxonomy is read from
    id_mode: str = "uuid"  # "uuid" (derived from the gbifID) or "gbifid"
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    # Zone a date without one is read in. la-pipelines reads it in the zone of the machine
    # it runs on; None is UTC.
    time_zone: str | None = None
    # Ids the records already have in the portal, by la-pipelines' unique key (ids.py). A
    # record that is not there gets a new id, derived from its gbifID.
    ids: dict | None = None
    ids_key: str = "terms"  # "terms": the data resource's unique terms; "gbifid": the gbifID
    # A portal with no expert distributions and no jackknife: what la-pipelines' outlier
    # steps write for every record then (no layer says it is an outlier, and no distribution
    # to measure a distance to).
    no_outlier_layers: bool = False
    # "la-pipelines": `sex` and `typeStatus` read from the published record with the parsers
    # of the la-pipelines the node runs. "gbif": GBIF's reading of them, with its vocabularies.
    # "capital": establishmentMeans, degreeOfEstablishment and pathway as the vocabulary files
    # of 2022 name their concepts (Native), which is what a node that kept those files
    # writes. "gbif": as GBIF names them since (native).
    concept_names: str = "capital"
    sex: str = "la-pipelines"
    type_status: str = "la-pipelines"
    # "la-pipelines": its own reading (none for a record with a point). "gbif": GBIF's,
    # which has a layer of continents; the index then differs from one la-pipelines built.
    continent: str = "la-pipelines"
    # Which export of GBIF the records come from: its attempt and when GBIF wrote its
    # `_SUCCESS` (fetch.export_version). Written in every document, so a later look at the
    # index can tell a record loaded from an older attempt, or from one reprocessed since.
    attempt: str | None = None
    success_at: str | None = None


@dataclass
class Report:
    """What a conversion did, so nothing is dropped in silence."""

    docs: int = 0
    skipped: Counter = field(default_factory=Counter)  # reason -> records left out
    fields: Counter = field(default_factory=Counter)  # Solr field -> documents that carry it
    dropped: Counter = field(default_factory=Counter)  # key -> values Solr has no field for
    unmatched_taxa: int = 0
    new_ids: int = 0  # records that were not in the ids given, and got a new one
    repeated_ids: int = 0  # records with the unique key, and so the id, of an earlier record
    unsampled_points: int = 0  # points the spatial service gave no answer for
    sensitive: Counter = field(default_factory=Counter)  # generalised, alreadyGeneralised -> records
    in_cluster: int = 0  # records that are duplicates of another, or stand for others
    with_media: int = 0  # records with a medium the portal's image-service holds
    # (institution code, collection code) the collectory maps to no collection -> records
    unmapped_collections: Counter = field(default_factory=Counter)

    def as_dict(self) -> dict:
        return {
            "docs": self.docs,
            "skipped": dict(self.skipped),
            "unmatched_taxa": self.unmatched_taxa,
            "new_ids": self.new_ids,
            "repeated_ids": self.repeated_ids,
            "unsampled_points": self.unsampled_points,
            "sensitive": dict(self.sensitive),
            "in_cluster": self.in_cluster,
            "with_media": self.with_media,
            "unmapped_collections": {
                f"{institution or ''} / {collection}": count
                for (institution, collection), count in self.unmapped_collections.most_common()
            },
            "fields": dict(sorted(self.fields.items())),
            "dropped": dict(sorted(self.dropped.items())),
        }


class DocBuilder:
    def __init__(
        self,
        schema: SolrSchema,
        attribution: dict[str, dict],
        options: Options | None = None,
        matcher=None,
        report: Report | None = None,
        collectory=None,
        geocoder=None,
        sampler=None,
        species_lists=None,
        sensitive=None,
        clusters=None,
        images=None,
    ):
        self.clusters = clusters
        self.images = images
        self.species_lists = species_lists
        self.sensitive = sensitive
        self.geocoder = geocoder
        self.sampler = sampler
        self.schema = schema
        self.attribution = attribution
        self.options = options or Options()
        self.matcher = matcher
        self.collectory = collectory
        self.report = report or Report()
        self.countries = _countries()
        self._ids_given: set[str] = set()  # ids of --ids already given to a record
        self.now = solr_date(self.options.now)
        self.zone = ZoneInfo(self.options.time_zone) if self.options.time_zone else None

    # -- writing into a document ---------------------------------------------------------

    def _put(self, doc: dict, name: str, value, keep: bool = False) -> bool:
        if value is None or (keep and name in doc):
            return False
        target = self.schema.resolve(name)
        if target is None or not self.schema.writable(name):
            self.report.dropped[name] += 1
            return False
        coerced = self.schema.coerce(target, value, distinct=name not in REPEATED)
        if coerced is None:
            return False
        doc[name] = coerced
        return True

    def _verbatim_name(self, term: str) -> str:
        """Where a verbatim term goes, by la-pipelines' rule: `raw_<term>` when the term has
        an interpreted value, its own name otherwise, and `dynamicProperties_<term>` when
        the schema has no field with that name."""
        name = f"raw_{term}" if term in INTERPRETED else term
        if self.schema.resolve(name) is None or not self.schema.writable(name):
            name = f"dynamicProperties_{sanitize(term)}"
        return name

    def _put_verbatim(self, doc: dict, term: str, value) -> None:
        if value is None or str(value).strip() == "":
            return
        self._put(doc, self._verbatim_name(term), value, keep=True)

    # -- the rules -----------------------------------------------------------------------

    def build(self, occ: dict, verb: dict | None) -> dict | None:
        """The Solr document of one record, or None when the record cannot be indexed."""
        doc = self.draft(occ, verb)
        return None if doc is None else self.finish(doc)

    def finish(self, doc: dict) -> dict:
        """The last steps of a document: the spatial layers at its point, and the cluster
        of duplicates it is in. The first is apart so that the points of many drafts can be
        asked for together (`sample_point`); the second is known only once every document
        of the index exists (`cluster.py`)."""
        point = self.sample_point(doc)
        if point is not None:
            for name, value in self.sampler.values(*point).items():
                self._put(doc, name, value)
        if self.clusters is not None:
            self.report.in_cluster += with_cluster(doc, self.clusters)
        self.report.docs += 1
        self.report.fields.update(doc.keys())
        return doc

    def sample_point(self, doc: dict) -> tuple[float, float] | None:
        """The point the layers are sampled at: the one the document shows, which for a
        sensitive record is the generalised one, as in la-pipelines."""
        lat, lng = doc.get("decimalLatitude"), doc.get("decimalLongitude")
        if self.sampler is None or not geocode.valid(lat, lng):
            return None
        return lat, lng

    def draft(self, occ: dict, verb: dict | None) -> dict | None:
        """The document without the spatial layers, or None when the record cannot be
        indexed."""
        gbif_id = occ.get("gbifID")
        if gbif_id is None:
            self.report.skipped["no gbifID"] += 1
            return None
        source = self.attribution.get(occ.get("datasetKey") or "")
        if not source or not source.get("dataResourceUid"):
            # la-pipelines does the same: no data resource, no document.
            self.report.skipped["dataset without a data resource in the attribution map"] += 1
            return None

        # As la-pipelines: the data resource's default values, where the record has none.
        defaults = source.get("defaultValues") or {}
        if defaults:
            verb = dict(verb or {})
            for term, value in defaults.items():
                if verb.get(term) in (None, ""):
                    verb[term] = value

        published = verb  # None when the export has no published record for this one
        verb = verb or {}
        occ = self._dates_as_la_pipelines(occ, verb)
        doc: dict = {}
        self._verbatim(doc, verb)
        self._same_name(doc, occ)
        self._identity(doc, occ, gbif_id, verb, source)
        self._dates(doc, occ)
        self._put(doc, "occurrenceStatus", ala.OCCURRENCE_STATUS.get(occ.get("occurrenceStatus"), occ.get("occurrenceStatus")))
        terms = ala.vocabulary_terms(occ, published, self.options.sex, self.options.type_status)
        if terms.get("type_status_invalid") is not None:  # la-pipelines' reading, and its issue with it
            kept = [issue for issue in occ.get("issue") or [] if issue not in ("TYPE_STATUS_INVALID", "SUSPECTED_TYPE")]
            occ = {**occ, "issue": kept + (["TYPE_STATUS_INVALID"] if terms["type_status_invalid"] else [])}
        for name in ("typeStatus", "sex", "lifeStage"):
            doc.pop(name, None)  # GBIF's own reading, put there by name: replaced or dropped
            self._put(doc, name, terms.get(name))
        if self.options.concept_names == "capital":
            for name in ("establishmentMeans", "degreeOfEstablishment", "pathway"):
                if isinstance(doc.get(name), str) and doc[name]:
                    doc[name] = doc[name][:1].upper() + doc[name][1:]
        self._put(doc, "isInCluster", False)
        if self.options.no_outlier_layers:
            self._put(doc, "outlierLayerCount", 0)
            self._put(doc, "distanceFromExpertDistribution", -1.0)
        location_issues = self._location(doc, occ, verb)
        taxon_issues = self._taxonomy(doc, occ, verb, source)
        self._issues(doc, occ, verb, location_issues, taxon_issues)
        self._attribution(doc, occ, source, verb or {})
        if self.species_lists is not None:
            listed = self.species_lists.fields(doc.get("taxonConceptID"), doc.get("country"), doc.get("stateProvince"))
            for name, value in listed.items():
                self._put(doc, name, value)
        self._sensitive(doc, occ, verb, source)
        if self.images is not None:
            media = self.images.fields(doc["dataResourceUid"], occ.get("multimediaItems"))
            for name, value in media.items():
                self._put(doc, name, value)
            self.report.with_media += bool(media)
        return doc

    def _verbatim(self, doc: dict, verb: dict) -> None:
        for term, value in verb.items():
            if term in VERBATIM_KEYS or term in ("otherTerms", "dynamicProperties"):
                continue
            self._put_verbatim(doc, term, value)

        dynamic = verb.get("dynamicProperties")
        if dynamic and str(dynamic).strip():
            self._put(doc, "dynamicProperties", dynamic)
            for key, value in _json_object(dynamic).items():
                if value not in (None, ""):
                    self._put(doc, f"dynamicProperties_{sanitize(key)}", str(value), keep=True)

        for uri, value in _json_object(verb.get("otherTerms")).items():
            if uri.startswith(GBIF_INTERNAL_NAMESPACE):
                continue
            term = uri[uri.rfind("/") + 1 :] if uri.startswith("http") else uri
            if term:
                self._put_verbatim(doc, term, value)

    def _same_name(self, doc: dict, occ: dict) -> None:
        """Interpreted columns whose name is a field of the schema: GBIF's value wins over
        the verbatim one."""
        prefix = f"{self.options.checklist}_"
        for column, value in occ.items():
            if value is None or column in OCCURRENCE_SKIP or column in TAXON_TERMS:
                continue
            if column.startswith(prefix):
                continue
            # `elevation` is no field of its own in the schema: it falls under `el*`.
            known = column in self.schema.fields or (column in INTERPRETED and self.schema.resolve(column) is not None)
            if not known:
                continue
            if isinstance(value, list) and not value:
                continue
            self._put(doc, column, value)

    def _identity(self, doc: dict, occ: dict, gbif_id, verb: dict, source: dict) -> None:
        doc["id"] = str(gbif_id) if self.options.id_mode == "gbifid" else record_uuid(gbif_id)
        if self.options.ids is not None:
            if self.options.ids_key == "gbifid":
                values = [gbif_id]
            else:
                values = [verb.get(term) for term in source.get("uniqueKeyTerms") or ["occurrenceID"]]
            key = key_of(source["dataResourceUid"], values, bool(source.get("uniqueKeyStrip")))
            known = self.options.ids.get(key) if key is not None else None
            if known:
                doc["id"] = known
                if known in self._ids_given:
                    self.report.repeated_ids += 1
                self._ids_given.add(known)
            else:
                self.report.new_ids += 1
        self._put(doc, "dynamicProperties_gbifID", str(gbif_id))
        # Which GBIF dataset the record comes from: a data resource can hold many (the
        # repatriated one), and a load replaces one of them by this key.
        self._put(doc, DATASET_KEY_FIELD, occ.get("datasetKey"))
        self._put(doc, ATTEMPT_FIELD, self.options.attempt)
        self._put(doc, SUCCESS_AT_FIELD, self.options.success_at)
        # la-pipelines sets these when it loads and processes a record. Here: when GBIF first
        # saw the record, when GBIF interpreted it, and when this conversion ran.
        first = solr_date(occ.get("fragmentCreated")) or solr_date(occ.get("lastCrawled"))
        self._put(doc, "firstLoadedDate", first or self.now)
        self._put(doc, "lastProcessedDate", solr_date(occ.get("lastInterpreted")) or self.now)
        self._put(doc, "lastLoadDate", self.now)

    def _dates_as_la_pipelines(self, occ: dict, verb: dict) -> dict:
        """The record with its dates as la-pipelines would have them: written as Java writes
        them, and a date of numbers that GBIF left unread, read day first (`ala.day_first`)."""
        occ = dict(occ)
        issues = list(occ.get("issue") or [])
        today = self.options.now.date()
        for term, prefix, earliest in (("modified", "MODIFIED", date(1970, 1, 1)), ("dateIdentified", "IDENTIFIED", date(1753, 1, 1))):
            occ[term] = ala.java_date_text(occ.get(term))
            read = ala.day_first(verb.get(term)) if occ.get(term) is None else None
            if read and f"{prefix}_DATE_INVALID" in issues:
                issues.remove(f"{prefix}_DATE_INVALID")
                if earliest <= read[0].date() <= today + timedelta(days=1):
                    occ[term] = read[1]
                else:
                    issues.append(f"{prefix}_DATE_UNLIKELY")
        occ["georeferencedDate"] = ala.java_date_text(occ.get("georeferencedDate"))

        columns = [ala.supplied(verb, term) for term in ("year", "month", "day")]
        text = ala.supplied(verb, "eventDate")
        # Columns la-pipelines 2 makes no date of (a day 0), of which GBIF now takes what it
        # can. There the date is then the one of `eventDate`, if that can be read, or none;
        # and none of the two with both published is RECORDED_DATE_MISMATCH.
        unread = any(columns) and ala.columns_read(*columns) is False and ala.supplied(verb, "startDayOfYear") is None
        if unread:
            plain = ala.iso_plain(text)
            if plain:  # the date is that of the text, whatever GBIF made of the two together
                year, month, day = plain
                first, last = date(year, month or 1, day or 1), date(year, month or 12, day or calendar.monthrange(year, month or 12)[1])
                number = first.timetuple().tm_yday if day else None
                occ.update(
                    year=year, month=month, day=day, eventDate=text.strip(), startDayOfYear=number, endDayOfYear=number,
                    eventDateGte=f"{first.isoformat()}T00:00:00.000", eventDateLte=f"{last.isoformat()}T23:59:59.999",
                )  # fmt: skip
                if "RECORDED_DATE_MISMATCH" in issues:
                    issues.remove("RECORDED_DATE_MISMATCH")
            elif text is None or occ.get("day") is None:  # GBIF has no day: it did not read the text either
                for name in ("year", "month", "day", "eventDate", "eventDateGte", "eventDateLte", "startDayOfYear", "endDayOfYear"):
                    occ[name] = None

        # GBIF's issue for a day of the year that la-pipelines 2 does not read, on a record
        # whose date and columns are read without trouble
        fine = not any(columns) or ala.columns_read(*columns) is True
        if "RECORDED_DATE_INVALID" in issues and ala.day_of_year_is_a_date(verb) and fine and (text is None or ala.plain_dates(text)):
            issues.remove("RECORDED_DATE_INVALID")

        read = ala.day_first(verb.get("eventDate"))
        if read and "RECORDED_DATE_INVALID" in issues and date(1600, 1, 1) <= read[0].date() <= today:
            day = read[0].date()
            if (occ.get("year"), occ.get("month"), occ.get("day")) == (day.year, day.month, day.day):
                issues.remove("RECORDED_DATE_INVALID")  # the columns gave GBIF the same day
            elif any(columns) and ala.columns_read(*columns) is True and occ.get("day") is not None:
                # The text, read day first, is another day than the columns give: la-pipelines
                # keeps what the two share (the year, or the year and the month) and says so.
                issues.remove("RECORDED_DATE_INVALID")
                if "RECORDED_DATE_MISMATCH" not in issues:
                    issues.append("RECORDED_DATE_MISMATCH")
                year = day.year if occ.get("year") == day.year else None
                month = day.month if year and occ.get("month") == day.month else None
                shared = None if year is None else (f"{year}-{month:02}" if month else str(year))
                occ.update(year=year, month=month, day=None, eventDate=shared, eventDateGte=None, eventDateLte=None, startDayOfYear=None, endDayOfYear=None)  # fmt: skip
            elif (unread or not any(columns)) and occ.get("year") is None and not occ.get("eventDate"):
                issues.remove("RECORDED_DATE_INVALID")
                number = day.timetuple().tm_yday
                # GBIF's own shape: a day runs to its last instant, a time is one instant
                first = read[0].isoformat(timespec="milliseconds")
                last = first if "T" in read[1] else f"{read[1]}T23:59:59.999"
                occ.update(
                    year=day.year, month=day.month, day=day.day, eventDate=read[1], startDayOfYear=number, endDayOfYear=number,
                    eventDateGte=first, eventDateLte=last,
                )  # fmt: skip
        if unread:
            if "RECORDED_DATE_INVALID" not in issues:
                issues.append("RECORDED_DATE_INVALID")
            if text is not None and occ.get("year") is None and "RECORDED_DATE_MISMATCH" not in issues:
                issues.append("RECORDED_DATE_MISMATCH")
        if occ.get("issue") or issues:
            occ["issue"] = issues
        return occ

    def _dates(self, doc: dict, occ: dict) -> None:
        # GBIF gives every date a first and a last instant: a year alone runs from the 1st of
        # January to the 31st of December. la-pipelines has a date only when the day is known,
        # and an end date only when the record gives a range, at the start of its last day.
        start, _, end = str(occ.get("eventDate") or "").partition("/")
        if not start or len(start) >= DAY_PRECISION:
            self._put(doc, "eventDate", solr_date(occ.get("eventDateGte"), self.zone))
        if len(end) >= DAY_PRECISION:
            self._put(doc, "eventDateEnd", solr_date(end, self.zone))
        self._put(doc, "datePrecision", ala.date_precision(occ.get("eventDate")))
        year = occ.get("year")
        if isinstance(year, int) and year > 0:
            self._put(doc, "decade", (year // 10) * 10)
            self._put(doc, "occurrenceYear", solr_date(ala.first_of_year(year, self.zone)))

    def _location(self, doc: dict, occ: dict, verb: dict) -> list[str]:
        """The fields of the place, and the issues la-pipelines' own checks give it."""
        issues = ala.location_checks(occ, verb, self.options.now.date())
        metres, uncertainty_issues = ala.coordinate_uncertainty(verb)
        self._put(doc, "coordinateUncertaintyInMeters", metres)
        if self.geocoder is None:
            has_point = occ.get("decimalLatitude") is not None and occ.get("decimalLongitude") is not None
            issues += self._continent(doc, occ, verb, has_point, occ.get("countryCode"))
            self._coordinates(doc, occ)
            return issues + uncertainty_issues

        # The portal's own layers, as la-pipelines asks them, in place of GBIF's lookup.
        lat, lng = geocode.published_point(occ.get("decimalLatitude"), occ.get("decimalLongitude"), occ.get("issue"))
        place = self.geocoder.place(
            lat, lng, self._supplied_country(occ, verb), self.countries.get, occ.get("stateProvince"), verb.get("stateProvince")
        )  # fmt: skip
        for name in ("stateProvince", "countryCode", "country", "biome"):
            doc.pop(name, None)
        self._put(doc, "stateProvince", place["stateProvince"])
        self._put(doc, "countryCode", place["country"])
        self._put(doc, "biome", place["biome"])
        issues += self._continent(doc, occ, verb, lat is not None and lng is not None, place["country"])
        if lat is not None and lng is not None:
            self._put(doc, "decimalLatitude", lat)
            self._put(doc, "decimalLongitude", lng)
        self._coordinates(doc, {**occ, "decimalLatitude": lat, "decimalLongitude": lng, "countryCode": place["country"]})
        return issues + uncertainty_issues + place["issues"]

    def _continent(self, doc: dict, occ: dict, verb: dict, has_point: bool, country: str | None) -> list[str]:
        """la-pipelines' continent, in place of GBIF's (which also reads it from the point);
        or GBIF's with its own issues, when the portal asks for it (`--continent gbif`)."""
        doc.pop("continent", None)
        if self.options.continent == "gbif":
            self._put(doc, "continent", occ.get("continent"))
            return [issue for issue in occ.get("issue") or [] if issue.startswith("CONTINENT_")]
        continent, issues = ala.continent(ala.supplied(verb, "continent"), has_point, country)
        self._put(doc, "continent", continent)
        return issues

    def _supplied_country(self, occ: dict, verb: dict) -> str | None:
        """The country the record names, as an ISO code: GBIF's reading of it, unless GBIF
        took the country from the coordinates."""
        code = str(verb.get("countryCode") or "").strip().upper()
        if code in self.countries:
            return code
        if ala.supplied(verb, "country") is None and ala.supplied(verb, "countryCode") is None:
            return None
        if "COUNTRY_DERIVED_FROM_COORDINATES" in (occ.get("issue") or ()):
            return None
        return occ.get("countryCode")

    def _coordinates(self, doc: dict, occ: dict) -> None:
        code = occ.get("countryCode")
        if code:
            # ZZ is GBIF's code for a country it could not read ("Yugoslavia", "Africa"), and
            # this the title gbif-api gives it, which la-pipelines writes as the country.
            self._put(doc, "country", self.countries.get(code) or ("unknown or invalid" if code == "ZZ" else None))
        # https://github.com/AtlasOfLivingAustralia/la-pipelines/issues/99
        self._put(doc, "spatiallyValid", not occ.get("hasGeospatialIssues"))

        self._grid(doc, occ.get("decimalLatitude"), occ.get("decimalLongitude"))

    def _grid(self, doc: dict, lat, lon) -> None:
        """What la-pipelines works out from a point (`IndexRecordTransform.addGeo`)."""
        if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return
        self._put(doc, "geodeticDatum", GEODETIC_DATUM)
        self._put(doc, "lat_long", f"{java_double(lat)},{java_double(lon)}")
        self._put(doc, "point-1", point(lat, lon, 0))
        self._put(doc, "point-0.1", point(lat, lon, 1))
        self._put(doc, "point-0.01", point(lat, lon, 2))
        self._put(doc, "point-0.02", point_step(lat, lon, 0.02))
        self._put(doc, "point-0.001", point(lat, lon, 3))
        self._put(doc, "point-0.0001", point(lat, lon, 4))

    def _taxonomy(self, doc: dict, occ: dict, verb: dict, source: dict) -> list[str]:
        """The taxon, and the issues la-pipelines gives its match (none without a names
        service: then the taxonomy is GBIF's own, which la-pipelines does not check)."""
        issues: list[str] = []
        if self.matcher is not None and self.matcher.by == "verbatim":
            taxon, match_issues = self.matcher.match_record(verb, source.get("taxonomyHints"))
            kingdom = verb.get("kingdom")
            known = self.matcher.kingdom_known(kingdom) if kingdom is not None else None
            issues = ala.taxon_checks(verb, taxon, match_issues, known)
        else:
            taxon = gbif_taxon(occ, self.options.checklist)
            if taxon is not None and self.matcher is not None:
                taxon = self.matcher.match(taxon)
                issues = ala.taxon_checks(verb, taxon, None)
        if taxon is None:
            self.report.unmatched_taxa += 1
            return issues
        self._taxon(doc, taxon)
        return issues

    def _taxon(self, doc: dict, taxon: dict) -> None:

        concept = taxon.get("taxonConceptID")
        if not concept:
            self.report.unmatched_taxa += 1
            return
        name = taxon.get("scientificName") or ""
        rank = (taxon.get("taxonRank") or "").lower()
        rank_id = taxon.get("taxonRankID", RANK_IDS.get(rank))

        self._put(doc, "taxonConceptID", concept)
        self._put(doc, "scientificName", name)
        self._put(doc, "scientificNameAuthorship", taxon.get("scientificNameAuthorship"))
        self._put(doc, "taxonRank", rank or None)
        self._put(doc, "taxonRankID", rank_id)
        for rank_name in LINNEAN:
            self._put(doc, rank_name, taxon.get(rank_name))
            self._put(doc, f"{rank_name}ID", taxon.get(f"{rank_name}ID"))
        if rank_id == SUBSPECIES_RANK_ID:
            self._put(doc, "subspecies", name)
            self._put(doc, "subspeciesID", concept)
        for extra in ("lft", "rgt", "matchType", "nameType", "vernacularName"):
            self._put(doc, extra, taxon.get(extra))
        self._put(doc, "speciesGroup", taxon.get("speciesGroup"))
        self._put(doc, "speciesSubgroup", taxon.get("speciesSubgroup"))

        vernacular = (taxon.get("vernacularName") or "").strip()
        # "Explore your area" reads these two. A taxon without kingdom or family gets the
        # text "null" there, as in an index built by la-pipelines (Java's String.join).
        tail = [name, str(concept), vernacular, taxon.get("kingdom") or "null", taxon.get("family") or "null"]
        self._put(doc, "names_and_lsid", "|".join(tail))
        self._put(doc, "common_name_and_lsid", "|".join([vernacular, *tail]))

    def _issues(self, doc: dict, occ: dict, verb: dict, location: list[str], taxon: list[str]) -> None:
        """GBIF's issues that la-pipelines can raise, la-pipelines' own, and the three fields
        `IndexRecordTransform` files them in."""
        gbif = ala.by_group(occ.get("issue"))
        temporal = _unique(gbif["temporal"] + ala.temporal_checks(occ, verb))
        if self.geocoder is not None:
            gbif["location"] = [issue for issue in gbif["location"] if issue not in geocode.REPLACED]
        location = _unique(gbif["location"] + location)
        if self.geocoder is not None:
            self._put(doc, "spatiallyValid", not geocode.GEOSPATIAL_RULES.intersection(location))
        self._put(doc, "geospatialIssues", location or None)
        # la-pipelines writes the issues of the date under this name, and only for a record
        # whose taxon has issues. It is what the index has, so it is what this writes.
        self._put(doc, "taxonomicIssues", (taxon and temporal) or None)
        assertions = _unique(temporal + taxon + location + gbif["multimedia"] + gbif["basic"])
        self._put(doc, "assertions", assertions or None)

    def _sensitive(self, doc: dict, occ: dict, verb: dict, source: dict) -> None:
        """What the portal's sensitive data service says to hide, as la-pipelines applies it
        (`ALASensitiveDataRecordTransform`, then `IndexRecordTransform`): the document keeps
        the generalised values, and the ones before go to `sensitive_<term>`, which
        biocache-service shows only to who may see them."""
        service = self.sensitive
        if service is None:
            return
        name = doc.get("scientificName")
        if name is None:
            name = verb.get("scientificName")
        if name is None:
            self._more_assertions(doc, ["NAME_NOT_SUPPLIED"])
            return
        taxon = next((v for v in (doc.get("taxonConceptID"), verb.get("taxonConceptID"), verb.get("taxonID")) if v is not None), None)
        taxon = None if taxon is None else str(taxon)
        if not service.is_sensitive(name, taxon):
            return

        # The values the rules read: the interpreted one, and the published one where there
        # is no interpreted one.
        published = verbatim_terms(verb)
        start, _, end = str(occ.get("eventDate") or "").partition("/")
        interpreted = {**doc, "eventDate": start or None, "eventDateEnd": end or None}
        supplied: dict = {"scientificName": name, "taxonConceptID": taxon}
        for term in service.fields():
            if term in SENSITIVE_SOURCES:
                supplied.setdefault(term, java_text(interpreted.get(term)))
        for term in service.fields():
            if supplied.get(term) is not None:
                continue
            value = published.get(term)
            if value is None and term not in INTERPRETED:
                # GBIF's reading of a term, written under the term's own name, when the
                # export has no published value for it: a rule that clears it must see it
                value = doc.get(term)
            if value is not None:
                supplied[term] = java_text(value)
        noted = published.get("dataGeneralizations") is not None or published.get("informationWithheld") is not None

        outcome = service.generalise(source["dataResourceUid"], supplied, noted)
        self._more_assertions(doc, outcome.issues)
        if outcome.sensitive is None:
            return
        self.report.sensitive[outcome.sensitive] += 1

        for term, value in outcome.altered.items():
            # the four fields of the sensitivity record itself are written further down
            if term in INTERPRETED and term in supplied and term not in SENSITIVITY_RECORD:
                if term not in SENSITIVE_ALTERABLE:
                    raise UnsupportedGeneralisation(
                        f"the sensitive data rules of the portal change '{term}', and this converter cannot do that yet: "
                        "it would index the record with the value it has to hide"
                    )
                doc.pop(term, None)
                if value is not None:
                    self._put(doc, term, SENSITIVE_ALTERABLE[term](value))
            where = self._verbatim_name(term)
            if value is None:
                # also when GBIF's reading of the term was written under its own name
                doc.pop(where, None)
                if term not in INTERPRETED:
                    doc.pop(term, None)
            elif published.get(term) is not None and where in doc:
                del doc[where]
                self._put(doc, where, value)

        self._put(doc, "sensitive", outcome.sensitive)
        metres = outcome.generalisation_in_metres
        for field_name, value in (
            ("dataGeneralizations", outcome.data_generalizations),
            ("informationWithheld", outcome.information_withheld),
            ("generalisationInMetres", metres),
            ("generalisationToApplyInMetres", metres),  # la-pipelines writes the same value in both
        ):
            if value is not None:
                self._put(doc, field_name, value)
        for term, value in outcome.original.items():
            if value is not None:
                self._put(doc, f"sensitive_{term}", value)

        for field_name in GRID_FIELDS:
            doc.pop(field_name, None)
        self._grid(doc, doc.get("decimalLatitude"), doc.get("decimalLongitude"))

    def _more_assertions(self, doc: dict, issues: list[str]) -> None:
        if issues:
            self._put(doc, "assertions", list(doc.pop("assertions", [])) + issues)

    def _attribution(self, doc: dict, occ: dict, source: dict, verb: dict) -> None:
        for name in (
            "dataResourceUid", "dataResourceName", "dataProviderUid", "dataProviderName",
            "institutionUid", "institutionName", "collectionUid", "collectionName",
            "dataHubUid", "contentTypes",
        ):  # fmt: skip  (la-pipelines indexes the uids of the hubs, not their names)
            self._put(doc, name, source.get(name))
        if self.collectory is not None:
            # As la-pipelines: the collection the collectory maps the record's codes to, and
            # that collection's institution.
            match = self.collectory.collection(verb.get("institutionCode"), verb.get("collectionCode"))
            for name, value in (match or {}).items():
                self._put(doc, name, value)
            if match is None and verb.get("collectionCode"):
                self.report.unmapped_collections[(verb.get("institutionCode"), verb.get("collectionCode"))] += 1
        self._put(doc, "provenance", source.get("provenance", "Published dataset"))
        # la-pipelines: whether the data resource has default values, not whether one was used
        self._put(doc, "defaultValuesUsed", bool(source.get("defaultValues")))
        # As la-pipelines: the licence the record was published with, by the name of its
        # pattern; a record without one gets the collectory's; and when the attribution map
        # gives none either, the licence GBIF assigned.
        published = str(verb.get("license") or "").strip()
        self._put(doc, "license", (published and licence_name(published)) or source.get("license") or occ.get("license"))


def with_cluster(doc: dict, clusters) -> bool:
    """Write into a document the fields of the cluster it is in; False when it is in none."""
    found = clusters.fields(doc["id"])
    if not found:
        return False
    doc.update(found)
    return True


def verbatim_terms(verb: dict) -> dict:
    """The published terms of a record by their plain name: the columns of `verbatim`, and
    the terms inside `otherTerms`."""
    terms = {term: value for term, value in verb.items() if term not in VERBATIM_KEYS and term != "otherTerms"}
    for uri, value in _json_object(verb.get("otherTerms")).items():
        if uri.startswith(GBIF_INTERNAL_NAMESPACE):
            continue
        term = uri[uri.rfind("/") + 1 :] if uri.startswith("http") else uri
        if term:
            terms.setdefault(term, value)
    return terms


def _unique(values: list) -> list:
    return list(dict.fromkeys(values))


def _json_object(text) -> dict:
    if not text:
        return {}
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def gbif_taxon(occ: dict, checklist: str = "gbif") -> dict | None:
    """The taxon GBIF matched the record to in one checklist, with the names biocache uses.

    The concept is the accepted usage, as in an index built by la-pipelines over the same
    checklist. `scientificName` is the name without authorship.
    """

    def col(name: str):
        return occ.get(f"{checklist}_{name}")

    key = col("acceptedTaxonKey") or col("taxonKey")
    if not key:
        return None
    rank = (col("taxonRank") or "").lower()
    taxon = {
        "taxonConceptID": str(key),
        "taxonKey": str(col("taxonKey") or key),
        "taxonRank": rank,
        "acceptedScientificName": col("acceptedScientificName") or col("scientificName"),
    }
    for linnean in LINNEAN:
        taxon[linnean] = col(linnean)
        taxon[f"{linnean}ID"] = col(f"{linnean}Key")

    canonical = taxon.get(rank) if rank in LINNEAN else None
    if not canonical:
        parts = [col("genericName"), col("specificEpithet"), col("infraspecificEpithet")]
        if parts[0] and parts[1]:
            canonical = " ".join(p for p in parts if p)
    full = taxon["acceptedScientificName"] or ""
    if not canonical:
        canonical = full
    taxon["scientificName"] = canonical
    if canonical and full.startswith(canonical + " "):
        taxon["scientificNameAuthorship"] = full[len(canonical) + 1 :]
    return taxon
