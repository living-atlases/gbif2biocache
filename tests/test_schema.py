import hashlib
from datetime import date, datetime, timezone
from importlib import resources

from gbif2biocache.schema import MAX_STRING_BYTES, PINNED_SCHEMA_SHA256, SolrSchema, solr_date

MINI = """<schema name="t" version="1.5">
  <field name="id" type="string" required="true"/>
  <field name="year" type="int"/>
  <field name="depth" type="double"/>
  <field name="flag" type="boolean"/>
  <field name="eventDate" type="date"/>
  <field name="names" type="string" multiValued="true"/>
  <field name="recordedBy" type="string"/>
  <field name="text" type="text" multiValued="true"/>
  <field name="_version_" type="long"/>
  <dynamicField name="raw_*" type="string"/>
  <dynamicField name="*_i" type="int"/>
  <copyField source="recordedBy" dest="text"/>
</schema>"""


def test_the_schema_that_ships_is_the_pinned_one():
    data = resources.files("gbif2biocache").joinpath("data/biocache-schema.xml").read_bytes()
    assert hashlib.sha256(data).hexdigest() == PINNED_SCHEMA_SHA256


def test_pinned_schema_has_the_fields_biocache_service_names(schema):
    for name in ("id", "dataResourceUid", "taxonConceptID", "lat_long", "names_and_lsid", "lft",
                 "firstLoadedDate", "assertions", "point-0.02", "occurrenceYear"):  # fmt: skip
        assert name in schema.fields, name
    assert schema.fields["assertions"].multi
    assert schema.fields["lft"].kind == "int"
    assert schema.fields["eventDate"].kind == "date"


def test_resolve_declared_dynamic_and_unknown():
    schema = SolrSchema.from_xml(MINI)
    assert schema.resolve("year").type == "int"
    assert schema.resolve("raw_anything").type == "string"
    assert schema.resolve("count_i").kind == "int"
    assert schema.resolve("nope") is None


def test_fields_solr_fills_in_are_not_writable():
    schema = SolrSchema.from_xml(MINI)
    assert schema.writable("recordedBy")
    assert not schema.writable("text")  # a copyField target
    assert not schema.writable("_version_")


def test_coerce_by_type():
    schema = SolrSchema.from_xml(MINI)
    f = schema.fields
    assert schema.coerce(f["year"], "1972") == 1972
    assert schema.coerce(f["year"], 1972.0) == 1972
    assert schema.coerce(f["year"], "1972.5") is None
    assert schema.coerce(f["year"], "abc") is None
    assert schema.coerce(f["depth"], "12.5") == 12.5
    assert schema.coerce(f["depth"], float("nan")) is None
    assert schema.coerce(f["flag"], "TRUE") is True
    assert schema.coerce(f["flag"], "maybe") is None
    assert schema.coerce(f["id"], 5) == "5"
    assert schema.coerce(f["id"], "   ") is None
    assert schema.coerce(f["id"], True) == "true"
    assert schema.coerce(f["eventDate"], "1972-02-18") == "1972-02-18T00:00:00Z"


def test_coerce_lists():
    schema = SolrSchema.from_xml(MINI)
    f = schema.fields
    assert schema.coerce(f["names"], ["a", "b", "a", None, ""]) == ["a", "b"]
    assert schema.coerce(f["names"], "a") == ["a"]
    assert schema.coerce(f["names"], []) is None
    # A list into a single-valued string field is joined, as GBIF separates values.
    assert schema.coerce(f["recordedBy"], ["Ana", "Wei"]) == "Ana|Wei"
    assert schema.coerce(f["year"], [1972, 1973]) == 1972


def test_strings_solr_would_refuse_are_dropped():
    schema = SolrSchema.from_xml(MINI)
    assert schema.coerce(schema.fields["id"], "x" * (MAX_STRING_BYTES - 1)) is not None
    assert schema.coerce(schema.fields["id"], "x" * MAX_STRING_BYTES) is None
    assert schema.coerce(schema.fields["id"], "ñ" * (MAX_STRING_BYTES // 2 + 1)) is None


def test_solr_date_formats():
    assert solr_date("2004") == "2004-01-01T00:00:00Z"
    assert solr_date("2004-12") == "2004-12-01T00:00:00Z"
    assert solr_date("2004-12-15") == "2004-12-15T00:00:00Z"
    assert solr_date("2004-12-15T08:34:32") == "2004-12-15T08:34:32Z"
    assert solr_date("2004-12-15T08:34:32.123Z") == "2004-12-15T08:34:32Z"
    assert solr_date("2004-12-15T08:34:32+02:00") == "2004-12-15T06:34:32Z"
    assert solr_date("2004-12-15T08:34-0130") == "2004-12-15T10:04:00Z"
    assert solr_date(date(2004, 12, 15)) == "2004-12-15T00:00:00Z"
    assert solr_date(datetime(2004, 12, 15, 8, 0, tzinfo=timezone.utc)) == "2004-12-15T08:00:00Z"


def test_solr_date_refuses_what_is_not_a_date():
    for bad in ("", "last spring", "2004-13-01", "2004-02-30", "2004-12-15/2004-12-16", None):
        assert solr_date(bad) is None, bad
