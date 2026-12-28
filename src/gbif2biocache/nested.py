"""Reading GBIF's pipelines layout (`occurrence` 1.0.0, nested structs) with DuckDB.

This is the layout of `s3://gbif-pipelines-experimental`: `<datasetKey>/<attempt>/Occurrence/`
with one row per record and one struct per part of GBIF's interpretation (`basic`,
`location`, `temporal`, `taxon`...), plus the record as published in `verbatim.coreTerms`.

Each row is turned into the two flat dicts the mapping takes, with the column names of the
flat 1.2.0 export, so both layouts share every rule.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

import duckdb

from .mapping import GBIF_INTERNAL_NAMESPACE

DEFAULT_BATCH = 2000

# The structs of a row that the mapping reads. The others (audubon, dnaDerivedData, image)
# are not read from the file at all.
STRUCTS = ("basic", "location", "temporal", "taxon", "grscicoll", "clustering", "identifier", "verbatim")
MEDIA_STRUCT = "multimedia"  # read only when asked for (the images step)

# Checklists of `taxon.taxonRecords`, by the prefix their columns have in the flat export.
CHECKLISTS = {
    "d7dddbf4-2cf0-4f39-9b2a-bb099caae36c": "gbif",  # GBIF backbone
    "7ddf754f-d193-4cc9-b351-99906754a03b": "col",  # Catalogue of Life
}

# Leaves that are bookkeeping of the struct, not values of the record.
BOOKKEEPING = frozenset({"id", "coreId", "parentId", "created", "issues"})

# Names that differ between the two layouts.
RENAMED = {"hasGeospatialIssue": "hasGeospatialIssues"}

# Terms GBIF hands on as published when it has no interpreted value: the flat export has them
# as columns, here they are only in `verbatim`.
AS_PUBLISHED = ("georeferencedDate", "footprintWKT")


# What GBIF writes when a record has no licence, or one it does not know: neither is a
# licence, so the data resource's own applies.
NOT_A_LICENCE = frozenset({"UNSPECIFIED", "UNSUPPORTED"})

# The checklist whose issues GBIF adds to a record's `issue` (its default one).
DEFAULT_CHECKLIST = "col"

# Structs whose issues GBIF lists in a record's `issue`.
ISSUE_STRUCTS = ("basic", "location", "temporal", "identifier", "grscicoll", "clustering")

DATASET_KEY = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class NoRecordsForCountry(ValueError):
    pass


def _slices(export_dir: str | Path) -> Path:
    return Path(export_dir) / "country_splits" / "Occurrence"


def is_nested(export_dir: str | Path) -> bool:
    """True for an attempt folder with `Occurrence/`, or with only its country slices."""
    root = Path(export_dir)
    return any((root / "Occurrence").glob("*.parquet")) or any(_slices(root).glob("*/*.parquet"))


def occurrence_files(export_dir: str | Path, countries: list[str] | None = None) -> tuple[list[str], bool]:
    """The Parquet files to read, and whether their rows must still be filtered by country.

    With countries, the slices GBIF cuts of large global datasets
    (`country_splits/Occurrence/<CC>/`) when every wanted country has one, and nothing to
    filter; otherwise the whole `Occurrence/`, keeping the rows of those countries."""
    root = Path(export_dir)
    wanted = [country.upper() for country in countries or ()]
    if wanted:
        per_country = [sorted(str(path) for path in (_slices(root) / cc).glob("*.parquet")) for cc in wanted]
        if all(per_country):
            return [path for files in per_country for path in files], False
    whole = sorted(str(path) for path in (root / "Occurrence").glob("*.parquet"))
    if not whole:
        have = sorted(path.name for path in _slices(root).glob("*") if path.is_dir())
        raise NoRecordsForCountry(
            f"{root} has no Occurrence/ folder, only country slices ({', '.join(have) or 'none'}): "
            "give the country with --country"
        )
    return whole, bool(wanted)


def dataset_key(export_dir: str | Path) -> str | None:
    """The dataset key of `<root>/<datasetKey>/<attempt>`: the layout does not repeat it in
    the rows."""
    for part in reversed(Path(export_dir).resolve().parts):
        if DATASET_KEY.match(part):
            return part
    return None


def _moment(millis) -> datetime | None:
    if not isinstance(millis, int) or millis <= 0:
        return None
    return datetime.fromtimestamp(millis / 1000, tz=timezone.utc)


def _spread(struct: dict | None, into: dict) -> None:
    """The values of one struct, under the names the flat export gives them."""
    if not struct:
        return
    for name, value in struct.items():
        if value is None or name in BOOKKEEPING:
            continue
        if isinstance(value, dict):
            if "concept" in value:  # a vocabulary concept, with the path to it
                into[name] = value.get("concept")
                into[f"{name}Lineage"] = value.get("lineage")
            elif name == "eventDate":
                into["eventDate"] = value.get("interval")
                into["eventDateGte"] = value.get("gte")
                into["eventDateLte"] = value.get("lte")
            else:  # gadm, geologicalContext: their own leaves
                _spread(value, into)
        elif isinstance(value, list) and value and all(isinstance(item, dict) and "concept" in item for item in value):
            into[name] = [item["concept"] for item in value if item.get("concept")]  # typeStatus
        elif name == "license" and value in NOT_A_LICENCE:
            continue  # no licence on the record: the dataset's applies
        else:
            into[RENAMED.get(name, name)] = value


def _taxon(record: dict, prefix: str, into: dict) -> None:
    issues = (record.get("issues") or {}).get("issueList")
    if issues:
        into[f"{prefix}_taxonomicIssue"] = issues
    usage = record.get("usage") or {}
    accepted = record.get("acceptedUsage") or usage
    if not usage.get("key"):
        return
    into[f"{prefix}_taxonKey"] = usage.get("key")
    into[f"{prefix}_scientificName"] = usage.get("name")
    into[f"{prefix}_taxonomicStatus"] = usage.get("status")
    into[f"{prefix}_acceptedTaxonKey"] = accepted.get("key")
    into[f"{prefix}_acceptedScientificName"] = accepted.get("name")
    # The concept the mapping indexes is the accepted usage, so its rank and name parts.
    into[f"{prefix}_taxonRank"] = accepted.get("rank")
    for part in ("genericName", "infragenericEpithet", "specificEpithet", "infraspecificEpithet"):
        into[f"{prefix}_{part}"] = accepted.get(part)
    for step in record.get("classification") or ():
        rank = (step.get("rank") or "").lower()
        if rank:
            into[f"{prefix}_{rank}"] = step.get("name")
            into[f"{prefix}_{rank}Key"] = step.get("key")


def flatten(row: dict, key: str | None) -> tuple[dict, dict]:
    """One nested row as (occurrence, verbatim), with the column names of the flat export."""
    occ: dict = {}
    for name in ("basic", "location", "temporal"):
        _spread(row.get(name), occ)

    identifier = row.get("identifier") or {}
    occ["gbifID"] = identifier.get("internalId") or row.get("internalId")
    occ["datasetKey"] = key
    occ["fragmentCreated"] = _moment(identifier.get("firstLoaded"))
    occ["lastInterpreted"] = _moment((row.get("basic") or {}).get("created"))

    grscicoll = row.get("grscicoll") or {}
    occ["institutionKey"] = (grscicoll.get("institutionMatch") or {}).get("key")
    occ["collectionKey"] = (grscicoll.get("collectionMatch") or {}).get("key")
    occ["isInCluster"] = (row.get("clustering") or {}).get("isClustered")
    media = (row.get("multimedia") or {}).get("multimediaItems")
    if media:
        occ["multimediaItems"] = media

    issues: list[str] = []
    for name in ISSUE_STRUCTS:
        for issue in ((row.get(name) or {}).get("issues") or {}).get("issueList") or ():
            if issue not in issues:
                issues.append(issue)
    for record in (row.get("taxon") or {}).get("taxonRecords") or ():
        prefix = CHECKLISTS.get(str(record.get("datasetKey")))
        if prefix:
            _taxon(record, prefix, occ)
    default_issues = occ.get(f"{DEFAULT_CHECKLIST}_taxonomicIssue") or []
    occ["taxonomicIssue"] = default_issues
    occ["issue"] = issues + [issue for issue in default_issues if issue not in issues]

    verb: dict = {}
    for uri, value in ((row.get("verbatim") or {}).get("coreTerms") or {}).items():
        if uri.startswith(GBIF_INTERNAL_NAMESPACE):
            continue
        term = uri[uri.rfind("/") + 1 :] if uri.startswith("http") else uri
        if term and term not in verb:
            verb[term] = value
    for term in AS_PUBLISHED:
        if occ.get(term) is None and verb.get(term):
            occ[term] = verb[term]
    return occ, verb


def read_records(
    export_dir: str | Path,
    batch: int = DEFAULT_BATCH,
    limit: int | None = None,
    countries: list[str] | None = None,
    media: bool = False,
) -> Iterator[tuple[dict, dict]]:
    """Each record of `Occurrence/` as (occurrence, verbatim) dicts; with `countries`, only
    the records of those countries (see `occurrence_files`).

    The order is that of the files by name and of the rows in each file, so the same export
    always gives the same records in the same order without sorting it: a sort of a million
    of these rows takes about 10 GB of memory."""
    key = dataset_key(export_dir)
    files, filter_rows = occurrence_files(export_dir, countries)
    con = duckdb.connect()
    try:
        con.execute("set preserve_insertion_order = true")
        # The rows are taken one thread at a time, in order: more threads read no quicker and
        # each holds its row groups in memory (gigabytes, on a machine of many cores).
        con.execute("set threads = 2")
        described = con.execute("describe select * from read_parquet(?, union_by_name = true)", [files]).fetchall()
        present = {column[0] for column in described}
        structs = STRUCTS + ((MEDIA_STRUCT,) if media and MEDIA_STRUCT in present else ())
        # Each row as JSON text, read back with `json.loads`: the same values as DuckDB's own
        # Python rows (checked on eleven datasets), and 3.6 times quicker for nested rows.
        packed = ", ".join(f"{name} := {name}" for name in structs)
        sql = f"select to_json(struct_pack({packed})) from read_parquet(?, union_by_name = true)"
        params: list = [files]
        if filter_rows:
            sql += " where location.countryCode in (select unnest(?::varchar[]))"
            params.append([country.upper() for country in countries or ()])
        if limit is not None:
            sql += f" limit {int(limit)}"
        cursor = con.execute(sql, params)
        while True:
            rows = cursor.fetchmany(batch)
            if not rows:
                break
            for (text,) in rows:
                yield flatten(json.loads(text), key)
    finally:
        con.close()
