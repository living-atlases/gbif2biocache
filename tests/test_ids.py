"""The ids of an existing index, read from it and kept."""

import pytest
from conftest import ATTRIBUTION, OCCURRENCES

from gbif2biocache import ids
from gbif2biocache.cli import main
from gbif2biocache.mapping import DocBuilder, Options, record_uuid


def test_the_unique_key_is_la_pipelines_own():
    assert ids.key_of("dr320", ["BDBC-L.1 "]) == "dr320|BDBC-L.1"
    assert ids.key_of("dr9", ["MA", " 12 34 "]) == "dr9|MA|12 34"
    assert ids.key_of("dr9", ["MA", " 12 34 "], strip=True) == "dr9|MA|1234"
    assert ids.key_of("dr9", ["", None]) is None  # nothing to name the record by
    assert ids.key_of("dr9", ["MA", " ", "12"]) == "dr9|MA|12"  # a term without a value is left out


class Index:
    """A biocache-service with `size` records per first character of the id."""

    def __init__(self, records):
        self.records, self.calls = records, []

    def __call__(self, **params):
        self.calls.append(params)
        prefix = str(params.get("fq", "id:*")).removeprefix("id:").rstrip("*")
        found = [r for r in self.records if r["uuid"].startswith(prefix)]
        return {"totalRecords": len(found), "occurrences": found[: params["pageSize"]]}


def test_ids_are_read_in_slices_that_fit_one_answer(monkeypatch):
    monkeypatch.setattr(ids, "PAGING_LIMIT", 3)
    records = [{"uuid": f"{a}{b}00", "occurrenceID": f"occ-{a}{b}"} for a in "0a" for b in "0123"]
    records.append({"uuid": "ff00", "otherProperties": {"raw_occurrenceID": " occ-ff "}})  # an interpreted term
    records.append({"uuid": "fe00"})  # no key: cannot be found again
    records.append({"uuid": "fd00", "occurrenceID": "occ-ff"})  # the key of another record
    index = Index(records)
    reading = ids.read(index, "dr1", ["occurrenceID"])
    assert reading.total == reading.seen == 11
    assert len(reading.pairs) == 9 and reading.pairs["dr1|occ-a3"] == "a300"
    assert (reading.without_key, reading.repeated_keys) == (1, 1)
    assert reading.requests == len(index.calls)
    assert all(call["pageSize"] <= 3 for call in index.calls)
    assert index.calls[1]["fl"] == "id,occurrenceID,raw_occurrenceID"


def test_as_few_requests_as_fit():
    index = Index([{"uuid": f"{a}000", "occurrenceID": a} for a in "0123456789abcdef"])
    assert ids.read(index, "dr1", ["occurrenceID"]).requests == 2  # the count, and one answer


def test_an_index_that_holds_records_back_is_an_error(monkeypatch):
    def search(**params):
        return {"totalRecords": 2, "occurrences": [{"uuid": "ab00", "occurrenceID": "x"}] if params["pageSize"] else []}

    with pytest.raises(ids.IncompleteRead):
        ids.read(search, "dr1", ["occurrenceID"])


def test_the_file_of_ids(tmp_path):
    path = tmp_path / "ids.tsv"
    assert ids.write(path, [("dr1|a", "u1"), ("dr1|b\tc", "u2"), ("dr1|d|e", "u3")]) == 2
    assert ids.load(path) == {"dr1|a": "u1", "dr1|d|e": "u3"}


def test_a_record_keeps_the_id_it_has_in_the_portal(schema):
    occ = dict(OCCURRENCES[0])
    known = {"dr603|GCRL:19915": "0000fbc6-f804-44fe-b5ae-1fcb18968466", "dr603|1001": "1111fbc6-f804-44fe-b5ae-1fcb18968466"}
    builder = DocBuilder(schema, ATTRIBUTION, Options(ids=known))
    assert builder.build(occ, {"gbifID": 1001, "occurrenceID": "GCRL:19915"})["id"] == known["dr603|GCRL:19915"]
    # a record the portal does not have: a new id, and it is counted
    assert builder.build(occ, {"gbifID": 1001, "occurrenceID": "new"})["id"] == record_uuid(1001)
    assert builder.report.new_ids == 1
    # a second record with the key of the first would take its place in the index
    builder.build(occ, {"gbifID": 1002, "occurrenceID": " GCRL:19915"})
    assert builder.report.repeated_ids == 1
    # the portal's copy of the resource names its records by the gbifID
    by_gbif_id = DocBuilder(schema, ATTRIBUTION, Options(ids=known, ids_key="gbifid"))
    assert by_gbif_id.build(occ, None)["id"] == known["dr603|1001"]
    # the collectory names other terms
    source = {occ["datasetKey"]: {"dataResourceUid": "dr9", "uniqueKeyTerms": ["institutionCode", "catalogNumber"]}}
    two_terms = DocBuilder(schema, source, Options(ids={"dr9|MA|12": "u-12"}))
    assert two_terms.build(occ, {"gbifID": 1001, "institutionCode": "MA", "catalogNumber": "12"})["id"] == "u-12"


def test_the_command(tmp_path, monkeypatch, capsys):
    index = Index([{"uuid": "ab00", "occurrenceID": "x"}])
    monkeypatch.setattr("gbif2biocache.compare.ws_search", lambda url: index)
    out = tmp_path / "ids.tsv"
    assert main(["ids", "--ws", "http://ws", "--data-resource", "dr1", "--out", str(out)]) == 0
    assert out.read_text() == "dr1|x\tab00\n"
    assert "1 ids of 1 records written" in capsys.readouterr().err


def test_ids_kept_in_a_file_and_read_a_key_at_a_time(tmp_path):
    # A data resource of millions of records: its ids stay on disk instead of in a dict.
    pairs = [("dr1|a", "u1"), ("dr1|b c", "u2"), ("dr1|with\ttab", "u3"), ("", "u4"), ("dr1|é", "u5")]
    stored, plain = tmp_path / "ids.sqlite", tmp_path / "ids.tsv"
    assert ids.store(stored, pairs) == 3
    ids.write(plain, [pair for pair in pairs if pair[0]])
    kept, as_dict = ids.load(stored), ids.load(plain)
    assert isinstance(kept, ids.Stored) and isinstance(as_dict, dict) and len(kept) == 3
    for key, _ in pairs + [("dr1|missing", "")]:
        assert kept.get(key) == as_dict.get(key)
    assert ids.store(stored, [("dr1|a", "u9")]) == 1 and ids.load(stored).get("dr1|b c") is None  # written anew


class Collection:
    """A Solr collection's select, by a cursor: `rows` documents a page, sorted by id."""

    def __init__(self, docs, short: int = 0):
        self.docs, self.short, self.calls = sorted(docs, key=lambda d: d["id"]), short, []

    def __call__(self, query, **params):
        self.calls.append(params)
        start = 0 if params["cursorMark"] == "*" else int(params["cursorMark"])
        page = self.docs[start : start + params["rows"]]
        following = start + len(page)
        return {
            "response": {"numFound": len(self.docs) + self.short, "docs": page},
            "nextCursorMark": str(following) if page else params["cursorMark"],
        }


def test_the_ids_of_the_collection_the_portal_reads_by_a_cursor():
    docs = [{"id": f"u{n:02d}", "occurrenceID": [f"o{n}"]} for n in range(7)]
    docs.append({"id": "u90", "occurrenceID": "interpreted", "raw_occurrenceID": "published"})
    docs.append({"id": "u91"})  # nothing to name it by
    select = Collection(docs)
    reading = ids.Reading()
    pairs = dict(ids.read_solr(select, "dr1", ["occurrenceID"], reading=reading, rows=3))
    assert pairs["dr1|o0"] == "u00" and pairs["dr1|o6"] == "u06" and len(pairs) == 8
    assert pairs["dr1|published"] == "u90"  # the published value, as the conversion's key
    assert reading.seen == 9 and reading.without_key == 1
    assert {call["fq"] for call in select.calls} == {'dataResourceUid:"dr1"'}
    assert all(call["sort"] == "id asc" for call in select.calls) and len(select.calls) == 4


def test_a_short_read_of_the_collection_fails():
    with pytest.raises(ids.IncompleteRead):
        list(ids.read_solr(Collection([{"id": "u1", "occurrenceID": "o1"}], short=1), "dr1", ["occurrenceID"]))


def test_a_record_found_in_the_collection_keeps_its_id(schema):
    """The ids read from the portal's collection, as the conversion takes them: a record found
    keeps its id, any other gets the one derived from its gbifID."""
    occ = dict(OCCURRENCES[0])
    collection = Collection([{"id": "kept-id", "raw_occurrenceID": "GCRL:19915", "occurrenceID": "interpreted"}])
    builder = DocBuilder(schema, ATTRIBUTION, Options(ids=dict(ids.read_solr(collection, "dr603", ["occurrenceID"]))))
    assert builder.build(occ, {"gbifID": 1001, "occurrenceID": "GCRL:19915"})["id"] == "kept-id"
    assert builder.build(occ, {"gbifID": 1001, "occurrenceID": "new"})["id"] == record_uuid(occ["gbifID"])
