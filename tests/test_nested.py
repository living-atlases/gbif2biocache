"""The pipelines layout (nested structs) read as the same two flat dicts as the 1.2.0 export."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import duckdb
import pytest

from gbif2biocache import nested
from gbif2biocache.convert import convert
from gbif2biocache.mapping import Options

KEY = "11111111-2222-3333-4444-555555555555"
DWC = "http://rs.tdwg.org/dwc/terms/"
BACKBONE, COL = "d7dddbf4-2cf0-4f39-9b2a-bb099caae36c", "7ddf754f-d193-4cc9-b351-99906754a03b"


def usage(key, name, rank="SPECIES", status=None, generic="Spatula", epithet="clypeata"):
    return {"key": key, "name": name, "rank": rank, "status": status, "genericName": generic,
            "specificEpithet": epithet, "infraspecificEpithet": None, "infragenericEpithet": None}  # fmt: skip


ROW = {
    "identifier": {"internalId": "2001", "firstLoaded": 1700000000000, "issues": {"issueList": []}},
    "basic": {
        "id": "a1", "created": 1760000000000, "basisOfRecord": "PRESERVED_SPECIMEN", "license": "UNSPECIFIED",
        "sex": {"concept": "Female", "lineage": ["Female"]},
        "typeStatus": [{"concept": "Type", "lineage": ["Type"], "tags": []}],
        "geologicalContext": {"bed": "Bed 3"}, "issues": {"issueList": []},
    },  # fmt: skip
    "location": {
        "id": "a1", "countryCode": "ES", "decimalLatitude": 37.1, "decimalLongitude": -6.4,
        "hasGeospatialIssue": False, "biome": "TERRESTRIAL", "minimumDepthInMeters": 2.0,
        "gadm": {"level1Gid": "ESP.1_1", "level1Name": "Andalucía"},
        "issues": {"issueList": ["GEODETIC_DATUM_ASSUMED_WGS84"]},
    },  # fmt: skip
    "temporal": {
        "year": 1978, "month": 10, "day": 14, "datePrecision": "DAY", "dateIdentified": "1995-09-27T06:55",
        "eventDate": {"gte": "1978-10-14T00:00:00.000", "lte": "1978-10-14T23:59:59.999", "interval": "1978-10-14"},
        "issues": {"issueList": []},
    },  # fmt: skip
    "taxon": {"taxonRecords": [
        {"datasetKey": BACKBONE, "usage": usage("2498089", "Anas clypeata Linnaeus, 1758", status="SYNONYM", generic="Anas"),
         "acceptedUsage": usage("8332393", "Spatula clypeata (Linnaeus, 1758)"),
         "classification": [{"key": "1", "name": "Animalia", "rank": "KINGDOM"}, {"key": "212", "name": "Aves", "rank": "CLASS"},
                            {"key": "2986", "name": "Anatidae", "rank": "FAMILY"}],
         "issues": {"issueList": []}},
        {"datasetKey": COL, "usage": usage("VJFBC", "Anas clypeata Linnaeus, 1758", status="SYNONYM"),
         "acceptedUsage": usage("9HKHD", "Spatula clypeata (Linnaeus, 1758)"),
         "classification": [{"key": "N", "name": "Animalia", "rank": "KINGDOM"}],
         "issues": {"issueList": ["SCIENTIFIC_NAME_ID_NOT_FOUND"]}},
    ]},  # fmt: skip
    "grscicoll": {"institutionMatch": {"key": "inst-key"}, "collectionMatch": {"key": "coll-key"},
                  "issues": {"issueList": ["INSTITUTION_MATCH_FUZZY"]}},  # fmt: skip
    "clustering": {"isClustered": True, "issues": {"issueList": []}},
    "verbatim": {"coreTerms": {
        f"{DWC}scientificName": "Anas clypeata", f"{DWC}catalogNumber": "1000A", f"{DWC}country": "ES",
        f"{DWC}footprintWKT": "POINT(-6.4 37.1)", "http://unknown.org/crawlId": "7",
    }},  # fmt: skip
}


def test_a_row_becomes_the_flat_columns():
    occ, verb = nested.flatten(ROW, KEY)
    assert (occ["gbifID"], occ["datasetKey"]) == ("2001", KEY)
    assert occ["basisOfRecord"] == "PRESERVED_SPECIMEN"
    assert (occ["sex"], occ["sexLineage"]) == ("Female", ["Female"])
    assert occ["typeStatus"] == ["Type"]
    assert occ["bed"] == "Bed 3" and occ["level1Gid"] == "ESP.1_1"
    assert (occ["eventDate"], occ["eventDateGte"]) == ("1978-10-14", "1978-10-14T00:00:00.000")
    assert occ["hasGeospatialIssues"] is False and "hasGeospatialIssue" not in occ
    assert (occ["institutionKey"], occ["collectionKey"], occ["isInCluster"]) == ("inst-key", "coll-key", True)
    assert occ["fragmentCreated"] == datetime.fromtimestamp(1700000000, tz=timezone.utc)
    # values this layout has and the flat export does not
    assert (occ["biome"], occ["datePrecision"], occ["minimumDepthInMeters"]) == ("TERRESTRIAL", "DAY", 2.0)
    assert verb == {"scientificName": "Anas clypeata", "catalogNumber": "1000A", "country": "ES",
                    "footprintWKT": "POINT(-6.4 37.1)"}  # fmt: skip


@pytest.mark.parametrize("placeholder", ["UNSPECIFIED", "UNSUPPORTED"])
def test_what_gbif_writes_for_no_licence_is_not_a_licence(placeholder):
    row = dict(ROW, basic=dict(ROW["basic"], license=placeholder))
    assert "license" not in nested.flatten(row, KEY)[0]
    row = dict(ROW, basic=dict(ROW["basic"], license="CC_BY_4_0"))
    assert nested.flatten(row, KEY)[0]["license"] == "CC_BY_4_0"


def test_the_small_differences_between_the_layouts_are_evened_out():
    occ, _ = nested.flatten(ROW, KEY)
    assert "license" not in occ  # UNSPECIFIED on the record: the dataset's licence applies
    assert occ["dateIdentified"] == "1995-09-27T06:55"  # as written; the document drops zero seconds in both layouts
    assert occ["footprintWKT"] == "POINT(-6.4 37.1)"  # handed on as published
    # issues of every struct, then those of the default checklist, as in the flat `issue`
    assert occ["issue"] == ["GEODETIC_DATUM_ASSUMED_WGS84", "INSTITUTION_MATCH_FUZZY", "SCIENTIFIC_NAME_ID_NOT_FOUND"]
    assert occ["taxonomicIssue"] == ["SCIENTIFIC_NAME_ID_NOT_FOUND"]


def test_each_checklist_gets_its_prefix_and_the_accepted_usage():
    occ, _ = nested.flatten(ROW, KEY)
    assert (occ["gbif_taxonKey"], occ["gbif_acceptedTaxonKey"]) == ("2498089", "8332393")
    assert occ["gbif_acceptedScientificName"] == "Spatula clypeata (Linnaeus, 1758)"
    assert (occ["gbif_genericName"], occ["gbif_taxonRank"]) == ("Spatula", "SPECIES")
    assert (occ["gbif_kingdom"], occ["gbif_classKey"], occ["gbif_family"]) == ("Animalia", "212", "Anatidae")
    assert (occ["col_taxonKey"], occ["col_acceptedTaxonKey"]) == ("VJFBC", "9HKHD")
    assert "gbif_taxonomicIssue" not in occ


def test_a_record_without_a_match_keeps_its_issue():
    row = dict(ROW, taxon={"taxonRecords": [{"datasetKey": COL, "usage": None, "issues": {"issueList": ["TAXON_MATCH_NONE"]}}]})
    occ, _ = nested.flatten(row, KEY)
    assert "TAXON_MATCH_NONE" in occ["issue"] and "col_taxonKey" not in occ


@pytest.fixture
def export(tmp_path):
    """An export folder in the pipelines layout, with two records."""
    folder = tmp_path / KEY / "3"
    (folder / "Occurrence").mkdir(parents=True)
    second = json.loads(json.dumps(ROW))
    second["identifier"]["internalId"] = "1999"
    source = tmp_path / "rows.json"
    source.write_text("\n".join(json.dumps(row) for row in (ROW, second)))
    con = duckdb.connect()
    con.execute(f"copy (select * from read_json_auto('{source}')) to '{folder}/Occurrence/part-0.parquet' (format parquet)")
    con.close()
    return folder


def test_the_layout_is_recognised_and_read_in_the_order_of_its_files(export, tmp_path):
    assert nested.is_nested(export) and not nested.is_nested(tmp_path)
    assert nested.dataset_key(export) == KEY
    # a second file, with a name that sorts first
    third = json.loads(json.dumps(ROW))
    third["identifier"]["internalId"] = "3000"
    source = tmp_path / "more.json"
    source.write_text(json.dumps(third))
    con = duckdb.connect()
    con.execute(f"copy (select * from read_json_auto('{source}')) to '{export}/Occurrence/part-0-a.parquet' (format parquet)")
    con.close()
    order = ["3000", "2001", "1999"]  # files by name, rows as they are in each file
    for _ in range(3):
        assert [occ["gbifID"] for occ, _ in nested.read_records(export)] == order
    assert [occ["gbifID"] for occ, _ in nested.read_records(export, limit=2)] == order[:2]


def test_convert_reads_either_layout(export, schema):
    docs, report = convert(export, {KEY: {"dataResourceUid": "dr1"}}, schema, Options(now=datetime(2026, 1, 1, tzinfo=timezone.utc)))
    docs = list(docs)
    assert report.docs == 2 and report.unmatched_taxa == 0
    doc = docs[0]
    assert doc["dynamicProperties_gbifID"] == "2001" and doc["dataResourceUid"] == "dr1"
    assert (doc["taxonConceptID"], doc["scientificName"]) == ("8332393", "Spatula clypeata")
    assert doc["raw_scientificName"] == "Anas clypeata" and doc["catalogNumber"] == "1000A"
    assert doc["country"] == "Spain" and doc["lat_long"] == "37.1,-6.4"
    assert doc["eventDate"] == "1978-10-14T00:00:00Z" and doc["year"] == 1978
    assert doc["firstLoadedDate"] == "2023-11-14T22:13:20Z"
    assert "license" not in doc


def test_the_command_line_takes_the_dataset_key_from_the_path(export, tmp_path):
    from gbif2biocache.cli import main

    out = tmp_path / "docs.jsonl"
    assert main(["convert", str(export), "--data-resource", "dr7", "--out", str(out)]) == 0
    docs = [json.loads(line) for line in out.read_text().splitlines()]
    assert [doc["dataResourceUid"] for doc in docs] == ["dr7", "dr7"]


# -- one country of a global dataset --------------------------------------------------------


def write_rows(folder, rows, tmp_path, name="part-0.parquet"):
    folder.mkdir(parents=True, exist_ok=True)
    source = tmp_path / f"{folder.name}-{name}.json"
    source.write_text("\n".join(json.dumps(row) for row in rows))
    con = duckdb.connect()
    con.execute(f"copy (select * from read_json_auto('{source}')) to '{folder}/{name}' (format parquet)")
    con.close()


def in_country(code, gbif_id):
    row = json.loads(json.dumps(ROW))
    row["location"]["countryCode"] = code
    row["identifier"]["internalId"] = gbif_id
    return row


def test_the_slice_of_a_country_is_read_instead_of_the_whole_dataset(tmp_path):
    attempt = tmp_path / KEY / "238"
    write_rows(attempt / "Occurrence", [in_country("ES", "1"), in_country("PT", "2"), in_country("FR", "3")], tmp_path)
    write_rows(attempt / "country_splits" / "Occurrence" / "ES", [in_country("ES", "1")], tmp_path)
    write_rows(attempt / "country_splits" / "Occurrence" / "PT", [in_country("PT", "2")], tmp_path)
    files, filter_rows = nested.occurrence_files(attempt, ["es"])
    assert [f.split("/")[-3:-1] for f in files] == [["Occurrence", "ES"]] and filter_rows is False
    assert [occ["gbifID"] for occ, _ in nested.read_records(attempt, countries=["ES"])] == ["1"]
    assert [occ["gbifID"] for occ, _ in nested.read_records(attempt, countries=["PT", "ES"])] == ["2", "1"]
    assert len(list(nested.read_records(attempt))) == 3  # no country: the whole dataset


def test_without_a_slice_the_whole_dataset_is_filtered(tmp_path):
    attempt = tmp_path / KEY / "5"
    write_rows(attempt / "Occurrence", [in_country("ES", "1"), in_country("PT", "2"), in_country("FR", "3")], tmp_path)
    write_rows(attempt / "country_splits" / "Occurrence" / "PT", [in_country("PT", "2")], tmp_path)
    # Spain has no slice, so both countries come from the whole dataset
    files, filter_rows = nested.occurrence_files(attempt, ["ES", "PT"])
    assert filter_rows is True and all("/Occurrence/part" in f for f in files)
    assert [occ["gbifID"] for occ, _ in nested.read_records(attempt, countries=["ES", "PT"])] == ["1", "2"]
    assert list(nested.read_records(attempt, countries=["DE"])) == []


def test_an_export_with_only_slices_needs_the_country(tmp_path):
    attempt = tmp_path / KEY / "238"
    write_rows(attempt / "country_splits" / "Occurrence" / "ES", [in_country("ES", "1")], tmp_path)
    assert nested.is_nested(attempt)
    with pytest.raises(nested.NoRecordsForCountry, match="only country slices \\(ES\\).*--country"):
        list(nested.read_records(attempt))
    with pytest.raises(nested.NoRecordsForCountry):
        list(nested.read_records(attempt, countries=["PT"]))
    assert [occ["gbifID"] for occ, _ in nested.read_records(attempt, countries=["ES"])] == ["1"]


def test_the_command_line_converts_one_country_and_marks_the_dataset(tmp_path, capsys):
    from gbif2biocache.cli import main

    attempt = tmp_path / KEY / "5"
    write_rows(attempt / "Occurrence", [in_country("ES", "1"), in_country("PT", "2")], tmp_path)
    out = tmp_path / "docs.jsonl"
    assert main(["convert", str(attempt), "--data-resource", "dr603", "--country", "ES", "--out", str(out)]) == 0
    docs = [json.loads(line) for line in out.read_text().splitlines()]
    assert [doc["dynamicProperties_gbifID"] for doc in docs] == ["1"]
    assert docs[0]["dynamicProperties_gbifDatasetKey"] == KEY and docs[0]["countryCode"] == "ES"
    only_slices = tmp_path / "other" / KEY / "9"
    write_rows(only_slices / "country_splits" / "Occurrence" / "PT", [in_country("PT", "2")], tmp_path)
    assert main(["convert", str(only_slices), "--data-resource", "dr603", "--out", str(out)]) == 1
    assert "--country" in capsys.readouterr().err
