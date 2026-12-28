"""Shared fixtures: the pinned schema, and a small export built with the column names and
types of a real 1.2.0 export (tests/data/*-columns.json), so the tests read what GBIF writes."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from gbif2biocache.schema import SolrSchema

DATA = Path(__file__).parent / "data"
DATASET = "11111111-2222-3333-4444-555555555555"
OTHER_DATASET = "99999999-2222-3333-4444-555555555555"

OCCURRENCES = [
    {
        "gbifID": 1001,
        "datasetKey": DATASET,
        "occurrenceID": "GCRL:19915",
        "catalogNumber": "GCRL 19915",
        "basisOfRecord": "PRESERVED_SPECIMEN",
        "countryCode": "ES",
        "decimalLatitude": 40.4168,
        "decimalLongitude": -3.7038,
        "coordinateUncertaintyInMeters": 250.0,
        "hasGeospatialIssues": False,
        "eventDate": "1972-02-18",
        "eventDateGte": "1972-02-18",
        "eventDateLte": "1972-02-18",
        "year": 1972,
        "month": 2,
        "day": 18,
        "individualCount": 3,
        "recordedBy": ["NORDA"],
        "identifiedBy": ["A. Pérez", "L. Okafor"],
        "license": "CC_BY_NC_4_0",
        "issue": ["GEODETIC_DATUM_ASSUMED_WGS84", "CONTINENT_DERIVED_FROM_COORDINATES"],
        "lastInterpreted": "2026-11-06T00:02:00",
        "lastCrawled": "2026-12-17T06:47:42",
        "kingdom": "Animalia",
        "scientificName": "Vinciguerria attenuata (Cocco, 1838)",
        "taxonKey": "7FZ9Q",
        "gbif_taxonKey": "9756166",
        "gbif_acceptedTaxonKey": "9756166",
        "gbif_scientificName": "Vinciguerria attenuata (Cocco, 1838)",
        "gbif_acceptedScientificName": "Vinciguerria attenuata (Cocco, 1838)",
        "gbif_taxonRank": "SPECIES",
        "gbif_kingdom": "Animalia",
        "gbif_kingdomKey": "1",
        "gbif_phylum": "Chordata",
        "gbif_phylumKey": "44",
        "gbif_order": "Stomiiformes",
        "gbif_orderKey": "1068",
        "gbif_family": "Phosichthyidae",
        "gbif_familyKey": "4287",
        "gbif_genus": "Vinciguerria",
        "gbif_genusKey": "2346827",
        "gbif_species": "Vinciguerria attenuata",
        "gbif_speciesKey": "9756166",
        "gbif_taxonomicIssue": [],
    },
    {
        # No coordinates and no match in the checklist.
        "gbifID": 1002,
        "datasetKey": DATASET,
        "occurrenceID": "obs-2",
        "basisOfRecord": "HUMAN_OBSERVATION",
        "countryCode": "PT",
        "eventDateGte": "2011-05",
        "year": 2011,
        "month": 5,
        "issue": [],
    },
    {
        # A subspecies, and a latitude out of range.
        "gbifID": 1003,
        "datasetKey": DATASET,
        "occurrenceID": "obs-3",
        "basisOfRecord": "HUMAN_OBSERVATION",
        "decimalLatitude": 95.0,
        "decimalLongitude": 10.0,
        "hasGeospatialIssues": True,
        "gbif_taxonKey": "7193910",
        "gbif_acceptedTaxonKey": "7193910",
        "gbif_acceptedScientificName": "Lynx lynx carpathicus Kratochvíl & Stollmann, 1963",
        "gbif_taxonRank": "SUBSPECIES",
        "gbif_genericName": "Lynx",
        "gbif_specificEpithet": "lynx",
        "gbif_infraspecificEpithet": "carpathicus",
        "gbif_kingdom": "Animalia",
        "gbif_kingdomKey": "1",
        "gbif_family": "Felidae",
        "gbif_familyKey": "9703",
        "gbif_genus": "Lynx",
        "gbif_genusKey": "2435240",
        "gbif_species": "Lynx lynx",
        "gbif_speciesKey": "2435240",
    },
    {
        # Of a dataset the attribution map does not know.
        "gbifID": 1004,
        "datasetKey": OTHER_DATASET,
        "occurrenceID": "obs-4",
    },
]

VERBATIMS = [
    {
        "gbifID": 1001,
        "id": "a-1",
        "scientificName": "Vinciguerria attenuata (Cocco, 1838)",
        "basisOfRecord": "PreservedSpecimen",
        "recordedBy": "NORDA",
        "catalogNumber": "GCRL 19915",
        "countryCode": "ES",
        "coordinateUncertaintyInMeters": "250",
        "eventDate": "1972-02-18",
        "taxonID": "urn:lsid:marinespecies.org:taxname:127319",
        "projectTitle": "Mediterranean fishes",
        "dynamicProperties": '{"weight in g": "3", "tag": null}',
        "otherTerms": '{"http://rs.gbif.org/terms/1.0/recordedByOrcid": "0000-0001", '
        '"http://unknown.org/crawl_attempt": "3"}',
    },
    {"gbifID": 1002, "id": "a-2", "scientificName": "Unknown thing", "dynamicProperties": "not json"},
    {"gbifID": 1003, "id": "a-3", "scientificName": "Lynx lynx carpathicus"},
]

ATTRIBUTION = {
    DATASET: {
        "dataResourceUid": "dr603",
        "dataResourceName": "Repatriated records",
        "dataProviderUid": "dp2",
        "institutionUid": "in91",
        "license": "CC-BY-NC 4.0 (Int)",
    }
}


@pytest.fixture(scope="session")
def schema() -> SolrSchema:
    return SolrSchema.load()


def real_columns(table: str) -> list[tuple[str, str]]:
    return [tuple(pair) for pair in json.loads((DATA / f"{table}-1.2.0-columns.json").read_text())]


def write_table(path: Path, table: str, rows: list[dict]) -> None:
    columns = real_columns(table)
    known = {name for name, _ in columns}
    con = duckdb.connect()
    definition = ", ".join(f'"{name}" {kind}' for name, kind in columns)
    con.execute(f"create table t ({definition})")
    for row in rows:
        unknown = set(row) - known
        assert not unknown, f"fixture uses columns a real {table} table does not have: {unknown}"
        names = ", ".join(f'"{name}"' for name in row)
        marks = ", ".join("?" for _ in row)
        con.execute(f"insert into t ({names}) values ({marks})", list(row.values()))
    path.parent.mkdir(parents=True, exist_ok=True)
    con.execute(f"copy t to '{path}' (format parquet)")
    con.close()


@pytest.fixture
def export_dir(tmp_path: Path) -> Path:
    root = tmp_path / "export"
    write_table(root / "occurrence" / "part-0.parquet", "occurrence", OCCURRENCES)
    write_table(root / "verbatim" / "part-0.parquet", "verbatim", VERBATIMS)
    return root
