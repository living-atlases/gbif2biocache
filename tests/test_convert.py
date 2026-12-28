from conftest import ATTRIBUTION, real_columns

from gbif2biocache.convert import RULE_COLUMNS, classify_occurrence, classify_verbatim, convert
from gbif2biocache.mapping import OCCURRENCE_SKIP

KINDS = {"field", "rule", "taxonomy", "verbatim", "skipped", "unused"}


def test_convert_an_export(export_dir, schema):
    docs, report = convert(export_dir, ATTRIBUTION, schema)
    docs = list(docs)
    assert len(docs) == 3 == report.docs
    assert report.skipped == {"dataset without a data resource in the attribution map": 1}
    assert {doc["dataResourceUid"] for doc in docs} == {"dr603"}
    assert len({doc["id"] for doc in docs}) == 3
    for doc in docs:
        for name in doc:
            assert schema.resolve(name) is not None, name


def test_convert_limit(export_dir):
    docs, _ = convert(export_dir, ATTRIBUTION, limit=1)
    assert len(list(docs)) == 1


def test_every_column_of_a_real_occurrence_table_is_accounted_for(schema):
    """The 363 columns of a real 1.2.0 export: each is indexed, read by a rule, or left out
    for a stated reason. A column GBIF adds later shows up here as `unused`, not as a silent
    gap."""
    kinds = {name: classify_occurrence(name, schema) for name, _ in real_columns("occurrence")}
    assert len(kinds) == 363
    assert {kind for kind, _ in kinds.values()} <= KINDS
    assert kinds["decimalLatitude"][0] == "field"
    assert kinds["basisOfRecord"] == ("field", "basisOfRecord")
    assert kinds["gbif_taxonKey"][0] == "taxonomy"
    assert kinds["scientificName"][0] == "verbatim"
    assert kinds["eventDateGte"] == ("rule", "eventDate, when the date names its day")
    assert kinds["eventDateLte"][0] == "unused"  # the end of a range is read from eventDate
    assert kinds["recordedBy"][0] == "skipped"
    assert kinds["level1Gid"][0] == "unused"
    # The other checklist's columns are not mixed into the taxonomy.
    assert kinds["za_taxonKey"][0] == "unused"
    assert classify_occurrence("za_taxonKey", schema, checklist="za")[0] == "taxonomy"
    # Every column a rule or a skip names exists in the real table.
    assert set(RULE_COLUMNS) | set(OCCURRENCE_SKIP) - {"country"} <= set(kinds)
    counts = {kind: sum(1 for k, _ in kinds.values() if k == kind) for kind in KINDS}
    assert counts["field"] > 120 and counts["taxonomy"] == 42


def test_every_column_of_a_real_verbatim_table_has_a_field(schema):
    kinds = {name: classify_verbatim(name, schema) for name, _ in real_columns("verbatim")}
    assert len(kinds) == 198
    assert kinds["gbifID"][0] == "skipped"
    assert kinds["scientificName"] == ("field", "raw_scientificName")
    assert kinds["catalogNumber"] == ("field", "catalogNumber")
    assert kinds["projectTitle"] == ("field", "dynamicProperties_projectTitle")
    assert kinds["otherTerms"][0] == "rule"
    for name, (kind, target) in kinds.items():
        if kind == "field":
            assert schema.resolve(target) is not None and schema.writable(target), (name, target)
