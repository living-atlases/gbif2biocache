"""Duplicates: which records of the index are the same observation or specimen.

la-pipelines' clustering is a pass over the finished documents of every data resource, not
a rule of one record (`ClusteringPipeline`, a port of GBIF's occurrence clustering):

1. every record gets a few keys (its species with its point and day; its species with each
   of its identifiers, for specimens; its taxon with each type status; its taxon with the
   year and the collector);
2. the records that share a key are candidates, unless they are 50 or more;
3. every two candidates are compared with GBIF's rules (`OccurrenceRelationships.generate`,
   of clustering-gbif 1.0.9, read from the jar la-pipelines links): the same species at the
   same point is a relation, and so on;
4. related candidates form clusters, each cluster has a representative (the most precise
   coordinates, then the most complete date, then the lowest id), and the others are its
   duplicates;
5. a record keeps one relation as a duplicate, and all the relations it is the
   representative of.

The rules are copied as they run, also where they surprise:

- The date never tells two records apart. la-pipelines reads `eventDate` from a part of its
  record where it never is, so both records have the same empty date, and that counts as
  the same date for GBIF's rules. Two records of a species at one point on different days
  are duplicates.
- The institution and collection codes are not read, so catalogue numbers never relate a
  record to another's `otherCatalogNumbers`.
- The coordinates are the document's: the generalised ones for a sensitive record.

What cannot be copied: where a record is a candidate under two keys and they give it two
representatives, la-pipelines keeps whichever its engine hands over first, and the order of
the candidates of a key (which decides the clusters when relations do not chain) is the
engine's too. Here the candidates go in the order of their ids and a record keeps the
relation with the lowest representative id, so a run gives the same answer every time.
"""

from __future__ import annotations

import gzip
import json
import math
import re
import sqlite3
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path

import duckdb

from .mapping import java_double

CUTOFF = 50  # ClusteringPipelineOptions.candidatesCutoff

# The fields of a record in a cluster, besides isInCluster.
FIELDS = ("isRepresentativeOf", "associatedOccurrences", "isDuplicateOf", "duplicateJustification", "duplicateStatus", "duplicateType")

# ClusteringPipeline: ids that give no key, and the kinds of record that get keys by id
KEY_OMIT_IDS = frozenset({"NO APLICA", "NA", "[]", "NO DISPONIBLE", "NO DISPONIBL", "NO NUMBER", "--", "UNKNOWN"})
KEY_SPECIMENS = frozenset({"PRESERVED_SPECIMEN", "MATERIAL_SAMPLE", "LIVING_SPECIMEN", "FOSSIL_SPECIMEN"})

_ID_NOISE = re.compile(r"[-.*,_ :|/\\#%&]")

# RelationshipAssertion.FeatureAssertion, in its order: a justification is written in it
ASSERTIONS = (
    "SAME_ACCEPTED_SPECIES", "SAME_DATE", "NON_CONFLICTING_DATE", "APPROXIMATE_DATE", "DIFFERENT_DATE",
    "SAME_COORDINATES", "WITHIN_200m", "WITHIN_2Km", "NON_CONFLICTING_COORDINATES", "SAME_COUNTRY",
    "NON_CONFLICTING_COUNTRY", "DIFFERENT_COUNTRY", "IDENTIFIERS_OVERLAP", "OTHER_CATALOG_NUMBERS_OVERLAP",
    "SAME_RECORDER_NAME", "SAME_SPECIMEN", "TYPIFICATION_RELATION",
)  # fmt: skip
_ORDER = {name: position for position, name in enumerate(ASSERTIONS)}

# OccurrenceRelationships.generate: any of these sets of reasons makes a relation
PASS = tuple(
    frozenset(reasons)
    for reasons in (
        ("SAME_ACCEPTED_SPECIES", "SAME_COORDINATES", "SAME_DATE"),
        ("SAME_ACCEPTED_SPECIES", "WITHIN_200m", "SAME_DATE"),
        ("SAME_ACCEPTED_SPECIES", "SAME_COORDINATES", "NON_CONFLICTING_DATE", "IDENTIFIERS_OVERLAP"),
        ("SAME_ACCEPTED_SPECIES", "WITHIN_200m", "NON_CONFLICTING_DATE", "IDENTIFIERS_OVERLAP"),
        ("SAME_ACCEPTED_SPECIES", "WITHIN_2Km", "SAME_DATE", "IDENTIFIERS_OVERLAP"),
        ("SAME_ACCEPTED_SPECIES", "WITHIN_2Km", "NON_CONFLICTING_DATE", "IDENTIFIERS_OVERLAP"),
        ("SAME_ACCEPTED_SPECIES", "NON_CONFLICTING_COORDINATES", "SAME_DATE", "IDENTIFIERS_OVERLAP"),
        ("SAME_ACCEPTED_SPECIES", "SAME_COORDINATES", "APPROXIMATE_DATE", "SAME_RECORDER_NAME"),
        ("SAME_ACCEPTED_SPECIES", "WITHIN_2Km", "APPROXIMATE_DATE", "SAME_RECORDER_NAME"),
    )
)
EARTH_RADIUS_KM = 6371.0


def normalize_id(text: str | None) -> str | None:
    """An identifier in capitals and without punctuation, or None when nothing is left."""
    if text is None:
        return None
    return _ID_NOISE.sub("", text.upper()) or None


# OccurrenceRelationships.newIdOmitList: identifiers that say nothing
OMIT_IDS = frozenset(
    {None, "", "[]", "*", "--"}
    | {
        normalize_id(text)
        for text in (
            "NO APLICA", "NA", "NO DISPONIBLE", "NO DISPONIBL", "NO NUMBER", "UNKNOWN", "SN", "ANONYMOUS", "NONE", "s.n.",
            "Unknown s.n.", "Unreadable s.n.", "se kommentar", "inget id", "x", "Anonymous s.n.", "Collector Number: s.n.",
            "No Number", "Anonymous", "None", "No Field Number", "not recorded", "s.l.", "s.c.", "present", "Undef/entomo",
            "s/nº", "undef", "no data",
        )
    }
)  # fmt: skip


class Candidate:
    """What clustering reads of a document (HashKeyOccurrence). Two candidates are the same
    one only when they are the same object, as in la-pipelines."""

    __slots__ = (
        "id", "dataset", "species", "taxon", "name", "type_status", "basis", "lat", "lng", "country", "year", "month",
        "day", "occurrence_id", "field_number", "record_number", "catalog_number", "other_catalog_numbers", "recorded_by",
    )  # fmt: skip

    def __init__(self, **values):
        for name in self.__slots__:
            setattr(self, name, values.get(name))

    @classmethod
    def of(cls, doc: dict) -> Candidate:
        def text(name):
            value = doc.get(name)
            return None if value is None else str(value)

        def texts(name):
            value = doc.get(name)
            if value is None:
                return None
            return [str(item) for item in value] if isinstance(value, list) else [str(value)]

        return cls(
            id=doc["id"], dataset=text("dataResourceUid"), species=text("speciesID"), taxon=text("taxonConceptID"),
            name=text("scientificName"), type_status=texts("typeStatus"), basis=text("basisOfRecord"),
            lat=doc.get("decimalLatitude"), lng=doc.get("decimalLongitude"), country=text("countryCode"),
            year=doc.get("year"), month=doc.get("month"), day=doc.get("day"), occurrence_id=text("occurrenceID"),
            field_number=text("fieldNumber"), record_number=text("recordNumber"), catalog_number=text("catalogNumber"),
            other_catalog_numbers=texts("otherCatalogNumbers"), recorded_by=text("recordedBy"),
        )  # fmt: skip

    def as_dict(self) -> dict:
        return {name: getattr(self, name) for name in self.__slots__}

    def identifiers(self) -> list[str]:
        """OccurrenceFeatures.listIdentifiers. The two identifiers made with the institution
        code are never there: la-pipelines does not give the codes to its candidates."""
        found = [self.occurrence_id, self.field_number, self.record_number, self.catalog_number, *(self.other_catalog_numbers or ())]
        return [value for value in found if value is not None]


def keys(c: Candidate) -> list[str]:
    """The keys a record is a candidate under (ClusteringPipeline's hash keys)."""
    found: list[str] = []
    if c.dataset is None:
        return found
    if c.species and c.basis in KEY_SPECIMENS:
        ids = [c.occurrence_id, c.field_number, c.record_number, c.catalog_number, *(c.other_catalog_numbers or ())]
        kept = dict.fromkeys(value for value in ids if value and value.upper() not in KEY_OMIT_IDS)
        # an id of punctuation alone is the text "null" in la-pipelines' key
        found += [f"{c.species}|{normalize_id(value) or 'null'}" for value in kept]
    if None not in (c.lat, c.lng, c.year, c.month, c.day, c.species):
        found.append(f"{c.species}|{math.floor(c.lat * 1000 + 0.5)}|{math.floor(c.lng * 1000 + 0.5)}|{c.year}|{c.month}|{c.day}")
    if c.taxon and c.type_status is not None:
        found += [f"{c.taxon}|{status}" for status in c.type_status]
    if c.taxon and c.year is not None and c.recorded_by is not None:
        found.append(f"{c.taxon}|{c.year}|[{c.recorded_by}]")
    return found


def _same(a, b) -> bool:
    return a is not None and a == b


def _one_only(a, b) -> bool:
    return (a is None) != (b is None)


def _same_text(a: str, b: str) -> bool:
    """Java's equalsIgnoreCase."""
    return a.upper() == b.upper() or a.lower() == b.lower()


def haversine(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    d_lat, d_lng = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(d_lat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lng / 2) ** 2
    return EARTH_RADIUS_KM * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def relation(a: Candidate, b: Candidate) -> str | None:
    """Why two candidates are related, as GBIF's reasons joined by commas, or None when they
    are not (OccurrenceRelationships.generate)."""
    why: set[str] = set()
    if _same(a.species, b.species):
        why.add("SAME_ACCEPTED_SPECIES")

    shared = {normalize_id(value) for value in a.identifiers()} & {normalize_id(value) for value in b.identifiers()}
    if shared - OMIT_IDS:
        why.add("IDENTIFIERS_OVERLAP")

    # compareCatalogNumbers needs the institution and collection codes, which the candidates
    # of la-pipelines never have: OTHER_CATALOG_NUMBERS_OVERLAP is never found.

    # compareDates: the day is the same, or else the event dates are; and la-pipelines gives
    # every candidate the same empty event date. So the dates are always "the same".
    why.add("SAME_DATE")

    if a.recorded_by is not None and b.recorded_by is not None and _same_text(a.recorded_by, b.recorded_by):
        why.add("SAME_RECORDER_NAME")

    if _same(a.lat, b.lat) and _same(a.lng, b.lng):
        why.add("SAME_COORDINATES")
    elif (a.lat, a.lng, b.lat, b.lng) != (None, None, None, None) and not (_one_only(a.lat, b.lat) and _one_only(a.lng, b.lng)):
        if None not in (a.lat, a.lng, b.lat, b.lng):
            distance = haversine(a.lat, a.lng, b.lat, b.lng)
            if distance <= 0.2:
                why.add("WITHIN_200m")
            if distance <= 2.0:
                why.add("WITHIN_2Km")
    else:
        why.add("NON_CONFLICTING_COORDINATES")

    if _same(a.country, b.country):
        why.add("SAME_COUNTRY")
    elif _one_only(a.country, b.country):
        why.add("NON_CONFLICTING_COUNTRY")
    elif a.country is not None and b.country is not None:
        why.add("DIFFERENT_COUNTRY")

    def has(statuses, wanted: str) -> bool:
        return statuses is not None and any(_same_text(wanted, status) for status in statuses)

    if _same(a.taxon, b.taxon) and has(a.type_status, "HOLOTYPE") and has(b.type_status, "HOLOTYPE"):
        why.add("SAME_SPECIMEN")
    if _same(a.name, b.name) and a.type_status and b.type_status:
        why.add("TYPIFICATION_RELATION")

    related = "SAME_SPECIMEN" in why or "TYPIFICATION_RELATION" in why
    if not related and "DIFFERENT_DATE" not in why and "DIFFERENT_COUNTRY" not in why:
        related = any(reasons <= why for reasons in PASS)
    return ",".join(sorted(why, key=_ORDER.__getitem__)) if related else None


def _decimals(value: float) -> int:
    """RepresentativeRecordUtils.extractNoDecPlaces: counted on Java's text of the number."""
    places = java_double(value).split(".")[1]
    if len(places) > 1:
        return len(places)
    return 0 if places == "0" else 1


def _most(candidates: list[Candidate], score) -> list[Candidate]:
    best = max(score(candidate) for candidate in candidates)
    return [candidate for candidate in candidates if score(candidate) == best]


def representative(cluster: list[Candidate]) -> Candidate:
    """The record that stands for a cluster: the most precise coordinates, then the most
    complete date, then the lowest id (RepresentativeRecordUtils)."""
    best = _most(cluster, lambda c: 0 if c.lat is None or c.lng is None else max(_decimals(c.lat), _decimals(c.lng)))
    if len(best) > 1:
        best = _most(best, lambda c: sum(part is not None for part in (c.year, c.month, c.day)))
    return min(best, key=lambda c: c.id)


def relations(candidates: list[Candidate], cutoff: int = CUTOFF) -> list[tuple[str, str, str, str, str]]:
    """The relations among the candidates of one key, each as (duplicate id, representative
    id, duplicate's data resource, representative's data resource, reasons)
    (ClusteringPipeline.createRelationships)."""
    found: list[tuple[str, str, str, str, str]] = []
    if len(candidates) >= cutoff:
        return found
    pairs = [
        (first, second, why)
        for index, first in enumerate(candidates)
        for second in candidates[index + 1 :]
        if (why := relation(first, second)) is not None
    ]
    # a pair joins every cluster one of its two is in; clusters are never merged
    clusters: list[dict[int, Candidate]] = []
    for first, second, _ in pairs:
        added = False
        for cluster in clusters:
            if id(first) in cluster or id(second) in cluster:
                added = True
                cluster[id(first)], cluster[id(second)] = first, second
        if not added:
            clusters.append({id(first): first, id(second): second})

    for cluster in clusters:
        if len(cluster) >= cutoff:
            continue
        members = list(cluster.values())
        chosen = representative(members)
        rep_id, rep_dataset = chosen.id, chosen.dataset
        for member in members:
            if member.id == chosen.id:
                continue
            why = relation(chosen, member)
            if why is not None:
                found.append((member.id, rep_id, member.dataset, rep_dataset, why))
                continue
            # not related to the representative itself: the first pair that has it decides,
            # and la-pipelines keeps that pair's representative for the members that follow
            pair = next((pair for pair in pairs if pair[0] is member or pair[1] is member), None)
            if pair is not None:
                first, second, why = pair
                rep = min((first, second), key=lambda c: c.id)
                dup = second if rep is first else first
                rep_id, rep_dataset = rep.id, rep.dataset
                found.append((dup.id, rep_id, dup.dataset, rep_dataset, why))
    return found


_FEATURES = """
    n BIGINT, id VARCHAR, dataset VARCHAR, species VARCHAR, taxon VARCHAR, name VARCHAR, type_status VARCHAR[],
    basis VARCHAR, lat DOUBLE, lng DOUBLE, country VARCHAR, year INTEGER, month INTEGER, day INTEGER,
    occurrence_id VARCHAR, field_number VARCHAR, record_number VARCHAR, catalog_number VARCHAR,
    other_catalog_numbers VARCHAR[], recorded_by VARCHAR
"""
_COLUMNS = [part.split()[0] for part in _FEATURES.split(",")]
_BATCH = 50_000


def read_docs(paths: Iterable[str | Path]) -> Iterator[dict]:
    """The documents of the files `convert --out` writes."""
    for path in paths:
        opener = gzip.open if str(path).endswith(".gz") else open
        with opener(path, "rt", encoding="utf-8") as lines:
            for line in lines:
                if line.strip():
                    yield json.loads(line)


def cluster(docs: Iterable[dict], out: str | Path, cutoff: int = CUTOFF, work_dir: str | Path | None = None, memory_gb: float | None = None) -> dict:
    """Find the duplicates among `docs` (every document of the index) and write, for each
    record that is in a cluster, its fields to the file `out`, which `Clusters` reads.

    The keys are grouped on disk, in `work_dir`, so the documents need not fit in memory.
    `memory_gb` is the most memory the database may take (its own default: 80 % of the machine's)."""
    counts = {"records": 0, "keys": 0, "groups": 0, "dropped_groups": 0, "relations": 0, "in_cluster": 0}
    with tempfile.TemporaryDirectory(dir=work_dir) as work:
        db = duckdb.connect(str(Path(work) / "work.duckdb"))
        if memory_gb:
            db.execute(f"SET memory_limit = '{float(memory_gb)}GB'")
        db.execute(f"CREATE TABLE features ({_FEATURES})")
        db.execute("CREATE TABLE keys (key VARCHAR, n BIGINT)")
        db.execute("CREATE TABLE found (dup VARCHAR, rep VARCHAR, dup_dataset VARCHAR, rep_dataset VARCHAR, why VARCHAR)")

        def ingest(table: str, columns: str, rows: list[dict], number: int) -> None:
            if not rows:
                return
            part = Path(work) / f"{table}-{number}.jsonl"
            with open(part, "w", encoding="utf-8") as lines:
                for row in rows:
                    lines.write(json.dumps(row, ensure_ascii=False) + "\n")
            db.execute(f"INSERT INTO {table} SELECT * FROM read_json(?, format='newline_delimited', columns={columns})", [str(part)])
            part.unlink()

        feature_columns = "{" + ", ".join(f"'{part.split()[0]}': '{' '.join(part.split()[1:])}'" for part in _FEATURES.split(",")) + "}"
        feature_rows: list[dict] = []
        key_rows: list[dict] = []
        for number, doc in enumerate(docs):
            candidate = Candidate.of(doc)
            found = keys(candidate)
            counts["records"] += 1
            if not found:
                continue
            feature_rows.append({"n": number, **candidate.as_dict()})
            key_rows += [{"key": key, "n": number} for key in found]
            counts["keys"] += len(found)
            if len(feature_rows) >= _BATCH:
                ingest("features", feature_columns, feature_rows, number)
                ingest("keys", "{'key': 'VARCHAR', 'n': 'BIGINT'}", key_rows, number)
                feature_rows, key_rows = [], []
        ingest("features", feature_columns, feature_rows, -1)
        ingest("keys", "{'key': 'VARCHAR', 'n': 'BIGINT'}", key_rows, -1)

        db.execute("CREATE TABLE sizes AS SELECT key, count(*) AS size FROM keys GROUP BY key HAVING count(*) > 1")
        counts["dropped_groups"] = db.execute("SELECT count(*) FROM sizes WHERE size >= ?", [cutoff]).fetchone()[0]
        cursor = db.cursor()
        cursor.execute(
            f"SELECT k.key, {', '.join('f.' + column for column in _COLUMNS[1:])} FROM keys k JOIN sizes s ON s.key = k.key AND s.size < ? "
            "JOIN features f ON f.n = k.n ORDER BY k.key, f.id, f.n",
            [cutoff],
        )
        pending: list[dict] = []

        def close_group(members: list[Candidate]) -> None:
            counts["groups"] += 1
            for dup, rep, dup_dataset, rep_dataset, why in relations(members, cutoff):
                pending.append({"dup": dup, "rep": rep, "dup_dataset": dup_dataset, "rep_dataset": rep_dataset, "why": why})
                counts["relations"] += 1

        relation_columns = "{'dup': 'VARCHAR', 'rep': 'VARCHAR', 'dup_dataset': 'VARCHAR', 'rep_dataset': 'VARCHAR', 'why': 'VARCHAR'}"
        current, members, part = None, [], 0
        while rows := cursor.fetchmany(_BATCH):
            for row in rows:
                if row[0] != current:
                    if members:
                        close_group(members)
                    current, members = row[0], []
                members.append(Candidate(**dict(zip(_COLUMNS[1:], row[1:]))))
            if len(pending) >= _BATCH:
                part += 1
                ingest("found", relation_columns, pending, part)
                pending.clear()
        if members:
            close_group(members)
        ingest("found", relation_columns, pending, part + 1)

        # A record keeps one relation as a duplicate (here: the lowest representative id),
        # and is in the relations kept by the records it is the representative of.
        db.execute(
            "CREATE TABLE kept AS SELECT DISTINCT ON (dup) dup, rep, dup_dataset, rep_dataset, why FROM found ORDER BY dup, rep, why"
        )
        db.execute(
            """
            CREATE TABLE fields AS
            WITH sides AS (
                SELECT dup AS id, dup, rep, dup_dataset = rep_dataset AS same, why FROM kept
                UNION ALL
                SELECT rep AS id, dup, rep, dup_dataset = rep_dataset AS same, why FROM kept
            )
            SELECT id,
                   bool_or(rep = id) AS is_representative,
                   list_reverse_sort(list(DISTINCT CASE WHEN same THEN 'SAME_DATASET' ELSE 'DIFFERENT_DATASET' END)) AS types,
                   list(DISTINCT dup ORDER BY dup) FILTER (WHERE dup <> id) AS representative_of,
                   min(rep) FILTER (WHERE dup = id) AS duplicate_of,
                   min(why) FILTER (WHERE dup = id) AS why
            FROM sides GROUP BY id
            """
        )
        store = sqlite3.connect(str(out))
        store.execute("DROP TABLE IF EXISTS clusters")
        store.execute("CREATE TABLE clusters (id TEXT PRIMARY KEY, fields TEXT NOT NULL) WITHOUT ROWID")
        cursor.execute("SELECT id, is_representative, types, representative_of, duplicate_of, why FROM fields ORDER BY id")
        while rows := cursor.fetchmany(_BATCH):
            store.executemany("INSERT INTO clusters VALUES (?, ?)", [(row[0], json.dumps(fields_of(*row[1:]))) for row in rows])
            counts["in_cluster"] += len(rows)
        store.commit()
        store.close()
        db.close()
    return counts


def fields_of(is_representative: bool, types: list[str], representative_of, duplicate_of, why) -> dict:
    """The fields of a record in a cluster (IndexRecordToSolrPipeline.addClusteringInfo)."""
    fields: dict = {"isInCluster": True}
    if representative_of:
        fields["isRepresentativeOf"] = list(representative_of)
        fields["associatedOccurrences"] = "|".join(representative_of)
    if duplicate_of is not None:
        fields["isDuplicateOf"] = duplicate_of
        fields["duplicateJustification"] = why.split(",")
        fields["associatedOccurrences"] = duplicate_of  # la-pipelines writes it over the list above
    fields["duplicateStatus"] = "REPRESENTATIVE" if is_representative else "ASSOCIATED"
    fields["duplicateType"] = list(types)
    return fields


class Clusters:
    """The file `cluster` writes: the fields of the records that are in a cluster."""

    def __init__(self, path: str | Path):
        if not Path(path).is_file():
            raise FileNotFoundError(f"{path}: no such file of clusters; `gbif2biocache cluster` writes it")
        self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)

    def fields(self, record_id: str) -> dict:
        row = self.db.execute("SELECT fields FROM clusters WHERE id = ?", (record_id,)).fetchone()
        return json.loads(row[0]) if row else {}

    def __len__(self) -> int:
        return self.db.execute("SELECT count(*) FROM clusters").fetchone()[0]
