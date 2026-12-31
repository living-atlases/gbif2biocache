"""The scripts of a run of a whole index (scripts/whole-index): what can be checked without a
SolrCloud, HDFS or the bucket."""

import importlib.util
import json
import os
import py_compile
import sys
import types
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

FOLDER = Path(__file__).resolve().parents[1] / "scripts" / "whole-index"


@pytest.fixture
def script(monkeypatch, tmp_path):
    """Loads a script of the folder as a module, with the folder of the run in a temporary one."""
    monkeypatch.setenv("G2B_WORK", str(tmp_path))
    monkeypatch.syspath_prepend(str(FOLDER))
    for name in ("STOP_AT", "COLLECTION", "SOLR_NODES", "LIVE", "CLUSTERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delitem(sys.modules, "common", raising=False)

    def load(name: str) -> types.ModuleType:
        spec = importlib.util.spec_from_file_location(name.replace("-", "_"), FOLDER / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    return load


def test_every_script_compiles(tmp_path):
    scripts = sorted(FOLDER.glob("*.py"))
    assert len(scripts) == 7
    for path in scripts:
        py_compile.compile(str(path), cfile=str(tmp_path / (path.name + "c")), doraise=True)


def test_only_a_trial_collection_is_written_to(script, monkeypatch):
    common = script("common")
    assert common.trial_collection("g2b-test-2026-12-28") == "g2b-test-2026-12-28"
    for name in ("biocache", "biocache-2026-12-16-15-19", "g2b-test-", "biocache/g2b-test-1", ""):
        with pytest.raises(SystemExit, match="refusing"):
            common.trial_collection(name)
    monkeypatch.setenv("COLLECTION", "biocache")
    with pytest.raises(SystemExit, match="refusing"):
        common.trial_collection()


def test_settings_are_read_from_the_environment(script, monkeypatch, tmp_path):
    common = script("common")
    assert common.work() == tmp_path.resolve()
    with pytest.raises(SystemExit, match="SOLR_NODES is not set"):
        common.solr_nodes()
    monkeypatch.setenv("SOLR_NODES", "http://solr-1:8983/solr/, http://solr-2:8983/solr")
    assert common.solr_nodes() == ["http://solr-1:8983/solr", "http://solr-2:8983/solr"]
    assert common.re_sent("dr1: sent 1234 documents in 3 s") == 1234 and common.re_sent("refused") is None


def test_stopping_by_a_file_or_by_the_time(script, monkeypatch, tmp_path):
    common = script("common")
    assert not common.stopping("03:00")
    monkeypatch.setenv("STOP_AT", "07:45")
    assert [common.stopping(now) for now in ("23:10", "03:00", "07:44", "07:45", "12:00")] == [False, False, False, True, True]
    monkeypatch.delenv("STOP_AT")
    (tmp_path / "STOP").write_text("a node has little disk\n")
    assert common.stopping("03:00")


def test_the_latest_export_that_finished(script):
    resources = script("list-resources")
    files = [
        ("k/2/Occurrence/a.parquet", 10), ("k/2/Occurrence/b.parquet", 5), ("k/2/Occurrence/_SUCCESS", 0),
        ("k/3/Occurrence/a.parquet", 99),  # not finished
        ("k/3/country_splits/Occurrence/ES/a.parquet", 7), ("k/2/Event/a.parquet", 3),
    ]  # fmt: skip
    assert resources.latest_export(files) == (2, 15)
    assert resources.latest_export(files[3:]) is None
    assert resources.latest_export([]) is None


def test_a_big_resource_goes_in_parts_of_much_the_same_weight(script):
    convert_all = script("convert-all")
    files = [("a", 50), ("b", 40), ("c", 30), ("d", 20), ("e", 10)]
    assert sorted(convert_all.groups(files, 299_999, split=300_000, part=200_000)[0]) == ["a", "b", "c", "d", "e"]
    parts = convert_all.groups(files, 500_000, split=300_000, part=200_000)
    assert parts == [["a"], ["b", "e"], ["c", "d"]]  # 50, 50 and 50
    assert len(convert_all.groups(files[:2], 5_000_000, split=300_000, part=200_000)) == 2  # never more parts than files


def test_records_moved_between_the_values_of_a_field(script):
    facets = script("compare-facets")
    assert facets.moved({"a": 5, "b": 3}, {"a": 5, "b": 3}) == ({}, 0)
    off, records = facets.moved({"a": 5, "b": 3}, {"a": 4, "b": 3, "c": 1})
    assert off == {"a": (5, 4), "c": (0, 1)} and records == 1
    assert facets.moved({"a": 5}, {"a": 4})[1] == 1


def test_send_gives_each_file_to_a_node_in_turn_and_notes_it(script, monkeypatch, tmp_path):
    send_all = script("send-all")
    commands = []

    def run(command, **_):
        commands.append(command)
        ok = "bad" not in command[2]
        return types.SimpleNamespace(returncode=0 if ok else 1, stdout="sent 7 documents" if ok else "", stderr="" if ok else "Solr refused")

    monkeypatch.setattr(send_all.subprocess, "run", run)
    monkeypatch.setattr(send_all, "wait_whole", lambda nodes, collection: None)
    monkeypatch.setattr(send_all.time, "sleep", lambda seconds: None)
    nodes, sent = ["http://solr-1:8983/solr", "http://solr-2:8983/solr"], tmp_path / "sent"
    sent.mkdir()
    for name in ("dr1", "dr2", "bad"):
        send_all.taken.add(name)
        send_all.send(name, nodes, "g2b-test-x", sent)

    assert [command[4] for command in commands] == [f"http://solr-{n}:8983/solr/g2b-test-x" for n in (1, 2, 1)]
    assert commands[0][:3] == ["gbif2biocache", "send", str(tmp_path / "docs" / "dr1.jsonl.gz")]
    assert commands[0][5:] == ["--allow-remote", "--replace", "none", "--no-commit"]
    assert json.loads((sent / "dr1.json").read_text()) | {"send_s": 0, "at": ""} == {
        "dr": "dr1", "ok": True, "documents": 7, "send_s": 0, "at": "", "tries": 1}  # fmt: skip
    assert not (sent / "bad.json").exists() and "bad" not in send_all.taken  # left to be sent again
    assert send_all.taken == {"dr1", "dr2"}


def test_a_download_notes_its_attempt_and_success(script, monkeypatch, tmp_path):
    convert_all = script("convert-all")
    listing = (
        "<ListBucketResult><Contents><Key>k/2/Occurrence/_SUCCESS</Key><LastModified>2026-12-04T09:41:12.000Z</LastModified>"
        "<Size>0</Size></Contents><Contents><Key>k/2/Occurrence/a.parquet</Key><LastModified>2026-12-04T09:40:00.000Z</LastModified>"
        "<Size>3</Size></Contents></ListBucketResult>"
    )
    monkeypatch.setattr(convert_all.urllib.request, "urlopen", lambda url, timeout: types.SimpleNamespace(read=lambda: listing.encode()))
    monkeypatch.setattr(convert_all.urllib.request, "urlretrieve", lambda url, path: Path(path).write_bytes(b"abc"))
    folder, size = convert_all.download("k", 2)
    assert (folder, size) == (tmp_path / "exports" / "k" / "2", 3)
    note = json.loads((folder / "_fetched.json").read_text())
    assert note == {"datasetKey": "k", "attempt": "2", "successAt": "2026-12-04T09:41:12.000Z"}


KEY_1, KEY_2, KEY_5 = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222", "55555555-5555-5555-5555-555555555555"


def bucket_xml(*contents: tuple[str, str, int]) -> str:
    """A listing as S3 writes it: in each Contents, Key, LastModified, ETag and Size."""
    return "<ListBucketResult>" + "".join(
        f'<Contents><Key>{key}</Key><LastModified>{modified}</LastModified><ETag>"e"</ETag><Size>{size}</Size>'
        "<StorageClass>STANDARD</StorageClass></Contents>"
        for key, modified, size in contents
    ) + "</ListBucketResult>"  # fmt: skip


def test_the_listing_gives_the_lastmodified_of_each_file(script, monkeypatch):
    resources = script("list-resources")
    text = bucket_xml(
        ("k/2/Occurrence/a.parquet", "2026-12-04T09:40:00.000Z", 10), ("k/2/Occurrence/_SUCCESS", "2026-12-04T09:41:12.000Z", 0),
        ("k/3/country_splits/Occurrence/ES/_SUCCESS", "2026-12-20T01:00:00.000Z", 0),
        ("k/3/Occurrence/a.parquet", "2026-12-20T00:00:00.000Z", 7), ("k/3/Occurrence/_SUCCESS", "2026-12-20T00:30:00.000Z", 0),
    )  # fmt: skip
    monkeypatch.setattr(resources, "get", lambda url, timeout=120, data=None: text.encode())
    files = resources.listing("https://bucket/", "k")
    assert files[1] == ("k/2/Occurrence/_SUCCESS", 0, "2026-12-04T09:41:12.000Z")
    assert resources.latest_export(files) == (3, 7)
    assert resources.success_at(files, 3) == "2026-12-20T00:30:00.000Z"  # not the one of the slice by country
    assert resources.success_at(files, 2) == "2026-12-04T09:41:12.000Z"
    assert resources.success_at(files, 4) is None
    # a listing without LastModified still gives every file, with no time
    monkeypatch.setattr(resources, "get", lambda url, timeout=120, data=None: b"<Contents><Key>k/2/Occurrence/_SUCCESS</Key><Size>0</Size></Contents>")
    assert resources.listing("https://bucket/", "k") == [("k/2/Occurrence/_SUCCESS", 0, None)]


def loaded(attempts=(), successes=(), loaded_at=None, documents=10):
    return {"documents": documents, "attempts": list(attempts), "successes": list(successes), "loadedAt": loaded_at}


def test_the_status_of_a_resource(script):
    status_of = script("list-resources").status_of
    row = {"key": KEY_1, "attempt": 42, "successAt": "2026-12-30T03:12:00.000Z"}
    # no key, no finished export
    assert status_of({"key": None, "attempt": None}, loaded([41]), "attempt") == ("noKey", [])
    assert status_of({"key": KEY_1, "attempt": None}, loaded([41]), "attempt") == ("missing", [])
    # nothing to compare with, or nothing of it in the collection
    assert status_of(row, None, None) == ("available", [])
    assert status_of(row, loaded([41]), None) == ("available", [])
    assert status_of(row, None, "attempt") == ("available", [])
    assert status_of(row, loaded([42], documents=0), "attempt") == ("available", [])
    # by attempt
    assert status_of(row, loaded([41], ["2026-12-30T03:12:00.000Z"]), "attempt") == ("outdated", ["attempt"])
    assert status_of(row, loaded([42], ["2026-12-05T22:06:00.000Z"]), "attempt") == ("outdated", ["reprocessed"])
    assert status_of(row, loaded([42], ["2026-12-30T03:12:00.000Z"]), "attempt") == ("loaded", [])
    assert status_of(row, loaded([42], ["2026-12-30T03:12:00Z"]), "attempt") == ("loaded", [])  # the same second, written otherwise
    assert status_of(row, loaded([42]), "attempt") == ("loaded", [])  # no time to compare
    assert status_of(row, loaded([41, 42], ["2026-12-30T03:12:00.000Z"]), "attempt") == ("outdated", ["attempt"])  # the lowest counts
    # by date: la-pipelines' collections, and resources loaded before the documents said their attempt
    assert status_of(row, loaded(loaded_at="2026-12-28T05:41:13Z"), "date") == ("outdated", ["newer"])
    assert status_of(row, loaded(loaded_at="2026-12-31T05:41:13Z"), "date") == ("loaded", [])
    assert status_of(row, loaded(loaded_at="2026-12-28T05:41:13Z"), "attempt") == ("outdated", ["newer"])
    assert status_of(row, loaded(), "date") == ("loaded", [])


def test_the_status_document_counts_resources_and_records(script):
    resources = script("list-resources")
    counts = {"dr1": 100, "dr2": 50, "dr3": 7, "dr4": 3, "dr5": 20}
    exports = {"dr1": {"attempt": 2, "successAt": "2026-12-04T09:41:12.000Z", "bytes": 15},
               "dr5": {"attempt": 9, "successAt": "2026-12-20T00:30:00.000Z", "bytes": 4}}  # fmt: skip
    in_solr = {"dr1": loaded([2], ["2026-12-04T09:41:12.000Z"], "2026-12-28T05:41:13Z"), "dr5": loaded([8], ["2026-12-01T00:00:00.000Z"], "2026-12-28T05:41:13Z")}
    status = resources.status_document(
        counts, {"dr1": "One", "dr5": "Five"}, {"dr1": KEY_1, "dr2": KEY_2, "dr5": KEY_5}, exports, in_solr, "attempt",
        "http://solr-1:8983/solr/g2b-test-x", "2026-12-31T12:00:00Z",
    )  # fmt: skip
    assert status["syncedAt"] == "2026-12-31T12:00:00Z" and status["collection"] == "http://solr-1:8983/solr/g2b-test-x"
    assert status["comparedBy"] == "attempt"
    assert status["counts"] == {"all": 5, "loaded": 1, "outdated": 1, "available": 0, "missing": 1, "noKey": 2}
    assert status["records"] == {"all": 180, "loaded": 100, "outdated": 20, "available": 0, "missing": 50, "noKey": 10}
    assert [row["dr"] for row in status["resources"]] == ["dr1", "dr2", "dr5", "dr3", "dr4"]
    assert status["resources"][2] == {
        "dr": "dr5", "name": "Five", "key": KEY_5, "records": 20, "attempt": 9, "successAt": "2026-12-20T00:30:00.000Z", "bytes": 4,
        "loadedAttempt": 8, "loadedSuccessAt": "2026-12-01T00:00:00.000Z", "loadedAt": "2026-12-28T05:41:13Z",
        "status": "outdated", "reasons": ["attempt"]}  # fmt: skip
    assert status["resources"][1] == {
        "dr": "dr2", "name": None, "key": KEY_2, "records": 50, "attempt": None, "successAt": None, "bytes": None,
        "loadedAttempt": None, "loadedSuccessAt": None, "loadedAt": None, "status": "missing", "reasons": []}  # fmt: skip
    # without a collection nothing is loaded and every resource with an export is available
    alone = resources.status_document(counts, {}, {"dr1": KEY_1, "dr5": KEY_5}, exports, {}, None, None, "2026-12-31T12:00:00Z")
    assert alone["comparedBy"] is None and alone["collection"] is None
    assert alone["counts"] == {"all": 5, "loaded": 0, "outdated": 0, "available": 2, "missing": 0, "noKey": 3}
    assert all(row["loadedAt"] is None and row["loadedAttempt"] is None for row in alone["resources"])


def portal(collection_answer=None, refuse_attempts=False):
    """A fake of everything list-resources.py reads: the URLs it asked, and get()."""
    asked = []
    detail = {"https://c/ws/dataResource/dr1": {"gbifRegistryKey": KEY_1}, "https://c/ws/dataResource/dr2": {"guid": KEY_2.upper()},
              "https://c/ws/dataResource/dr3": {"guid": "urn:lsid:not-a-key"}}  # fmt: skip
    listings = {
        KEY_1: bucket_xml(("x/2/Occurrence/a.parquet", "2026-12-04T09:40:00.000Z", 10), ("x/2/Occurrence/b.parquet", "2026-12-04T09:40:00.000Z", 5),
                          ("x/2/Occurrence/_SUCCESS", "2026-12-04T09:41:12.000Z", 0)),
        KEY_2: bucket_xml(("x/1/Occurrence/a.parquet", "2026-12-04T09:40:00.000Z", 10)),
    }  # fmt: skip

    def get(url, timeout=120, data=None):
        asked.append((url, data))
        if url.startswith("https://b/occurrences/search"):
            values = [{"fq": f'dataResourceUid:"{uid}"', "count": n} for uid, n in (("dr1", 100), ("dr2", 50), ("dr3", 7), ("dr4", 3))]
            return json.dumps({"facetResults": [{"fieldResult": values}]}).encode()
        if url == "https://c/ws/dataResource":
            return json.dumps([{"uid": f"dr{n}", "name": f"Resource {n}", "uri": f"https://c/ws/dataResource/dr{n}"} for n in (1, 2, 3, 9)]).encode()
        if url in detail:
            return json.dumps(detail[url]).encode()
        if url.startswith("https://bucket/?"):
            return listings[urllib.parse.parse_qs(url.split("?", 1)[1])["prefix"][0].rstrip("/")].encode()
        if url.endswith("/select"):
            if refuse_attempts and "dynamicProperties_gbifAttempt" in data["json.facet"]:
                raise urllib.error.HTTPError(url, 400, "undefined field", {}, None)
            return json.dumps(collection_answer).encode()
        raise AssertionError(url)

    return asked, get


OUT = """[
 {
  "dr": "dr1",
  "key": "11111111-1111-1111-1111-111111111111",
  "attempt": 2,
  "records": 100,
  "bytes": 15
 }
]"""


def test_the_list_for_convert_all_does_not_change(script, monkeypatch, tmp_path):
    resources = script("list-resources")
    asked, get = portal()
    monkeypatch.setattr(resources, "get", get)
    base = ["--collectory", "https://c/ws", "--biocache", "https://b", "--bucket", "https://bucket/"]
    assert resources.main([*base, "--out", str(tmp_path / "a.json")]) == 0
    assert (tmp_path / "a.json").read_text() == OUT
    assert not any(url.endswith("/select") for url, _ in asked)

    asked, get = portal({"response": {"numFound": 0}, "facets": {"count": 0}})
    monkeypatch.setattr(resources, "get", get)
    args = [*base, "--out", str(tmp_path / "b.json"), "--status-out", str(tmp_path / "s.json"), "--collection", "http://solr-1:8983/solr/g2b-test-x/"]
    assert resources.main(args) == 0
    assert (tmp_path / "b.json").read_text() == OUT
    status = json.loads((tmp_path / "s.json").read_text())
    assert status["collection"] == "http://solr-1:8983/solr/g2b-test-x" and status["comparedBy"] == "date"  # an empty collection
    assert [(row["dr"], row["name"], row["status"]) for row in status["resources"]] == [
        ("dr1", "Resource 1", "available"), ("dr2", "Resource 2", "missing"), ("dr3", "Resource 3", "noKey"), ("dr4", None, "noKey")]  # fmt: skip
    assert status["resources"][0]["successAt"] == "2026-12-04T09:41:12.000Z" and status["resources"][1]["key"] == KEY_2


def test_one_facet_query_says_what_the_collection_has(script, monkeypatch, tmp_path):
    resources = script("list-resources")
    answer = {"facets": {"count": 150, "drs": {"buckets": [
        {"val": "dr1", "count": 100, "loadedAt": "2026-12-28T05:41:13Z", "attempts": {"buckets": [{"val": "2", "count": 60}, {"val": "1", "count": 40}]},
         "successes": {"buckets": [{"val": "2026-12-04T09:41:12.000Z", "count": 60}, {"val": "2026-11-01T00:00:00.000Z", "count": 40}]}},
        {"val": "dr7", "count": 50, "loadedAt": 1767159673000, "attempts": {"buckets": []}, "successes": {"buckets": []}},
    ]}}}  # fmt: skip
    asked, get = portal(answer)
    monkeypatch.setattr(resources, "get", get)
    found, compared_by = resources.loaded_per_resource("http://solr-1:8983/solr/g2b-test-x")
    assert compared_by == "attempt"
    assert found["dr1"] == loaded([1, 2], ["2026-11-01T00:00:00.000Z", "2026-12-04T09:41:12.000Z"], "2026-12-28T05:41:13Z", 100)
    assert found["dr7"]["loadedAt"] == "2025-12-31T05:41:13Z"  # milliseconds from an older Solr
    [(url, data)] = asked
    assert url == "http://solr-1:8983/solr/g2b-test-x/select" and data["rows"] == 0
    query = json.loads(data["json.facet"])["drs"]
    assert query["field"] == "dataResourceUid" and query["limit"] == -1
    assert query["facet"] == {"loadedAt": "max(lastLoadDate)",
                              "attempts": {"type": "terms", "field": "dynamicProperties_gbifAttempt", "limit": -1},
                              "successes": {"type": "terms", "field": "dynamicProperties_gbifSuccessAt", "limit": -1}}  # fmt: skip

    # a collection of la-pipelines: no attempts, compared by date; one whose Solr refuses the field, the same
    plain = {"facets": {"count": 100, "drs": {"buckets": [{"val": "dr1", "count": 100, "loadedAt": "2026-12-01T00:00:00Z"}]}}}
    for refuse in (False, True):
        asked, get = portal(plain, refuse_attempts=refuse)
        monkeypatch.setattr(resources, "get", get)
        found, compared_by = resources.loaded_per_resource("http://solr-1:8983/solr/biocache")
        assert compared_by == "date" and found["dr1"]["loadedAt"] == "2026-12-01T00:00:00Z" and len(asked) == 1 + refuse


def test_send_all_knows_convert_all_runs_by_its_pid_file(script, tmp_path):
    common = script("common")
    assert not common.converting()  # no file
    common.converting_file().write_text("not a pid\n")
    assert not common.converting()
    common.converting_file().write_text(f"{os.getpid()}\n")  # this process, alive
    assert common.converting()
    common.converting_file().write_text("999999999\n")  # no such process
    assert not common.converting()
