"""la-pipelines' own checks. Each case says what the Java does with it."""

from datetime import date, datetime, timezone

import pytest
from conftest import ATTRIBUTION, OCCURRENCES

from gbif2biocache import ala
from gbif2biocache.mapping import DocBuilder, Options

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)


def test_gbif_issues_are_filed_by_the_record_la_pipelines_has_them_on():
    groups = ala.by_group([
        "COORDINATE_PRECISION_INVALID", "RECORDED_DATE_INVALID", "REFERENCES_URI_INVALID",
        "MULTIMEDIA_URI_INVALID", "ELEVATION_MIN_MAX_SWAPPED", "COORDINATE_PRECISION_INVALID",
        # of steps la-pipelines does not run: GRSciColl, the continent, GBIF's taxonomy
        "INSTITUTION_MATCH_NONE", "CONTINENT_DERIVED_FROM_COORDINATES", "TAXON_ID_NOT_FOUND",
        "TAXON_MATCH_FUZZY", "SUSPECTED_NEGATED_LONGITUDE",
    ])  # fmt: skip
    assert groups == {
        "location": ["COORDINATE_PRECISION_INVALID", "ELEVATION_MIN_MAX_SWAPPED"],
        "temporal": ["RECORDED_DATE_INVALID"],
        "basic": ["REFERENCES_URI_INVALID"],
        "multimedia": ["MULTIMEDIA_URI_INVALID"],
    }


@pytest.mark.parametrize(
    ("text", "metres"),
    [("7071", 7071.0), ("30.5", 30.5), ("1.5km", 1500.0), ("100 m".replace(" ", ""), 100.0),
     ("[1,000]", 1000.0), ("10-20m", 20.0), (">300", 300.0), ("100ft", 30.48)],
)  # fmt: skip
def test_a_published_distance_in_metres(text, metres):
    assert ala.parse_distance(text) == pytest.approx(metres)


def test_what_is_not_a_distance():
    with pytest.raises(ValueError):
        ala.parse_distance("about a mile")


@pytest.mark.parametrize(
    ("verb", "metres", "issues"),
    [
        ({"coordinateUncertaintyInMeters": "250"}, 250.0, []),
        ({"coordinateUncertaintyInMeters": "1km"}, 1000.0, []),
        ({"coordinateUncertaintyInMeters": "wide"}, None, ["COORDINATE_UNCERTAINTY_METERS_INVALID"]),
        ({"coordinateUncertaintyInMeters": "0"}, None, ["COORDINATE_UNCERTAINTY_METERS_INVALID"]),
        ({"coordinateUncertaintyInMeters": "6000000"}, None, ["COORDINATE_UNCERTAINTY_METERS_INVALID"]),
        ({}, None, ["COORDINATE_UNCERTAINTY_METERS_INVALID"]),
        ({"coordinateUncertaintyInMeters": "null"}, None, ["COORDINATE_UNCERTAINTY_METERS_INVALID"]),
        # an uncertainty written as a precision: taken, and said
        ({"coordinatePrecision": "7071"}, 7071.0, ["COORDINATE_UNCERTAINTY_METERS_INVALID", "UNCERTAINTY_IN_PRECISION"]),
        ({"coordinatePrecision": "0.001"}, None, ["COORDINATE_UNCERTAINTY_METERS_INVALID"]),
    ],
)
def test_coordinate_uncertainty(verb, metres, issues):
    assert ala.coordinate_uncertainty(verb) == (metres, issues)


def test_location_checks():
    here = {"decimalLatitude": 40.0, "decimalLongitude": -3.0}
    complete = {"geodeticDatum": "WGS84", "georeferencedDate": "2020-05-01", "georeferencedBy": "A",
                "georeferenceProtocol": "p", "georeferenceSources": "s", "georeferenceVerificationStatus": "v"}  # fmt: skip
    assert ala.location_checks(here, complete, date(2026, 12, 27)) == []
    assert ala.location_checks({}, complete) == ["LOCATION_NOT_SUPPLIED"]
    assert ala.location_checks(here, {}) == [
        "MISSING_GEODETICDATUM", "MISSING_GEOREFERENCE_DATE", "MISSING_GEOREFERENCEDBY",
        "MISSING_GEOREFERENCEPROTOCOL", "MISSING_GEOREFERENCESOURCES", "MISSING_GEOREFERENCEVERIFICATIONSTATUS",
    ]  # fmt: skip
    assert ala.location_checks(here, dict(complete, georeferencedBy="NULL")) == ["MISSING_GEOREFERENCEDBY"]
    for unlikely in ("1500-01-01", "2030-01-01"):
        assert ala.location_checks(here, dict(complete, georeferencedDate=unlikely), date(2026, 12, 27)) == [
            "GEOREFERENCED_DATE_UNLIKELY"]  # fmt: skip


def test_temporal_checks():
    assert ala.temporal_checks({}, {}) == ["MISSING_COLLECTION_DATE"]
    assert ala.temporal_checks({"year": 1990, "month": 5, "day": 17}, {"eventDate": "1990-05-17"}) == []
    assert ala.temporal_checks({"year": 1990, "month": 5, "day": 1}, {"year": "1990"}) == ["FIRST_OF_MONTH"]
    assert ala.temporal_checks({"year": 1990, "month": 1}, {"year": "1990"}) == ["FIRST_OF_YEAR"]
    assert ala.temporal_checks({"year": 1900, "month": 1, "day": 1}, {"year": "1900"}) == [
        "FIRST_OF_MONTH", "FIRST_OF_YEAR", "FIRST_OF_CENTURY"]  # fmt: skip
    assert ala.temporal_checks({"year": 1900}, {"year": "1900"}) == ["FIRST_OF_CENTURY"]
    found = {"eventDateGte": "2001-06-10T00:00:00.000", "dateIdentified": "2001-06-09T00:00:00"}
    assert ala.temporal_checks(found, {"eventDate": "2001-06-10"}) == ["ID_PRE_OCCURRENCE"]
    later = {"eventDate": "2001-06-10", "georeferencedDate": "2010-01-01"}
    assert ala.temporal_checks({"eventDateGte": "2001-06-10"}, later) == ["GEOREFERENCE_POST_OCCURRENCE"]
    # a date of a year or a month alone starts on its first day (seen in production: collected
    # 2013-04-19 and identified "2013" has the issue), and a day-first date is read
    assert ala.temporal_checks({"eventDateGte": "2013-04-19T00:00:00", "dateIdentified": "2013"}, {"eventDate": "2013-04-19"}) == ["ID_PRE_OCCURRENCE"]
    assert ala.temporal_checks({"eventDateGte": "2022-11-10T00:00:00", "dateIdentified": "2022-11"}, {"eventDate": "2022-11-10"}) == ["ID_PRE_OCCURRENCE"]
    assert "ID_PRE_OCCURRENCE" not in ala.temporal_checks({"eventDateGte": "2013-01-01T00:00:00", "dateIdentified": "2013"}, {"eventDate": "2013-01-01"})
    assert ala.temporal_checks({"eventDateGte": "2013-04-19", "dateIdentified": "2014"}, {"eventDate": "2013-04-19"}) == []
    for written in ("2021-02", "13/11/2023", "2023"):
        assert ala.temporal_checks({"eventDateGte": "2001-10-04"}, {"eventDate": "2001-10-04", "georeferencedDate": written}) == ["GEOREFERENCE_POST_OCCURRENCE"]
    assert ala.temporal_checks({"eventDateGte": "2001-10-04"}, {"eventDate": "2001-10-04", "georeferencedDate": "2001-10"}) == []


@pytest.mark.parametrize(
    ("interval", "precision"),
    [(None, "NOT_SUPPLIED"), ("1882", "YEAR"), ("1784-08", "MONTH"), ("1841-09-16", "DAY"),
     ("1990-07-15T14:30", "DAY"), ("2020-06-30/2020-07-13", "DAY_RANGE"), ("2020-06/2020-07", "MONTH_RANGE"),
     ("2019/2020", "YEAR_RANGE"), ("2020-06-30T08:00/2020-06-30T10:00", "DAY_RANGE")],
)  # fmt: skip
def test_date_precision(interval, precision):
    assert ala.date_precision(interval) == precision


def test_taxon_checks():
    full = {"taxonRank": "species", "scientificName": "Lynx lynx", "kingdom": "Animalia"}
    match = {"matchType": "exactMatch", "nameType": "SCIENTIFIC"}
    assert ala.taxon_checks(full, match, ["noIssue"], True) == []
    assert ala.taxon_checks({}, None, ["noMatch"]) == ["MISSING_TAXONRANK", "NAME_NOT_SUPPLIED", "TAXON_MATCH_NONE"]
    assert ala.taxon_checks(full, match, ["homonym", "somethingNew"], False) == [
        "UNKNOWN_KINGDOM", "TAXON_HOMONYM", "TAXON_ERROR"]  # fmt: skip
    assert ala.taxon_checks(full, {"matchType": "higherMatch"}, ["questionSpecies"]) == [
        "TAXON_QUESTION_SPECIES", "TAXON_MATCH_HIGHERRANK"]  # fmt: skip
    assert ala.taxon_checks(full, {"matchType": "fuzzyMatch", "nameType": "INFORMAL"}, None) == [
        "TAXON_MATCH_FUZZY", "INVALID_SCIENTIFIC_NAME"]  # fmt: skip


# -- in a document ---------------------------------------------------------------------------


class Names:
    by = "verbatim"

    def __init__(self, taxon, issues):
        self.taxon, self.issues, self.asked = taxon, issues, []

    def match_record(self, verb, hints=None):
        self.asked.append((verb.get("scientificName"), hints))
        return self.taxon, self.issues

    def kingdom_known(self, kingdom):
        return True


def test_the_issues_of_a_document_as_la_pipelines_files_them(schema):
    names = Names({"taxonConceptID": "1", "scientificName": "Lynx", "matchType": "higherMatch", "nameType": "SCIENTIFIC"}, ["noIssue"])
    source = {OCCURRENCES[0]["datasetKey"]: {"dataResourceUid": "dr1", "taxonomyHints": {"kingdom": ["animalia"]}}}
    builder = DocBuilder(schema, source, Options(now=NOW), names)
    occ = dict(OCCURRENCES[0], day=1, issue=["RECORDED_DATE_MISMATCH", "COORDINATE_ROUNDED", "REFERENCES_URI_INVALID", "TAXON_ID_NOT_FOUND"])
    verb = {"gbifID": occ["gbifID"], "eventDate": "1972-02-01", "scientificName": "Lynx sp.", "taxonRank": "genus",
            "geodeticDatum": "WGS84", "georeferencedDate": "1980-01-01", "georeferencedBy": "A", "georeferenceProtocol": "p",
            "georeferenceSources": "s", "georeferenceVerificationStatus": "v", "coordinateUncertaintyInMeters": "30"}  # fmt: skip
    doc = builder.build(occ, verb)
    assert names.asked == [("Lynx sp.", {"kingdom": ["animalia"]})]
    assert doc["geospatialIssues"] == ["COORDINATE_ROUNDED"]
    # the issues of the date, under the name of the taxon's, because the taxon has issues
    assert doc["taxonomicIssues"] == ["RECORDED_DATE_MISMATCH", "FIRST_OF_MONTH", "GEOREFERENCE_POST_OCCURRENCE"]
    assert doc["assertions"] == [
        "RECORDED_DATE_MISMATCH", "FIRST_OF_MONTH", "GEOREFERENCE_POST_OCCURRENCE", "TAXON_MATCH_HIGHERRANK",
        "COORDINATE_ROUNDED", "REFERENCES_URI_INVALID",
    ]  # fmt: skip
    assert (doc["matchType"], doc["nameType"], doc["coordinateUncertaintyInMeters"]) == ("higherMatch", "SCIENTIFIC", 30.0)


def test_values_la_pipelines_has_otherwise(schema):
    builder = DocBuilder(schema, ATTRIBUTION, Options(now=NOW, time_zone="Europe/Madrid"))
    occ = dict(OCCURRENCES[0], occurrenceStatus="DETECTED", continent="EUROPE", isInCluster=True, elevation=480.0,
               elevationAccuracy=0.0, georeferencedBy="original", eventDate="1996-02-16", eventDateGte="1996-02-16T00:00:00.000", year=1996)  # fmt: skip
    doc = builder.build(occ, {"gbifID": occ["gbifID"], "georeferencedBy": "original", "coordinatePrecision": "7071"})
    assert doc["occurrenceStatus"] == "PRESENT"
    assert "continent" not in doc and "CONTINENT_COORDINATE_MISMATCH" not in doc["assertions"]  # the record gave none
    assert doc["isInCluster"] is False
    assert (doc["elevation"], doc["elevationAccuracy"]) == (480.0, 0.0)  # stored under `el*`
    assert "georeferencedBy" not in doc and doc["raw_georeferencedBy"] == "original"
    assert doc["coordinateUncertaintyInMeters"] == 7071.0
    assert doc["datePrecision"] == "DAY"
    # read in the zone la-pipelines runs in: midnight in Madrid is the day before in UTC
    assert doc["eventDate"] == "1996-02-15T23:00:00Z"
    assert doc["occurrenceYear"] == ["1995-12-31T23:00:00Z"]
    # la-pipelines' layers name no continent: the published one of a record with a point is dropped
    with_continent = builder.build(occ, {"gbifID": occ["gbifID"], "continent": "Europa"})
    assert "continent" not in with_continent and "CONTINENT_COORDINATE_MISMATCH" in with_continent["geospatialIssues"]
    no_point = dict(occ, decimalLatitude=None, decimalLongitude=None, countryCode="MA", continent="AFRICA")
    derived = builder.build(no_point, {"gbifID": occ["gbifID"]})
    assert derived["continent"] == "AFRICA" and "CONTINENT_DERIVED_FROM_COUNTRY" in derived["assertions"]


def test_the_continent_of_gbif_when_the_portal_asks_for_it(schema):
    occ = dict(OCCURRENCES[0], continent="EUROPE", issue=["CONTINENT_DERIVED_FROM_COORDINATES", "TAXON_MATCH_FUZZY"])
    doc = DocBuilder(schema, ATTRIBUTION, Options(now=NOW, continent="gbif")).build(occ, {"gbifID": occ["gbifID"]})
    assert doc["continent"] == "EUROPE" and "CONTINENT_DERIVED_FROM_COORDINATES" in doc["geospatialIssues"]
    assert "CONTINENT_COORDINATE_MISMATCH" not in doc["assertions"] and "TAXON_MATCH_FUZZY" not in doc["assertions"]
    doc = DocBuilder(schema, ATTRIBUTION, Options(now=NOW)).build(occ, {"gbifID": occ["gbifID"]})
    assert "continent" not in doc and not [issue for issue in doc["assertions"] if issue.startswith("CONTINENT_")]


def test_the_continent_as_la_pipelines_reads_it():
    point, no_point = True, False
    # with a point: never a continent; the published one is a mismatch, or invalid
    assert ala.continent(None, point, "ES") == (None, [])
    assert ala.continent("Europe", point, "ES") == (None, ["CONTINENT_COORDINATE_MISMATCH"])
    assert ala.continent("EU", point, None) == (None, ["CONTINENT_COORDINATE_MISMATCH"])
    assert ala.continent("Atlantic", point, "ES") == (None, ["CONTINENT_INVALID"])
    assert ala.continent("Asia", point, "PT") == (None, ["CONTINENT_COORDINATE_MISMATCH", "CONTINENT_COUNTRY_MISMATCH"])
    # without one: the published continent, or the one of a country that is in one only
    assert ala.continent(None, no_point, "MA") == ("AFRICA", ["CONTINENT_DERIVED_FROM_COUNTRY"])
    assert ala.continent(None, no_point, "ES") == (None, [])  # Spain is in Europe and in Africa
    assert ala.continent("África", no_point, "ES") == ("AFRICA", [])
    assert ala.continent("América del Sur", no_point, None) == ("SOUTH_AMERICA", [])
    assert ala.continent("Asia", no_point, "MA") == ("ASIA", ["CONTINENT_COUNTRY_MISMATCH"])
    assert ala.continent("Atlantic", no_point, "MA") == ("AFRICA", ["CONTINENT_DERIVED_FROM_COUNTRY", "CONTINENT_INVALID"])
    assert ala.continent("Atlantic", no_point, "ES") == (None, [])  # the issue is lost, as in la-pipelines
    assert ala.continent("n/a", no_point, None) == (None, [])


def test_vocabulary_terms_as_the_portal_holds_them():
    terms = ala.vocabulary_terms({"typeStatus": ["Type", "NotAType"], "sex": "Male", "lifeStage": "Adult"})
    assert terms == {
        "typeStatus": ["TYPE", "NOTATYPE"],
        "sex": "MALE",
        "lifeStage": '{"concept": "Adult", "lineage": ["Adult"]}',
    }
    assert ala.vocabulary_terms({"lifeStage": "Tadpole", "lifeStageLineage": ["Larva", "Tadpole"]}) == {
        "lifeStage": '{"concept": "Tadpole", "lineage": ["Larva", "Tadpole"]}'
    }
    assert ala.vocabulary_terms({"typeStatus": [], "sex": None}) == {}
    # what GBIF read in another term is not what la-pipelines reads
    found = {"sex": "Female", "lifeStage": "Larva"}
    gbif = {"sex_reading": "gbif", "type_reading": "gbif"}
    assert ala.vocabulary_terms(found, {"dynamicProperties": "ex-larva", "sex": " "}, **gbif) == {}
    assert set(ala.vocabulary_terms(found, {"sex": "hembra", "lifeStage": "larva"}, **gbif)) == {"sex", "lifeStage"}
    # and la-pipelines' own reading of the published terms says the same of these
    assert ala.vocabulary_terms(found, {"dynamicProperties": "ex-larva", "sex": " "}) == {"type_status_invalid": False}
    assert ala.vocabulary_terms(found, {"sex": "hembra", "lifeStage": "larva"})["sex"] == "FEMALE"


def test_the_first_instant_of_a_year_as_javas_old_date_classes_give_it():
    from zoneinfo import ZoneInfo

    madrid = ZoneInfo("Europe/Madrid")
    assert ala.first_of_year(2020, madrid).astimezone(timezone.utc).isoformat() == "2019-12-31T23:00:00+00:00"
    assert ala.first_of_year(1905, madrid).astimezone(timezone.utc).isoformat() == "1905-01-01T00:00:00+00:00"  # Madrid kept Greenwich time
    # before 1901 Madrid kept its own mean time, which those classes do not know
    assert ala.first_of_year(1877, madrid).astimezone(timezone.utc).isoformat() == "1876-12-31T23:00:00+00:00"
    assert ala.first_of_year(1877, None).isoformat() == "1877-01-01T00:00:00+00:00"


def test_a_date_written_day_first():
    assert ala.day_first("08/04/2021")[1] == "2021-04-08"
    assert ala.day_first("8-4-2021")[1] == ala.day_first("8.4.2021")[1] == "2021-04-08"
    # what the node has for these three texts
    assert ala.day_first("08/04/2021T10:42:34")[1] == "2021-04-08T10:42:34"
    assert ala.day_first("26/11/2024 12:36:00")[1] == "2024-11-26T12:36"
    assert ala.day_first("21/04/2021") == (datetime(2021, 4, 21), "2021-04-21")
    for text in ("8/1/2024 0:00:00", "02/10/2021 8:29", "31/02/2021", "00/04/1970", "8.4.2021 10:00", "2021-04-08", "01-2021", None):
        assert ala.day_first(text) is None  # the first two: unread in the node too (an hour of one digit)
    assert ala.java_date_text("2012-04-10T00:00:00") == "2012-04-10T00:00"
    assert ala.java_date_text("2012-04-10T00:00:07") == "2012-04-10T00:00:07" and ala.java_date_text(None) is None


def test_dates_gbif_left_unread_are_read_day_first(schema):
    builder = DocBuilder(schema, ATTRIBUTION, Options(now=NOW))
    base = dict(OCCURRENCES[0], modified=None, dateIdentified="2001-06-09T00:00:00", georeferencedDate="2012-04-10T10:30:00")
    occ = dict(base, issue=["MODIFIED_DATE_INVALID", "RECORDED_DATE_INVALID"])
    same_day = f"{occ['day']:02d}/{occ['month']:02d}/{occ['year']}"
    doc = builder.build(occ, {"gbifID": occ["gbifID"], "modified": "08/04/2021T10:42:34", "eventDate": same_day, "day": str(occ["day"]), "month": str(occ["month"]), "year": str(occ["year"])})
    assert doc["modified"] == "2021-04-08T10:42:34" and doc["dateIdentified"] == "2001-06-09T00:00" and doc["georeferencedDate"] == "2012-04-10T10:30"
    assert not {"MODIFIED_DATE_INVALID", "RECORDED_DATE_INVALID"} & set(doc["assertions"])

    # the text, read day first, is another month than the columns: the year they share is left
    # (seen in production: "09/08/1984" beside 1984, 06, 09 has the year alone and the mismatch)
    other = dict(base, year=1984, month=6, day=9, eventDate="1984-06-09", eventDateGte="1984-06-09T00:00:00.000", eventDateLte="1984-06-09T23:59:59.999", issue=["RECORDED_DATE_INVALID"])
    doc = builder.build(other, {"gbifID": occ["gbifID"], "eventDate": "09/08/1984", "year": "1984", "month": "06", "day": "09"})
    assert (doc["year"], doc["datePrecision"]) == (1984, "YEAR") and not {"month", "day", "eventDate"} & set(doc)
    assert "RECORDED_DATE_MISMATCH" in doc["assertions"] and "RECORDED_DATE_INVALID" not in doc["assertions"]
    doc = builder.build(other, {"gbifID": occ["gbifID"], "eventDate": "10/06/1984", "year": "1984", "month": "06", "day": "09"})
    assert (doc["year"], doc["month"], doc["datePrecision"]) == (1984, 6, "MONTH") and "day" not in doc and "eventDate" not in doc

    # GBIF's issue for a day of the year written as a date, which la-pipelines 2 does not read
    ranged = dict(base, year=None, month=None, day=None, eventDate="2015-09-01/2016-08-31", eventDateGte="2015-09-01T00:00:00.000", eventDateLte="2016-08-31T23:59:59.999", issue=["RECORDED_DATE_INVALID"])
    published = {"gbifID": occ["gbifID"], "eventDate": "2015-09-01/2016-08-31", "startDayOfYear": "2015-09-01", "endDayOfYear": "2016-08-31"}
    assert "RECORDED_DATE_INVALID" not in builder.build(ranged, published)["assertions"]
    assert "RECORDED_DATE_INVALID" in builder.build(ranged, dict(published, startDayOfYear="244", endDayOfYear="244"))["assertions"]
    assert "RECORDED_DATE_INVALID" in builder.build(ranged, dict(published, eventDate="sometime in 2015"))["assertions"]

    # no day, month or year columns and nothing read by GBIF: the whole date comes from the text
    unread = dict(base, year=None, month=None, day=None, eventDate=None, eventDateGte=None, eventDateLte=None, issue=["RECORDED_DATE_INVALID"])
    doc = builder.build(unread, {"gbifID": occ["gbifID"], "eventDate": "06/03/1976", "modified": "01/02/1960"})
    assert (doc["year"], doc["month"], doc["day"], doc["eventDate"]) == (1976, 3, 6, "1976-03-06T00:00:00Z")
    assert "RECORDED_DATE_INVALID" not in doc["assertions"] and "modified" not in doc  # GBIF did not flag `modified`: left alone

    # with a time, as GBIF gives one: a single instant (here read in UTC)
    doc = builder.build(dict(unread, higherGeography="Europe|Spain"), {"gbifID": occ["gbifID"], "eventDate": "1/6/2012 14:00:00", "higherGeography": "Europe|Spain"})
    assert (doc["eventDate"], doc["day"], doc["datePrecision"]) == ("2012-06-01T14:00:00Z", 1, "DAY") and "eventDateEnd" not in doc
    assert "higherGeography" not in doc and doc["raw_higherGeography"] == "Europe|Spain"  # as in the node: published only

    # a date that cannot be (too old for `modified`), and a text that is not day first
    doc = builder.build(dict(base, issue=["MODIFIED_DATE_INVALID"]), {"gbifID": occ["gbifID"], "modified": "01/02/1960"})
    assert "modified" not in doc and "MODIFIED_DATE_UNLIKELY" in doc["assertions"] and "MODIFIED_DATE_INVALID" not in doc["assertions"]
    doc = builder.build(dict(base, issue=["MODIFIED_DATE_INVALID"]), {"gbifID": occ["gbifID"], "modified": "8/1/2024 0:00:00"})
    assert "modified" not in doc and "MODIFIED_DATE_INVALID" in doc["assertions"]


def test_sex_as_la_pipelines_2_reads_it():
    # gbif-parsers' SexParser: letters and the two signs alone, then its list of names.
    # The values are the node's own, with what production has for them.
    assert ala.sex(", Macho") == "MALE" and ala.sex(", Macho, Macho") == "MALE" and ala.sex(", macho") == "MALE"
    assert ala.sex(", Hembra") == "FEMALE" and ala.sex(", 0, Hembra") == "FEMALE"
    assert ala.sex(", Hembra, Hembra") is None and ala.sex(", Macho, Hembra") is None  # no such name in the list
    assert ala.sex("♂") == "MALE" and ala.sex("2♂") == "MALE" and ala.sex("m") == "MALE" and ala.sex("♀") == "FEMALE"
    assert ala.sex("hermafrodita") == "HERMAPHRODITE" and ala.sex("female") == "FEMALE"
    assert ala.sex("Indeterminado") is None and ala.sex("N/A") is None and ala.sex(None) is None


def test_type_status_as_la_pipelines_2_reads_it():
    assert ala.type_status("P") == ([], True)  # GBIF's vocabulary reads a paratype here; this parser, nothing
    assert ala.type_status("Paratipo") == (["PARATYPE"], False)
    assert ala.type_status("Holotype of Aus bus L.") == (["HOLOTYPE"], False)
    assert ala.type_status("isotype | I") == (["ISOTYPE"], True)
    assert ala.type_status("Síntipo|SYNTYPE") == (["SYNTYPE"], False)  # the same one twice, once
    assert ala.type_status("") == ([], False) and ala.type_status(None) == ([], False)


def test_the_terms_follow_the_reading_asked_for():
    occ = {"sex": "Indeterminate", "typeStatus": ["Paratype"], "issue": []}
    verb = {"sex": ", Macho", "typeStatus": "P"}
    ours = ala.vocabulary_terms(occ, verb)
    assert ours["sex"] == "MALE" and "typeStatus" not in ours and ours["type_status_invalid"] is True
    gbif = ala.vocabulary_terms(occ, verb, sex_reading="gbif", type_reading="gbif")
    assert gbif["sex"] == "INDETERMINATE" and gbif["typeStatus"] == ["PARATYPE"] and "type_status_invalid" not in gbif
    assert ala.vocabulary_terms(occ, None)["sex"] == "INDETERMINATE"  # no published record: GBIF's is all there is


def test_the_columns_la_pipelines_2_makes_a_date_of():
    assert ala.columns_read("1982", "10", "5") is True and ala.columns_read("1982", "10", None) is True
    assert ala.columns_read("1982", None, None) is True and ala.columns_read("1982.0", "07", " 5 ") is True
    assert ala.columns_read("1982", "10", "0") is False  # GBIF now reads 1982-10 here
    assert ala.columns_read("1900", "1", "0") is False and ala.columns_read("2010", "0", "0") is False
    assert ala.columns_read("2008", "11", "31") is False and ala.columns_read("1993", "2", "29") is False
    assert ala.columns_read("0", "0", "0") is False and ala.columns_read("0", None, None) is None  # all zeros: seen in production
    assert ala.columns_read(None, "0", "0") is False and ala.columns_read(None, "7", None) is False  # no year
    assert ala.columns_read("1982", None, "5") is False  # a day and no month
    assert ala.columns_read("1982", "Julio", None) is None and ala.columns_read("850", None, None) is None  # not judged here
    assert ala.columns_read("1884", "18", None) is None  # production has the year of this one
    assert ala.iso_plain("2001-08-01") == (2001, 8, 1) and ala.iso_plain(" 1989-07 ") == (1989, 7, None) and ala.iso_plain("1994") == (1994, None, None)
    assert ala.iso_plain("1900-01-00") is None and ala.iso_plain("2004-00-00") is None and ala.iso_plain("0000-07-01") is None
    assert ala.iso_plain("1982-10-0") is None and ala.iso_plain("2008-11-31") is None and ala.iso_plain("2001-08-01T10:00") is None and ala.iso_plain(None) is None


def test_every_document_says_which_export_it_comes_from(schema):
    occ = OCCURRENCES[0]
    verb = {"gbifID": occ["gbifID"]}
    doc = DocBuilder(schema, ATTRIBUTION, Options(now=NOW, attempt="223", success_at="2026-12-04T09:41:12.000Z")).build(occ, verb)
    assert (doc["dynamicProperties_gbifAttempt"], doc["dynamicProperties_gbifSuccessAt"]) == ("223", "2026-12-04T09:41:12.000Z")
    doc = DocBuilder(schema, ATTRIBUTION, Options(now=NOW)).build(occ, verb)
    assert "dynamicProperties_gbifAttempt" not in doc and "dynamicProperties_gbifSuccessAt" not in doc
