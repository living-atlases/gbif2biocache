import csv
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from conftest import ATTRIBUTION, DATASET, OCCURRENCES, VERBATIMS

from gbif2biocache.mapping import (
    DocBuilder,
    Options,
    format_java,
    gbif_taxon,
    point,
    point_step,
    record_uuid,
    sanitize,
)
from gbif2biocache.schema import SolrSchema

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def builder(schema):
    return DocBuilder(schema, ATTRIBUTION, Options(now=NOW))


def build(builder, index):
    occ = OCCURRENCES[index]
    verb = next((v for v in VERBATIMS if v["gbifID"] == occ["gbifID"]), None)
    return builder.build(dict(occ), dict(verb) if verb else None)


def test_identity_and_dates(builder):
    doc = build(builder, 0)
    assert doc["id"] == record_uuid(1001)
    assert uuid.UUID(doc["id"]).version == 5
    assert doc["dynamicProperties_gbifID"] == "1001"
    assert doc["occurrenceID"] == "GCRL:19915"
    assert doc["eventDate"] == "1972-02-18T00:00:00Z"
    assert "eventDateEnd" not in doc  # one day is not a range
    assert (doc["year"], doc["month"], doc["day"], doc["decade"]) == (1972, 2, 18, 1970)
    assert doc["occurrenceYear"] == ["1972-01-01T00:00:00Z"]
    assert doc["firstLoadedDate"] == "2026-12-17T06:47:42Z"  # lastCrawled: no fragmentCreated
    assert doc["lastProcessedDate"] == "2026-11-06T00:02:00Z"
    assert doc["lastLoadDate"] == "2026-12-26T12:00:00Z"


def test_the_same_gbif_id_always_gets_the_same_uuid():
    assert record_uuid(1001) == record_uuid("1001")
    assert record_uuid(1001) == str(uuid.uuid5(uuid.NAMESPACE_URL, "https://www.gbif.org/occurrence/1001"))
    assert record_uuid(1001) != record_uuid(1002)


def test_id_can_be_the_gbif_id(schema):
    doc = build(DocBuilder(schema, ATTRIBUTION, Options(id_mode="gbifid", now=NOW)), 0)
    assert doc["id"] == "1001"


def test_location(builder):
    doc = build(builder, 0)
    assert doc["country"] == "Spain"
    assert doc["countryCode"] == "ES"
    assert doc["lat_long"] == "40.4168,-3.7038"
    assert doc["point-1"] == "40,-4"
    assert doc["point-0.1"] == "40.4,-3.7"
    assert doc["point-0.01"] == "40.42,-3.7"
    assert doc["point-0.02"] == "40.42,-3.7"
    assert doc["point-0.001"] == "40.417,-3.704"
    assert doc["point-0.0001"] == "40.4168,-3.7038"
    assert doc["geodeticDatum"] == "EPSG:4326"
    assert doc["spatiallyValid"] is True
    assert doc["coordinateUncertaintyInMeters"] == 250.0


def test_no_grid_fields_without_usable_coordinates(builder):
    without = build(builder, 1)
    assert "lat_long" not in without and "point-1" not in without
    assert without["spatiallyValid"] is True
    out_of_range = build(builder, 2)
    assert "lat_long" not in out_of_range
    assert out_of_range["spatiallyValid"] is False


def test_taxonomy_from_the_gbif_checklist(builder):
    doc = build(builder, 0)
    assert doc["taxonConceptID"] == "9756166"
    assert doc["scientificName"] == "Vinciguerria attenuata"
    assert doc["scientificNameAuthorship"] == "(Cocco, 1838)"
    assert (doc["taxonRank"], doc["taxonRankID"]) == ("species", 7000)
    assert (doc["kingdom"], doc["kingdomID"]) == ("Animalia", "1")
    assert (doc["family"], doc["familyID"]) == ("Phosichthyidae", "4287")
    assert (doc["species"], doc["speciesID"]) == ("Vinciguerria attenuata", "9756166")
    # As registros.gbif.es has it for this taxon.
    assert doc["names_and_lsid"] == "Vinciguerria attenuata|9756166||Animalia|Phosichthyidae"
    assert doc["common_name_and_lsid"] == "|Vinciguerria attenuata|9756166||Animalia|Phosichthyidae"
    # GBIF's own match is not written apart: no index la-pipelines built for the portal has it
    assert not [name for name in doc if name.startswith("gbif_s_")]
    assert "subspecies" not in doc
    # The default checklist's key (Catalogue of Life) is not the concept.
    assert "7FZ9Q" not in doc.values()


def test_names_and_lsid_of_a_taxon_without_family(builder):
    """As registros.gbif.es has it for the order Cetacea: "Cetacea|733||Animalia|null"."""
    occ = {"gbifID": 5, "datasetKey": DATASET, "gbif_taxonKey": "733", "gbif_taxonRank": "ORDER",
           "gbif_order": "Cetacea", "gbif_orderKey": "733", "gbif_kingdom": "Animalia", "gbif_kingdomKey": "1"}  # fmt: skip
    doc = builder.build(occ, None)
    assert doc["names_and_lsid"] == "Cetacea|733||Animalia|null"
    assert "family" not in doc


def test_subspecies(builder):
    doc = build(builder, 2)
    assert doc["scientificName"] == "Lynx lynx carpathicus"
    assert doc["scientificNameAuthorship"] == "Kratochvíl & Stollmann, 1963"
    assert doc["taxonRankID"] == 8000
    assert doc["subspecies"] == "Lynx lynx carpathicus"
    assert doc["subspeciesID"] == "7193910"
    assert doc["species"] == "Lynx lynx"


def test_record_without_a_match_is_indexed_without_taxonomy(builder):
    doc = build(builder, 1)
    assert "taxonConceptID" not in doc and "scientificName" not in doc
    assert doc["raw_scientificName"] == "Unknown thing"
    assert builder.report.unmatched_taxa == 1


def test_verbatim_terms_follow_the_la_pipelines_rule(builder):
    doc = build(builder, 0)
    # Interpreted terms keep the publisher's value under raw_.
    assert doc["raw_scientificName"] == "Vinciguerria attenuata (Cocco, 1838)"
    assert doc["raw_basisOfRecord"] == "PreservedSpecimen"
    assert doc["raw_countryCode"] == "ES"
    assert doc["basisOfRecord"] == "PRESERVED_SPECIMEN"
    # Terms without an interpreted value go under their own name.
    assert doc["taxonID"] == "urn:lsid:marinespecies.org:taxname:127319"
    assert doc["catalogNumber"] == "GCRL 19915"
    # recordedBy is the verbatim text, not GBIF's list.
    assert doc["recordedBy"] == "NORDA"
    # A term the schema has no field for.
    assert doc["dynamicProperties_projectTitle"] == "Mediterranean fishes"
    # Keys of the export are not terms.
    assert "raw_id" not in doc and doc["id"] != "a-1"


def test_dynamic_properties_and_other_terms(builder):
    doc = build(builder, 0)
    assert doc["dynamicProperties"] == '{"weight in g": "3", "tag": null}'
    assert doc["dynamicProperties_weight_in_g"] == "3"
    assert "dynamicProperties_tag" not in doc
    assert doc["dynamicProperties_recordedByOrcid"] == "0000-0001"
    assert not any("crawl_attempt" in key for key in doc)  # GBIF's internal term
    not_json = build(builder, 1)
    assert not_json["dynamicProperties"] == "not json"


def test_multivalued_and_typed_fields(builder):
    doc = build(builder, 0)
    assert doc["identifiedBy"] == ["A. Pérez", "L. Okafor"]
    assert doc["individualCount"] == "3"  # a string in the biocache schema
    # GBIF's issue of the datum stays; the one of the continent is of a step la-pipelines
    # does not run; the others are la-pipelines' own checks of what the record lacks
    assert doc["assertions"] == [
        "GEODETIC_DATUM_ASSUMED_WGS84", "MISSING_GEODETICDATUM", "MISSING_GEOREFERENCE_DATE",
        "MISSING_GEOREFERENCEDBY", "MISSING_GEOREFERENCEPROTOCOL", "MISSING_GEOREFERENCESOURCES",
        "MISSING_GEOREFERENCEVERIFICATIONSTATUS",
    ]  # fmt: skip
    assert doc["geospatialIssues"] == doc["assertions"]
    assert "taxonomicIssues" not in doc


def test_attribution_and_licence(builder):
    doc = build(builder, 0)
    assert doc["dataResourceUid"] == "dr603"
    assert doc["dataResourceName"] == "Repatriated records"
    assert doc["dataProviderUid"] == "dp2"
    assert doc["institutionUid"] == "in91"
    assert doc["provenance"] == "Published dataset"
    assert doc["defaultValuesUsed"] is False
    assert doc["license"] == "CC-BY-NC 4.0 (Int)"  # the collectory's wins


def test_gbif_licence_when_the_collectory_gives_none(schema):
    attribution = {DATASET: {"dataResourceUid": "dr603"}}
    doc = build(DocBuilder(schema, attribution, Options(now=NOW)), 0)
    assert doc["license"] == "CC_BY_NC_4_0"


def test_record_of_an_unknown_dataset_is_left_out_and_counted(builder):
    assert build(builder, 3) is None
    assert sum(builder.report.skipped.values()) == 1
    assert builder.report.docs == 0


def test_every_field_of_every_document_is_accepted_by_the_schema(builder, schema):
    for index in range(3):
        doc = build(builder, index)
        for name, value in doc.items():
            target = schema.resolve(name)
            assert target is not None and schema.writable(name), name
            assert isinstance(value, list) == target.multi, name
    assert not builder.report.dropped


def test_a_field_the_schema_lacks_is_dropped_and_reported():
    """The check above must be able to fail: with a schema that has no `country`, the value
    is not sent and the report names it."""
    full = SolrSchema.load()
    fields = {name: f for name, f in full.fields.items() if name != "country"}
    builder = DocBuilder(SolrSchema(fields, full.dynamic, full.copy_dests), ATTRIBUTION, Options(now=NOW))
    doc = build(builder, 0)
    assert "country" not in doc
    assert builder.report.dropped["country"] == 1


def test_report_counts_fields(builder):
    for index in range(4):
        build(builder, index)
    report = builder.report.as_dict()
    assert report["docs"] == 3
    assert report["fields"]["id"] == 3
    assert report["fields"]["lat_long"] == 1
    assert report["unmatched_taxa"] == 1


def test_gbif_taxon_prefers_the_accepted_usage():
    occ = {"gbif_taxonKey": "111", "gbif_acceptedTaxonKey": "222", "gbif_taxonRank": "SPECIES",
           "gbif_species": "Aus bus", "gbif_acceptedScientificName": "Aus bus L."}  # fmt: skip
    taxon = gbif_taxon(occ)
    assert taxon["taxonConceptID"] == "222"
    assert taxon["scientificName"] == "Aus bus"
    assert taxon["scientificNameAuthorship"] == "L."
    assert gbif_taxon({"taxonKey": "COL1"}) is None
    assert gbif_taxon({"za_taxonKey": "9", "za_taxonRank": "GENUS", "za_genus": "Aus"}, "za")["taxonConceptID"] == "9"


def test_points_match_java_decimal_format():
    """tests/data/java-points.tsv was written by Java 21 running the same DecimalFormat calls
    as la-pipelines (HALF_UP): value, then #, #.#, #.##, #.###, #.####, then the 0.02 step."""
    rows = list(csv.reader((Path(__file__).parent / "data" / "java-points.tsv").open(), delimiter="\t"))
    assert len(rows) >= 20
    for row in rows:
        value = float(row[0])
        for decimals in range(5):
            assert format_java(value, decimals) == row[1 + decimals], (value, decimals)
        assert point_step(value, value, 0.02).split(",")[0] == row[6], value
    assert point(14.5, -72.5, 0) == "15,-73"


def test_sanitize():
    assert sanitize("weight in g/m²") == "weight_in_g_m_"


@pytest.mark.parametrize(
    ("interval", "gte", "lte", "start", "end"),
    [
        # GBIF gives a year or a month its first and last instant; la-pipelines has no date
        ("1882", "1882-01-01T00:00:00.000", "1882-12-31T23:59:59.999", None, None),
        ("1784-08", "1784-08-01T00:00:00.000", "1784-08-31T23:59:59.999", None, None),
        ("1841-09-16", "1841-09-16T00:00:00.000", "1841-09-16T23:59:59.999", "1841-09-16T00:00:00Z", None),
        ("1990-07-15T14:30", "1990-07-15T14:30:00", "1990-07-15T14:30:00", "1990-07-15T14:30:00Z", None),
        # a range: the end is the start of its last day
        ("2020-06-30/2020-07-13", "2020-06-30T00:00:00.000", "2020-07-13T23:59:59.999",
         "2020-06-30T00:00:00Z", "2020-07-13T00:00:00Z"),
        ("2020-06/2020-07", "2020-06-01T00:00:00.000", "2020-07-31T23:59:59.999", None, None),
    ],
)  # fmt: skip
def test_a_date_needs_its_day_and_an_end_date_needs_a_range(builder, interval, gte, lte, start, end):
    occ = dict(OCCURRENCES[0], eventDate=interval, eventDateGte=gte, eventDateLte=lte)
    doc = builder.build(occ, None)
    assert doc.get("eventDate") == start
    assert doc.get("eventDateEnd") == end
    assert doc["year"] == 1972  # the year does not depend on it


def test_a_portal_without_outlier_layers(schema):
    doc = DocBuilder(schema, ATTRIBUTION, Options(no_outlier_layers=True)).build(OCCURRENCES[0], VERBATIMS[0])
    assert (doc["outlierLayerCount"], doc["distanceFromExpertDistribution"]) == (0, -1.0)
    assert "outlierLayerCount" not in DocBuilder(schema, ATTRIBUTION).build(OCCURRENCES[0], VERBATIMS[0])


def test_a_double_as_java_writes_it():
    from gbif2biocache.mapping import java_double

    # the last three are values of `latLong` in the portal's index
    cases = {40.0: "40.0", -3.25: "-3.25", 0.001: "0.001", 0.000785: "7.85E-4", -0.0008: "-8.0E-4", -2e-05: "-2.0E-5",
             12345678.0: "1.2345678E7", 0.0: "0.0"}  # fmt: skip
    for value, text in cases.items():
        assert java_double(value) == text


def test_the_lineage_of_a_life_stage_goes_inside_it(builder):
    occ = {**OCCURRENCES[0], "lifeStage": "Adult", "lifeStageLineage": ["Adult"]}
    doc = builder.build(occ, None)
    assert doc["lifeStage"] == '{"concept": "Adult", "lineage": ["Adult"]}'
    assert "lifeStageLineage" not in doc  # la-pipelines never writes it


def test_a_life_stage_gbif_read_elsewhere_is_not_indexed(builder):
    occ = {**OCCURRENCES[0], "lifeStage": "Larva", "sex": "Female"}
    doc = builder.build(dict(occ), {"gbifID": occ["gbifID"], "dynamicProperties": "ex-larva", "sex": "hembra"})
    assert "lifeStage" not in doc and doc["sex"] == "FEMALE"


def test_the_hubs_of_a_data_resource_are_indexed_by_uid_only(schema):
    source = {DATASET: {**ATTRIBUTION[DATASET], "dataHubUid": ["dh1"], "dataHubName": ["A hub"]}}
    doc = DocBuilder(schema, source).build(dict(OCCURRENCES[0]), None)
    assert doc["dataHubUid"] == ["dh1"] and "dataHubName" not in doc  # no record of the node has the name


def test_concepts_named_as_the_node_s_vocabulary_files_name_them(schema):
    # The node's la-pipelines keeps the vocabulary files of 2022, where a concept is "Native";
    # GBIF's are "native" since. 11 million records of the node have one.
    occ = {**OCCURRENCES[0], "establishmentMeans": "native", "degreeOfEstablishment": "widespreadInvasive"}
    doc = DocBuilder(schema, ATTRIBUTION, Options(now=NOW)).build(dict(occ), None)
    assert doc["establishmentMeans"] == "Native" and doc["degreeOfEstablishment"] == "WidespreadInvasive"
    doc = DocBuilder(schema, ATTRIBUTION, Options(now=NOW, concept_names="gbif")).build(dict(occ), None)
    assert doc["establishmentMeans"] == "native" and doc["degreeOfEstablishment"] == "widespreadInvasive"


def test_the_country_gbif_could_not_read_has_its_title(schema):
    # "Yugoslavia", "Africa": GBIF's code is ZZ, and la-pipelines writes the title gbif-api gives it
    occ = {**OCCURRENCES[0], "countryCode": "ZZ", "country": None}
    doc = DocBuilder(schema, ATTRIBUTION, Options(now=NOW)).build(dict(occ), None)
    assert doc["countryCode"] == "ZZ" and doc["country"] == "unknown or invalid"


def _with_dates(schema, occ, verb):
    base = {**OCCURRENCES[0], "year": None, "month": None, "day": None, "eventDate": None, "eventDateGte": None, "eventDateLte": None,
            "startDayOfYear": None, "endDayOfYear": None, "issue": []}  # fmt: skip
    return DocBuilder(schema, ATTRIBUTION, Options(now=NOW)).build({**base, **occ}, {"gbifID": OCCURRENCES[0]["gbifID"], **verb})


def test_a_day_zero_leaves_no_date_as_in_la_pipelines_2(schema):
    # 1982, 10, 0 and "1982-10-0": GBIF reads October 1982; production has no date, and both issues
    doc = _with_dates(
        schema,
        {"year": 1982, "month": 10, "eventDate": "1982-10", "eventDateGte": "1982-10-01T00:00:00.000", "eventDateLte": "1982-10-31T23:59:59.999", "issue": ["RECORDED_DATE_INVALID"]},
        {"year": "1982", "month": "10", "day": "0", "eventDate": "1982-10-0"},
    )  # fmt: skip
    assert "year" not in doc and "month" not in doc and "eventDate" not in doc and doc["datePrecision"] == "NOT_SUPPLIED"
    assert {"RECORDED_DATE_INVALID", "RECORDED_DATE_MISMATCH"} <= set(doc["assertions"])
    # the same columns alone: no date, and one issue (GBIF had none)
    doc = _with_dates(
        schema,
        {"year": 1982, "month": 10, "eventDate": "1982-10", "eventDateGte": "1982-10-01T00:00:00.000", "eventDateLte": "1982-10-31T23:59:59.999"},
        {"year": "1982", "month": "10", "day": "0"},
    )  # fmt: skip
    assert "year" not in doc and "RECORDED_DATE_INVALID" in doc["assertions"] and "RECORDED_DATE_MISMATCH" not in doc["assertions"]
    # no year, a month and a day 0, and a text nobody reads ("-0-0"): no date in GBIF either; here the second issue
    doc = _with_dates(schema, {"issue": ["RECORDED_DATE_INVALID"]}, {"month": "0", "day": "0", "eventDate": "-0-0"})
    assert {"RECORDED_DATE_INVALID", "RECORDED_DATE_MISMATCH"} <= set(doc["assertions"])


def test_a_day_zero_beside_a_date_that_reads_gives_that_date(schema):
    # 1997, 7, 0 and "1997-07-01": GBIF keeps July 1997 with both issues; production has the 1st of July and one issue
    doc = _with_dates(
        schema,
        {"year": 1997, "month": 7, "eventDate": "1997-07", "eventDateGte": "1997-07-01T00:00:00.000", "eventDateLte": "1997-07-31T23:59:59.999",
         "issue": ["RECORDED_DATE_INVALID", "RECORDED_DATE_MISMATCH"]},
        {"year": "1997", "month": "7", "day": "0", "eventDate": "1997-07-01"},
    )  # fmt: skip
    assert (doc["year"], doc["month"], doc["day"], doc["datePrecision"]) == (1997, 7, 1, "DAY") and "eventDate" in doc
    assert "RECORDED_DATE_INVALID" in doc["assertions"] and "RECORDED_DATE_MISMATCH" not in doc["assertions"] and "FIRST_OF_MONTH" in doc["assertions"]
    # a month alone in the text
    doc = _with_dates(
        schema,
        {"year": 1989, "month": 7, "eventDate": "1989-07", "eventDateGte": "1989-07-01T00:00:00.000", "eventDateLte": "1989-07-31T23:59:59.999", "issue": ["RECORDED_DATE_INVALID"]},
        {"year": "1989", "month": "7", "day": "0", "eventDate": "1989-07"},
    )  # fmt: skip
    assert doc["year"] == 1989 and "day" not in doc and doc["datePrecision"] == "MONTH" and "RECORDED_DATE_MISMATCH" not in doc["assertions"]
    # and columns that read are left as GBIF has them: 2002 and "2002- -" is the year 2002, with one issue
    doc = _with_dates(
        schema,
        {"year": 2002, "eventDate": "2002", "eventDateGte": "2002-01-01T00:00:00.000", "eventDateLte": "2002-12-31T23:59:59.999", "issue": ["RECORDED_DATE_INVALID"]},
        {"year": "2002", "eventDate": "2002- -"},
    )  # fmt: skip
    assert doc["year"] == 2002 and "RECORDED_DATE_MISMATCH" not in doc["assertions"]
