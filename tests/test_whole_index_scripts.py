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
    monkeypatch.setenv("IDS_SOURCE", "hdfs://n/{dr}")  # la-pipelines' ids kept, unless a test says otherwise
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


class FakeSolr:
    """The deletes send-all.py asks of a collection, instead of Solr."""

    deleted: list[tuple[str, str]] = []
    fail = False

    def __init__(self, url):
        self.url = url

    def delete_data_resource(self, uid):
        if FakeSolr.fail:
            raise FakeSolr.error(f"cannot reach Solr at {self.url}")
        FakeSolr.deleted.append((self.url, uid))


def state(folder: Path, name: str, attempt=2, ok=True) -> None:
    (folder / "state").mkdir(parents=True, exist_ok=True)
    (folder / "state" / f"{name}.json").write_text(json.dumps({"name": name, "dr": name.split(".")[0], "attempt": attempt, "ok": ok}))


def mark(sent: Path, name: str, attempt=2, ok=True) -> None:
    sent.mkdir(parents=True, exist_ok=True)
    (sent / f"{name}.json").write_text(json.dumps({"dr": name, "attempt": attempt, "ok": ok, "documents": 7}))


class Everything(dict):
    """The documents per data resource of a collection that has some of every one."""

    def __contains__(self, key):
        return True


@pytest.fixture
def sender(script, monkeypatch):
    """send-all.py with Solr, `gbif2biocache send` and the waits faked: the commands it ran."""

    def load(fails=(), documents=None):
        """`documents`: what the collection has of each data resource; by default, of every one."""
        send_all = script("send-all")
        commands = []

        def run(command, **_):
            commands.append(command)
            ok = not any(name in command[2] for name in fails)
            return types.SimpleNamespace(returncode=0 if ok else 1, stdout="sent 7 documents" if ok else "", stderr="" if ok else "Solr refused")

        FakeSolr.deleted, FakeSolr.fail, FakeSolr.error = [], False, send_all.SolrError
        monkeypatch.setattr(send_all.subprocess, "run", run)
        monkeypatch.setattr(send_all, "Solr", FakeSolr)
        monkeypatch.setattr(send_all, "wait_whole", lambda nodes, collection: None)
        monkeypatch.setattr(send_all, "exists", lambda nodes, collection: True)
        monkeypatch.setattr(send_all, "documents_per_resource", lambda nodes, collection: Everything() if documents is None else documents)
        monkeypatch.setattr(send_all.time, "sleep", lambda seconds: None)
        return send_all, commands

    return load


NODES = ["http://solr-1:8983/solr", "http://solr-2:8983/solr"]


def test_send_gives_each_file_to_a_node_in_turn_and_notes_it(sender, tmp_path):
    send_all, commands = sender(fails=("bad",))
    sent = tmp_path / "sent" / "g2b-test-x"
    sent.mkdir(parents=True)
    for name in ("dr1", "dr2", "bad"):
        state(tmp_path, name)
        send_all.taken.add((name, 2, None))
        send_all.send(name, 2, NODES, "g2b-test-x", sent)

    assert [command[4] for command in commands] == [f"http://solr-{n}:8983/solr/g2b-test-x" for n in (1, 2, 1)]
    assert commands[0][:3] == ["gbif2biocache", "send", str(tmp_path / "docs" / "dr1.jsonl.gz")]
    assert commands[0][5:] == ["--allow-remote", "--replace", "none", "--no-commit"]
    assert json.loads((sent / "dr1.json").read_text()) | {"send_s": 0, "at": ""} == {
        "dr": "dr1", "attempt": 2, "successAt": None, "ok": True, "documents": 7, "send_s": 0, "at": "", "tries": 1}  # fmt: skip
    assert not (sent / "bad.json").exists() and ("bad", 2, None) not in send_all.taken  # left to be sent again
    assert send_all.taken == {("dr1", 2, None), ("dr2", 2, None)}
    # the documents of each resource were deleted first, once, on the node its file went to
    assert FakeSolr.deleted == [(f"http://solr-{n}:8983/solr/g2b-test-x", dr) for n, dr in ((1, "dr1"), (2, "dr2"), (1, "bad"))]
    send_all.taken.discard(("bad", 2, None))
    send_all.send("bad", 2, NODES, "g2b-test-x", sent)
    assert len(FakeSolr.deleted) == 3  # not again for its second try


def test_a_file_of_a_newer_attempt_or_dropped_is_not_sent(sender, tmp_path):
    send_all, commands = sender()
    sent = tmp_path / "sent" / "g2b-test-x"
    state(tmp_path, "dr1", attempt=3)  # convert-all did it again from a newer attempt
    send_all.taken.add(("dr1", 2, None))
    send_all.send("dr1", 2, NODES, "g2b-test-x", sent)
    send_all.taken.add(("dr2", 2, None))
    send_all.send("dr2", 2, NODES, "g2b-test-x", sent)  # its state was dropped
    assert commands == [] and FakeSolr.deleted == [] and send_all.taken == set() and send_all.failed == set()


def test_the_parts_of_a_resource_wait_for_its_delete(sender, tmp_path, monkeypatch):
    import threading

    send_all, commands = sender()
    sent = tmp_path / "sent" / "g2b-test-x"
    sent.mkdir(parents=True)
    deleting, release = threading.Event(), threading.Event()

    class SlowSolr(FakeSolr):
        def delete_data_resource(self, uid):
            deleting.set()
            release.wait(10)
            super().delete_data_resource(uid)

    monkeypatch.setattr(send_all, "Solr", SlowSolr)
    for name in ("dr1.p001", "dr1.p002"):
        state(tmp_path, name)
    first = threading.Thread(target=send_all.send, args=("dr1.p001", 2, NODES, "g2b-test-x", sent))
    first.start()
    assert deleting.wait(10)
    second = threading.Thread(target=send_all.send, args=("dr1.p002", 2, NODES, "g2b-test-x", sent))
    second.start()
    second.join(0.3)
    assert second.is_alive() and commands == []  # nothing of dr1 is sent while its delete runs
    release.set()
    first.join(10)
    second.join(10)
    assert len(commands) == 2 and [uid for _, uid in FakeSolr.deleted] == ["dr1"]


def test_a_second_run_goes_on_without_deleting_again(sender, tmp_path):
    send_all, commands = sender()
    sent = tmp_path / "sent" / "g2b-test-x"
    mark(sent, "dr1.p001")  # sent by an earlier run, of this attempt
    mark(sent, "dr10")  # another resource: not one of dr1's
    state(tmp_path, "dr1.p002")
    send_all.send("dr1.p002", 2, NODES, "g2b-test-x", sent)
    assert len(commands) == 1 and FakeSolr.deleted == []

    send_all, commands = sender()
    (sent / "dr1.p002.json").unlink()  # the one just sent
    mark(sent, "dr1.p001", attempt=1)  # of an older attempt: the resource starts again
    send_all.send("dr1.p002", 2, NODES, "g2b-test-x", sent)
    assert len(commands) == 1 and [uid for _, uid in FakeSolr.deleted] == ["dr1"]

    send_all, commands = sender()
    (sent / "dr1.p002.json").unlink()
    mark(sent, "dr1.p001", ok=False)  # it failed: does not count
    send_all.send("dr1.p002", 2, NODES, "g2b-test-x", sent)
    assert [uid for _, uid in FakeSolr.deleted] == ["dr1"]


def test_a_failed_delete_sends_nothing_of_the_resource(sender, tmp_path):
    send_all, commands = sender()
    sent = tmp_path / "sent" / "g2b-test-x"
    sent.mkdir(parents=True)
    state(tmp_path, "dr1")
    FakeSolr.fail = True
    send_all.send("dr1", 2, NODES, "g2b-test-x", sent)
    assert commands == [] and send_all.tries == {("dr1", 2, None): 1} and not (sent / "dr1.json").exists()
    FakeSolr.fail = False
    send_all.send("dr1", 2, NODES, "g2b-test-x", sent)
    assert len(commands) == 1 and [uid for _, uid in FakeSolr.deleted] == ["dr1"]


def test_with_clusters_nothing_is_deleted(sender, tmp_path):
    send_all, commands = sender()
    send_all.CLUSTERS = str(tmp_path / "clusters.sqlite")
    sent = tmp_path / "sent-clusters" / "g2b-test-x"
    sent.mkdir(parents=True)
    state(tmp_path, "dr1")
    send_all.send("dr1", 2, NODES, "g2b-test-x", sent)
    assert commands[0][-2:] == ["--clusters", str(tmp_path / "clusters.sqlite")] and FakeSolr.deleted == []


def test_a_load_into_another_collection_or_of_a_newer_attempt_sends_again(sender, tmp_path, monkeypatch):
    monkeypatch.setenv("SOLR_NODES", ",".join(NODES))
    state(tmp_path, "dr1")
    mark(tmp_path / "sent" / "g2b-test-a", "dr1")
    mark(tmp_path / "sent", "dr1")  # the flat folder of before: not read
    monkeypatch.setenv("COLLECTION", "g2b-test-a")
    send_all, commands = sender()
    assert send_all.main(["--until-done"]) == 0 and commands == []  # sent there already

    monkeypatch.setenv("COLLECTION", "g2b-test-b")
    send_all, commands = sender()
    assert send_all.main(["--until-done"]) == 0 and len(commands) == 1
    assert json.loads((tmp_path / "sent" / "g2b-test-b" / "dr1.json").read_text())["attempt"] == 2

    state(tmp_path, "dr1", attempt=3)
    monkeypatch.setenv("COLLECTION", "g2b-test-a")
    send_all, commands = sender()
    assert send_all.main(["--until-done"]) == 0 and len(commands) == 1 and [uid for _, uid in FakeSolr.deleted] == ["dr1"]


def test_send_all_fails_when_a_file_cannot_be_sent(sender, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SOLR_NODES", ",".join(NODES))
    monkeypatch.setenv("COLLECTION", "g2b-test-a")
    state(tmp_path, "dr1")
    state(tmp_path, "dr2")
    send_all, commands = sender(fails=("dr2",))
    assert send_all.main(["--until-done"]) == 1
    assert len(commands) == 1 + send_all.TRIES  # dr2 tried again until it gave up
    assert json.loads((tmp_path / "sent" / "g2b-test-a" / "dr2.json").read_text())["ok"] is False
    assert "1 files not sent: dr2" in capsys.readouterr().out


def test_a_collection_that_does_not_exist_stops_send_all(script, sender, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SOLR_NODES", ",".join(NODES))
    monkeypatch.setenv("COLLECTION", "g2b-test-none")
    state(tmp_path, "dr1")
    send_all, commands = sender()
    monkeypatch.setattr(send_all, "exists", lambda nodes, collection: False)
    assert send_all.main(["--until-done"]) == 1 and commands == []
    assert "the collection g2b-test-none does not exist: create it with the portal's configset first" in capsys.readouterr().err

    # asked of the nodes: the first that answers says; none answering is not knowing
    send_all = script("send-all")
    answers = {"http://solr-1:8983/solr": OSError("refused"), "http://solr-2:8983/solr": {"collections": ["g2b-test-a"]}}

    def get_json(url, data=None, timeout=120):
        answer = answers[url.split("/admin/")[0]]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(send_all.common, "get_json", get_json)
    assert send_all.exists(NODES, "g2b-test-a") is True and send_all.exists(NODES, "g2b-test-none") is False
    answers["http://solr-2:8983/solr"] = OSError("refused")
    assert send_all.exists(NODES, "g2b-test-a") is None

    # waiting for it to be whole ends when it does not exist
    monkeypatch.setattr(send_all, "whole", lambda nodes, collection: False)
    monkeypatch.setattr(send_all, "exists", lambda nodes, collection: False)
    monkeypatch.setattr(send_all.time, "sleep", lambda seconds: pytest.fail("waited"))
    send_all.wait_whole(NODES, "g2b-test-none")
    assert send_all.missing.is_set() and send_all.halted()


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
        "http://solr-1:8983/solr/g2b-test-x", "2026-12-31T12:00:00Z", bucket="https://bucket.example/",
    )  # fmt: skip
    assert status["syncedAt"] == "2026-12-31T12:00:00Z" and status["collection"] == "http://solr-1:8983/solr/g2b-test-x"
    # the toolkit refuses a load from another bucket than the one the sync listed
    assert status["bucket"] == "https://bucket.example/"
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
    assert alone["comparedBy"] is None and alone["collection"] is None and alone["bucket"] is None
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
  "bytes": 15,
  "successAt": "2026-12-04T09:41:12.000Z"
 }
]"""  # the same with --status-out and --collection or without; successAt tells a reprocessed attempt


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
    assert status["collectionExists"] is True and status["bucket"] == "https://bucket/"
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


def test_a_pid_file_is_claimed_once_and_a_stale_one_taken_over(script, tmp_path):
    common = script("common")
    pid_file = common.sending_file()
    assert common.claim(pid_file) is None and pid_file.read_text() == f"{os.getpid()}\n"
    assert common.claim(pid_file) is None  # this process again
    pid_file.write_text(f"{os.getppid()}\n")  # another process, alive
    assert common.claim(pid_file) == os.getppid() and pid_file.read_text() == f"{os.getppid()}\n"
    common.release(pid_file)  # not this one's: kept
    assert pid_file.exists()
    for stale in ("999999999\n", "", "not a pid\n"):  # a process gone, or a file half written
        pid_file.write_text(stale)
        assert common.claim(pid_file) is None and pid_file.read_text() == f"{os.getpid()}\n"
    common.release(pid_file)
    assert not pid_file.exists()
    # convert-all.py beside it is the usual case: send-all.py still sees it run
    common.converting_file().write_text(f"{os.getppid()}\n")
    assert common.claim(pid_file) is None and common.converting()


def test_a_second_convert_all_in_the_same_folder_does_not_start(script, monkeypatch, tmp_path, capsys):
    convert_all = script("convert-all")
    monkeypatch.setenv("OPTS", "--collectory https://c/ws")
    (tmp_path / "resources.json").write_text(json.dumps([{"dr": "dr1", "key": "k", "attempt": 3, "records": 10}]))
    done_before(tmp_path, "dr1", 2, parts=1)
    pid_file = convert_all.common.converting_file()
    pid_file.write_text(f"{os.getppid()}\n")
    monkeypatch.setattr(convert_all, "prepare", lambda row: pytest.fail("prepared"))
    assert convert_all.main([str(tmp_path / "resources.json")]) == 1
    assert f"another convert-all.py (pid {os.getppid()}) runs in {tmp_path}" in capsys.readouterr().err
    assert (tmp_path / "prep" / "dr1.json").exists() and pid_file.read_text() == f"{os.getppid()}\n"  # nothing touched

    pid_file.write_text("999999999\n")  # of a run that died: taken over, and removed at the end
    monkeypatch.setattr(convert_all, "prepare", lambda row: [])
    assert convert_all.main([str(tmp_path / "resources.json")]) == 0
    assert not (tmp_path / "prep" / "dr1.json").exists() and not pid_file.exists()


def test_a_second_send_all_in_the_same_folder_does_not_start(sender, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SOLR_NODES", ",".join(NODES))
    monkeypatch.setenv("COLLECTION", "g2b-test-a")
    state(tmp_path, "dr1")
    send_all, commands = sender()
    pid_file = send_all.common.sending_file()
    pid_file.write_text(f"{os.getppid()}\n")
    assert send_all.main(["--until-done"]) == 1 and commands == []
    assert f"another send-all.py (pid {os.getppid()}) runs in {tmp_path}" in capsys.readouterr().err
    assert pid_file.read_text() == f"{os.getppid()}\n"

    pid_file.write_text("999999999\n")
    assert send_all.main(["--until-done"]) == 0 and len(commands) == 1 and not pid_file.exists()
    # removed too when it stops at once, for a collection that does not exist
    monkeypatch.setattr(send_all, "exists", lambda nodes, collection: False)
    assert send_all.main(["--until-done"]) == 1 and not pid_file.exists()


def done_before(work: Path, dr: str, attempt: int, parts: int, collection: str = "g2b-test-a") -> None:
    """What convert-all.py and send-all.py leave of a resource converted in parts and sent."""
    names = [f"{dr}.p{n:03d}" for n in range(1, parts + 1)]
    tasks = [[name, str(work / "parts" / name / "k" / str(attempt)), str(work / "ids" / f"{dr}.sqlite")] for name in names]
    for folder in ("prep", "docs", "ids"):
        (work / folder).mkdir(parents=True, exist_ok=True)
    (work / "prep" / f"{dr}.json").write_text(json.dumps({"dr": dr, "attempt": attempt, "tasks": tasks}))
    (work / "ids" / f"{dr}.sqlite").write_text("")
    for name in names:
        state(work, name, attempt)
        (work / "docs" / f"{name}.jsonl.gz").write_text("")
        (work / "parts" / name / "k" / str(attempt)).mkdir(parents=True)
        mark(work / "sent" / collection, name, attempt)
        mark(work / "sent-clusters" / collection, name, attempt)


def test_a_newer_attempt_drops_what_was_done_of_the_resource(script, monkeypatch, tmp_path):
    convert_all = script("convert-all")
    done_before(tmp_path, "dr1", 2, parts=3)
    done_before(tmp_path, "dr10", 2, parts=2)
    (tmp_path / "docs" / ".tmp-dr1.p002.jsonl.gz").write_text("")
    before = sorted(str(path) for path in tmp_path.rglob("*"))

    # the same attempt: what was done is kept, and its tasks given again
    tasks = convert_all.prepare({"dr": "dr1", "key": "k", "attempt": 2, "records": 500_000})
    assert [name for name, _, _ in tasks] == ["dr1.p001", "dr1.p002", "dr1.p003"]
    assert sorted(str(path) for path in tmp_path.rglob("*")) == before

    # a newer one: downloaded and prepared again, now in one part
    export = tmp_path / "exports" / "k" / "3"

    def download(key, attempt):
        (export / "Occurrence").mkdir(parents=True, exist_ok=True)
        (export / "Occurrence" / "a.parquet").write_bytes(b"abc")
        return export, 3

    monkeypatch.setattr(convert_all, "download", download)
    monkeypatch.setattr(convert_all, "read_ids", lambda dr: (iter([("u1", "id1")]), {"ids_removed": 0}))
    tasks = convert_all.prepare({"dr": "dr1", "key": "k", "attempt": 3, "records": 10})
    assert tasks == [("dr1", str(export), str(tmp_path / "ids" / "dr1.tsv"))]
    assert json.loads((tmp_path / "prep" / "dr1.json").read_text())["attempt"] == 3
    left = {str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*") if path.is_file()}
    assert not [path for path in left if "dr1." in path and not path.startswith(("prep/dr1.json", "ids/dr1.tsv", "exports/"))]
    assert {f"state/dr10.p00{n}.json" for n in (1, 2)} | {f"sent/g2b-test-a/dr10.p00{n}.json" for n in (1, 2)} <= left  # not dr10's
    assert "ids/dr10.sqlite" in left and (tmp_path / "parts" / "dr10.p001").is_dir()


def test_a_newer_attempt_removes_the_download_of_the_older(script, monkeypatch, tmp_path):
    convert_all = script("convert-all")
    done_before(tmp_path, "dr1", 2, parts=1)
    for key, attempt in (("k", 1), ("k", 2), ("k", 3), ("other", 2)):
        (tmp_path / "exports" / key / str(attempt) / "Occurrence").mkdir(parents=True)
        (tmp_path / "exports" / key / str(attempt) / "Occurrence" / "a.parquet").write_bytes(b"x")
    row = {"dr": "dr1", "key": "k", "attempt": 3, "records": 10}
    assert convert_all.forget_outdated(row)
    exports = sorted(str(path.relative_to(tmp_path / "exports")) for path in (tmp_path / "exports").glob("*/*"))
    assert exports == ["k/3", "other/2"]  # the list's attempt, and other datasets, kept
    assert (tmp_path / "exports" / "k" / "3" / "Occurrence" / "a.parquet").exists()

    # the same attempt kept, or the ids taken from elsewhere: no download removed
    done_before(tmp_path, "dr1", 3, parts=1)
    (tmp_path / "exports" / "k" / "2").mkdir()
    assert not convert_all.forget_outdated(row)
    monkeypatch.delenv("IDS_SOURCE")
    assert convert_all.forget_outdated(row) and (tmp_path / "exports" / "k" / "2").is_dir()
    # a row without its key touches no download
    done_before(tmp_path, "dr1", 2, parts=1)
    assert convert_all.forget_outdated({"dr": "dr1", "attempt": 3}) and (tmp_path / "exports" / "k" / "2").is_dir()


def test_a_note_of_before_says_its_attempt_by_its_folder(script, tmp_path):
    convert_all = script("convert-all")
    common = convert_all.common
    assert common.noted_attempt({"attempt": 4, "tasks": []}) == 4
    assert common.noted_attempt({"tasks": [["dr1", str(tmp_path / "exports" / "k" / "2"), "ids"]]}) == 2
    assert common.noted_attempt({"tasks": [["dr1.p001", str(tmp_path / "parts" / "dr1.p001" / "k" / "7"), "ids"]]}) == 7
    assert common.noted_attempt({}) is None
    (tmp_path / "prep").mkdir()
    (tmp_path / "prep" / "dr1.json").write_text(json.dumps({"tasks": [["dr1", str(tmp_path / "exports" / "k" / "2"), "ids"]]}))
    # a state of before is of its note's attempt
    assert common.attempt_of({"name": "dr1", "dr": "dr1", "ok": True}) == 2
    assert common.attempt_of({"name": "dr1", "dr": "dr1", "attempt": 3}) == 3
    assert common.attempt_of({"name": "dr5", "dr": "dr5", "ok": True}) is None
    assert not convert_all.forget_outdated({"dr": "dr1", "attempt": 2})
    assert convert_all.forget_outdated({"dr": "dr1", "attempt": 3}) and not (tmp_path / "prep" / "dr1.json").exists()


def test_without_ids_source_nor_live_the_ids_are_derived_from_the_gbifid(script, monkeypatch, tmp_path):
    convert_all = script("convert-all")
    monkeypatch.delenv("IDS_SOURCE")
    export = tmp_path / "exports" / "k" / "2"

    def download(key, attempt):
        (export / "Occurrence").mkdir(parents=True, exist_ok=True)
        (export / "Occurrence" / "a.parquet").write_bytes(b"abc")
        (export / convert_all.fetch.NOTE).write_text("{}")
        return export, 3

    def no_hdfs(dr):
        raise AssertionError("ids read without IDS_SOURCE nor LIVE")

    monkeypatch.setattr(convert_all, "download", download)
    monkeypatch.setattr(convert_all, "read_ids", no_hdfs)
    for name in ("prep", "state", "docs", "logs", "ids"):
        (tmp_path / name).mkdir(exist_ok=True)
    tasks = convert_all.prepare({"dr": "dr1", "key": "k", "attempt": 2, "records": 10})
    assert tasks == [("dr1", str(export), "")]
    noted = json.loads((tmp_path / "prep" / "dr1.json").read_text())
    assert noted["ids"] == 0 and noted["idsFrom"] == "" and noted["idsAt"] == "" and not list((tmp_path / "ids").iterdir())

    started = fake_conversion(convert_all, monkeypatch, 0, "TIME 3.0 s 2048 KB\n7 documents\n")
    (tmp_path / "docs" / ".tmp-dr1.jsonl.gz").write_text("")
    convert_all.convert(*tasks[0], [], 2)
    assert "--ids" not in started[0] and json.loads((tmp_path / "state" / "dr1.json").read_text())["ok"]

    # the same attempt, in a run that keeps la-pipelines' ids: its ids change, so done again
    assert not convert_all.forget_outdated({"dr": "dr1", "attempt": 2})
    monkeypatch.setenv("IDS_SOURCE", "hdfs://n/{dr}")
    assert convert_all.forget_outdated({"dr": "dr1", "attempt": 2})
    assert not (tmp_path / "prep" / "dr1.json").exists() and not (tmp_path / "state" / "dr1.json").exists()
    # and the other way round
    done_before(tmp_path, "dr2", 2, parts=2)
    assert not convert_all.forget_outdated({"dr": "dr2", "attempt": 2})
    monkeypatch.delenv("IDS_SOURCE")
    assert convert_all.forget_outdated({"dr": "dr2", "attempt": 2}) and not (tmp_path / "ids" / "dr2.sqlite").exists()


def test_without_ids_source_the_ids_are_those_of_the_collection_the_portal_reads(script, monkeypatch, tmp_path):
    convert_all = script("convert-all")
    monkeypatch.delenv("IDS_SOURCE")
    monkeypatch.setenv("LIVE", "http://solr-1:8983/solr/biocache")
    monkeypatch.setenv("OPTS", "--collectory https://c/ws --match-by verbatim")
    export = tmp_path / "exports" / "k" / "2"

    def download(key, attempt):
        (export / "Occurrence").mkdir(parents=True, exist_ok=True)
        (export / "Occurrence" / "a.parquet").write_bytes(b"abc")
        (export / convert_all.fetch.NOTE).write_text("{}")
        return export, 3

    # the collectory names the unique key; the collection gives the ids by it
    from gbif2biocache import collectory, solr

    asked = {}

    class Collectory:
        def __init__(self, url):
            asked["collectory"] = url

        def data_resource(self, uid):
            return {"uniqueKeyTerms": ["catalogNumber"], "uniqueKeyStrip": True}

    class Solr:
        def __init__(self, url):
            asked["solr"] = url

        def select(self, query, **params):
            asked["fl"] = params["fl"]
            docs = [] if params["cursorMark"] != "*" else [{"id": "kept", "catalogNumber": "MA 1"}, {"id": "nokey"}]
            return {"response": {"numFound": 2, "docs": docs}, "nextCursorMark": "end"}

    monkeypatch.setattr(collectory, "Collectory", Collectory)
    monkeypatch.setattr(solr, "Solr", Solr)
    monkeypatch.setattr(convert_all, "download", download)
    monkeypatch.setattr(convert_all, "read_hdfs_ids", lambda dr: pytest.fail("hdfs read without IDS_SOURCE"))
    for name in ("prep", "state", "docs", "logs", "ids"):
        (tmp_path / name).mkdir(exist_ok=True)
    tasks = convert_all.prepare({"dr": "dr1", "key": "k", "attempt": 2, "records": 10})
    assert tasks == [("dr1", str(export), str(tmp_path / "ids" / "dr1.tsv"))]
    assert (tmp_path / "ids" / "dr1.tsv").read_text() == "dr1|MA1\tkept\n"
    assert asked == {"collectory": "https://c/ws", "solr": "http://solr-1:8983/solr/biocache", "fl": "id,catalogNumber,raw_catalogNumber"}
    noted = json.loads((tmp_path / "prep" / "dr1.json").read_text())
    assert noted["idsFrom"] == "solr" and noted["ids"] == 1 and noted["ids_live"] == 2 and noted["ids_without_key"] == 1
    # a second run of the same settings goes on: nothing done again
    assert not convert_all.forget_outdated({"dr": "dr1", "attempt": 2})
    assert convert_all.prepare({"dr": "dr1", "key": "k", "attempt": 2, "records": 10}) == [tuple(t) for t in noted["tasks"]]
    assert noted["idsAt"] == "http://solr-1:8983/solr/biocache"
    # the same collection with a trailing slash is the same
    monkeypatch.setenv("LIVE", "http://solr-1:8983/solr/biocache/")
    assert not convert_all.forget_outdated({"dr": "dr1", "attempt": 2})
    # a note written before the place was noted is not compared by it
    note = tmp_path / "prep" / "dr1.json"
    saved = note.read_text()
    note.write_text(json.dumps({k: v for k, v in noted.items() if k != "idsAt"}))
    monkeypatch.setenv("LIVE", "http://solr-2:8983/solr/biocache-b")
    assert not convert_all.forget_outdated({"dr": "dr1", "attempt": 2})
    # another collection: its ids may be others, so done again
    note.write_text(saved)
    assert convert_all.forget_outdated({"dr": "dr1", "attempt": 2}) and not note.exists()
    # with la-pipelines' identifier files instead: done again
    note.write_text(saved)
    monkeypatch.setenv("IDS_SOURCE", "hdfs://n/{dr}")
    assert convert_all.forget_outdated({"dr": "dr1", "attempt": 2})
    # and from the identifier files of another HDFS: done again too
    done_before(tmp_path, "dr3", 2, parts=1)
    note = tmp_path / "prep" / "dr3.json"
    note.write_text(json.dumps({**json.loads(note.read_text()), "idsFrom": "hdfs", "idsAt": "hdfs://n/{dr}"}))
    assert not convert_all.forget_outdated({"dr": "dr3", "attempt": 2})
    monkeypatch.setenv("IDS_SOURCE", "hdfs://m/{dr}")
    assert convert_all.forget_outdated({"dr": "dr3", "attempt": 2}) and not note.exists()


def test_a_short_read_of_the_portal_collection_fails_the_resource(script, monkeypatch, tmp_path):
    convert_all = script("convert-all")
    monkeypatch.delenv("IDS_SOURCE")
    monkeypatch.setenv("LIVE", "http://solr-1:8983/solr/biocache")
    monkeypatch.delenv("OPTS", raising=False)
    with pytest.raises(RuntimeError, match="no --collectory"):
        convert_all.read_ids("dr1")
    monkeypatch.setenv("OPTS", "--collectory https://c/ws")
    from gbif2biocache import collectory, ids, solr

    monkeypatch.setattr(collectory.Collectory, "data_resource", lambda self, uid: {})
    monkeypatch.setattr(solr.Solr, "select", lambda self, query, **p: {"response": {"numFound": 5, "docs": []}})
    pairs, _ = convert_all.read_ids("dr1")
    with pytest.raises(ids.IncompleteRead):
        list(pairs)


def fake_conversion(convert_all, monkeypatch, code: int, output: str = ""):
    """`gbif2biocache convert` faked: the commands it was started with."""
    started = []

    def popen(command, stdout, stderr):
        started.append(command)
        stdout.write(output)
        stdout.flush()
        return types.SimpleNamespace(wait=lambda: code)

    monkeypatch.setattr(convert_all.subprocess, "Popen", popen)
    monkeypatch.setattr(convert_all, "free_gb", lambda: 100.0)
    monkeypatch.setattr(convert_all.time, "sleep", lambda seconds: None)
    return started


def test_a_conversion_is_done_again_only_when_of_another_attempt(script, monkeypatch, tmp_path):
    convert_all = script("convert-all")
    for name in ("state", "docs", "logs"):
        (tmp_path / name).mkdir()
    started = fake_conversion(convert_all, monkeypatch, 0, "TIME 3.0 s 2048 KB\n7 documents\n")
    folder = str(tmp_path / "exports" / "k" / "2")
    (tmp_path / "docs" / ".tmp-dr1.jsonl.gz").write_text("")
    convert_all.convert("dr1", folder, "ids", [])
    converted = json.loads((tmp_path / "state" / "dr1.json").read_text())
    assert converted["ok"] and converted["attempt"] == 2 and converted["documents"] == 7 and len(started) == 1
    convert_all.convert("dr1", folder, "ids", [], 2)  # done already
    assert len(started) == 1
    state(tmp_path, "dr1", attempt=None)
    data = json.loads((tmp_path / "state" / "dr1.json").read_text())
    del data["attempt"]  # a state of before: of its note's attempt
    (tmp_path / "state" / "dr1.json").write_text(json.dumps(data))
    convert_all.convert("dr1", folder, "ids", [], 2)
    assert len(started) == 1 and convert_all.failed == set()
    state(tmp_path, "dr1", attempt=1)
    (tmp_path / "docs" / ".tmp-dr1.jsonl.gz").write_text("")
    convert_all.convert("dr1", folder, "ids", [], 2)
    assert len(started) == 2 and json.loads((tmp_path / "state" / "dr1.json").read_text())["attempt"] == 2


def test_convert_all_fails_when_a_resource_fails(script, monkeypatch, tmp_path, capsys):
    convert_all = script("convert-all")
    monkeypatch.setenv("OPTS", "--collectory https://c/ws")
    monkeypatch.setenv("IDS_SOURCE", "hdfs://n/{dr}")
    rows = [{"dr": dr, "key": "k", "attempt": 2, "records": n} for dr, n in (("dr1", 30), ("dr2", 20), ("dr3", 10))]
    (tmp_path / "resources.json").write_text(json.dumps(rows))
    folder = str(tmp_path / "exports" / "k" / "2")

    def prepare(row):
        if row["dr"] == "dr2":
            raise RuntimeError("identifier files not read")
        return [(row["dr"], folder, "ids")]

    monkeypatch.setattr(convert_all, "prepare", prepare)
    fake_conversion(convert_all, monkeypatch, 1, "Traceback: names service down\n")
    state(tmp_path, "dr1")  # converted before: not converted again, not a failure
    assert convert_all.main([str(tmp_path / "resources.json")]) == 1
    assert convert_all.failed == {"dr2", "dr3"}
    assert json.loads((tmp_path / "state" / "dr2.json").read_text()) | {"error": ""} == {
        "name": "dr2", "dr": "dr2", "attempt": 2, "successAt": None, "ok": False, "error": ""}  # fmt: skip
    assert json.loads((tmp_path / "state" / "dr3.json").read_text())["ok"] is False
    assert "2 resources failed: dr2 dr3" in capsys.readouterr().out
    assert not convert_all.common.converting_file().exists()

    convert_all = script("convert-all")
    monkeypatch.setattr(convert_all, "prepare", lambda row: [(row["dr"], folder, "ids")])
    fake_conversion(convert_all, monkeypatch, 0, "7 documents\n")
    (tmp_path / "docs" / ".tmp-dr2.jsonl.gz").write_text("")
    (tmp_path / "docs" / ".tmp-dr3.jsonl.gz").write_text("")
    assert convert_all.main([str(tmp_path / "resources.json"), "dr2", "dr3"]) == 0


def test_a_collection_that_does_not_exist_has_nothing_loaded(script, monkeypatch, tmp_path):
    resources = script("list-resources")
    asked, get = portal()

    def missing(url, timeout=120, data=None):
        if url.endswith("/select"):
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return get(url, timeout, data)

    monkeypatch.setattr(resources, "get", missing)
    base = ["--collectory", "https://c/ws", "--biocache", "https://b", "--bucket", "https://bucket/", "--out", str(tmp_path / "a.json")]
    args = [*base, "--status-out", str(tmp_path / "s.json"), "--collection", "http://solr-1:8983/solr/g2b-test-none"]
    assert resources.main(args) == 0
    status = json.loads((tmp_path / "s.json").read_text())
    assert status["collection"] == "http://solr-1:8983/solr/g2b-test-none"
    assert status["collectionExists"] is False and status["comparedBy"] is None
    assert [(row["dr"], row["status"]) for row in status["resources"]] == [("dr1", "available"), ("dr2", "missing"), ("dr3", "noKey"), ("dr4", "noKey")]
    with pytest.raises(resources.NoCollection):
        resources.loaded_per_resource("http://solr-1:8983/solr/g2b-test-none")

    # without a collection it is not known; with one that answers, it exists
    monkeypatch.setattr(resources, "get", get)
    assert resources.main([*base, "--status-out", str(tmp_path / "s.json")]) == 0
    assert json.loads((tmp_path / "s.json").read_text())["collectionExists"] is None


def test_states_of_before_and_of_now_of_a_resource_are_deleted_once(sender, tmp_path, monkeypatch):
    monkeypatch.setenv("SOLR_NODES", ",".join(NODES))
    monkeypatch.setenv("COLLECTION", "g2b-test-a")
    (tmp_path / "prep").mkdir()
    tasks = [[f"dr1.p00{n}", str(tmp_path / "parts" / f"dr1.p00{n}" / "k" / "2"), "ids"] for n in (1, 2, 3)]
    (tmp_path / "prep" / "dr1.json").write_text(json.dumps({"dr": "dr1", "tasks": tasks}))  # a note of before
    for name in ("dr1.p001", "dr1.p002"):  # converted before the states said their attempt
        state(tmp_path, name)
        data = json.loads((tmp_path / "state" / f"{name}.json").read_text())
        del data["attempt"]
        (tmp_path / "state" / f"{name}.json").write_text(json.dumps(data))
    state(tmp_path, "dr1.p003", attempt=2)
    send_all, commands = sender()
    assert send_all.main(["--until-done"]) == 0
    assert len(commands) == 3 and [uid for _, uid in FakeSolr.deleted] == ["dr1"]
    assert {json.loads(path.read_text())["attempt"] for path in (tmp_path / "sent" / "g2b-test-a").glob("*.json")} == {2}


def test_a_forget_cut_half_way_is_done_again(script, monkeypatch, tmp_path):
    convert_all = script("convert-all")
    done_before(tmp_path, "dr1", 2, parts=2)
    rmtree, cut = convert_all.shutil.rmtree, [True]

    def killed_once(*args, **kwargs):  # the process killed while it removed the parts
        if cut.pop() if cut else False:
            raise KeyboardInterrupt
        rmtree(*args, **kwargs)

    monkeypatch.setattr(convert_all.shutil, "rmtree", killed_once)
    with pytest.raises(KeyboardInterrupt):
        convert_all.forget("dr1")
    assert (tmp_path / "prep" / "dr1.json").exists()  # so the next run forgets it again
    assert convert_all.forget_outdated({"dr": "dr1", "attempt": 3})
    assert not (tmp_path / "prep" / "dr1.json").exists() and not list((tmp_path / "parts").iterdir())


def test_the_same_attempt_written_again_is_done_again(script, monkeypatch, tmp_path):
    convert_all = script("convert-all")
    common = convert_all.common
    assert common.same_success("2026-12-04T09:41:12.000Z", "2026-12-04T09:41:12Z") and common.same_success(None, "2026-12-04T09:41:12Z")
    assert not common.same_success("2026-12-04T09:41:12Z", "2026-12-20T00:00:00Z")
    assert common.newer_success("2026-12-20T00:00:00.000Z", "2026-12-04T09:41:12Z")
    assert not common.newer_success("2026-12-04T09:41:12Z", "2026-12-20T00:00:00Z") and not common.newer_success("2026-12-20T00:00:00Z", None)

    done_before(tmp_path, "dr1", 2, parts=2)
    note = tmp_path / "prep" / "dr1.json"
    note.write_text(json.dumps(json.loads(note.read_text()) | {"successAt": "2026-12-04T09:41:12.000Z"}))
    (tmp_path / "exports" / "k" / "2" / "Occurrence").mkdir(parents=True)
    (tmp_path / "exports" / "k" / "2" / "Occurrence" / "gone.parquet").write_bytes(b"x")
    row = {"dr": "dr1", "key": "k", "attempt": 2, "records": 10}
    # the same time, written otherwise, or no time on either side: kept
    for success in ("2026-12-04T09:41:12Z", None, "2026-11-01T00:00:00Z"):
        assert not convert_all.forget_outdated(row | {"successAt": success})
    assert note.exists() and (tmp_path / "state" / "dr1.p001.json").exists()
    # GBIF wrote attempt 2 again: what was done of it, and its download, go
    assert convert_all.forget_outdated(row | {"successAt": "2026-12-20T00:30:00.000Z"})
    assert not note.exists() and not list((tmp_path / "state").glob("dr1.*")) and not (tmp_path / "exports" / "k" / "2").exists()
    assert not list((tmp_path / "sent" / "g2b-test-a").glob("dr1.*"))

    # the state of a conversion says the time too, and one of another time is converted again
    for name in ("docs", "logs"):
        (tmp_path / name).mkdir(exist_ok=True)
    started = fake_conversion(convert_all, monkeypatch, 0, "7 documents\n")
    folder = str(tmp_path / "exports" / "k" / "2")
    for success in ("2026-12-04T09:41:12.000Z", "2026-12-04T09:41:12.000Z", "2026-12-20T00:30:00.000Z"):
        (tmp_path / "docs" / ".tmp-dr1.jsonl.gz").write_text("")
        convert_all.convert("dr1", folder, "ids", [], 2, success)
    assert len(started) == 2 and json.loads((tmp_path / "state" / "dr1.json").read_text())["successAt"] == "2026-12-20T00:30:00.000Z"


def test_send_all_sends_a_file_written_again_by_gbif(sender, tmp_path, monkeypatch):
    monkeypatch.setenv("SOLR_NODES", ",".join(NODES))
    monkeypatch.setenv("COLLECTION", "g2b-test-a")
    sent = tmp_path / "sent" / "g2b-test-a"
    state(tmp_path, "dr1")
    data = json.loads((tmp_path / "state" / "dr1.json").read_text())
    (tmp_path / "state" / "dr1.json").write_text(json.dumps(data | {"successAt": "2026-12-20T00:30:00.000Z"}))
    mark(sent, "dr1")  # a mark without the time: the attempt alone says it was sent
    send_all, commands = sender()
    assert send_all.main(["--until-done"]) == 0 and commands == []
    (sent / "dr1.json").write_text(json.dumps({"dr": "dr1", "attempt": 2, "successAt": "2026-12-04T09:41:12.000Z", "ok": True}))
    send_all, commands = sender()
    assert send_all.main(["--until-done"]) == 0 and len(commands) == 1 and [uid for _, uid in FakeSolr.deleted] == ["dr1"]
    assert json.loads((sent / "dr1.json").read_text())["successAt"] == "2026-12-20T00:30:00.000Z"


def test_send_all_given_uids_sends_only_theirs(sender, tmp_path, monkeypatch):
    monkeypatch.setenv("SOLR_NODES", ",".join(NODES))
    monkeypatch.setenv("COLLECTION", "g2b-test-a")
    for name in ("dr1.p001", "dr1.p002", "dr10", "dr2"):
        state(tmp_path, name)
    send_all, commands = sender()
    assert send_all.main(["--until-done", "dr1"]) == 0
    assert sorted(Path(command[2]).name for command in commands) == ["dr1.p001.jsonl.gz", "dr1.p002.jsonl.gz"]
    send_all, commands = sender()
    assert send_all.main(["dr2", "--until-done"]) == 0 and [Path(command[2]).name for command in commands] == ["dr2.jsonl.gz"]
    send_all, commands = sender()
    assert send_all.main(["--until-done"]) == 0 and [Path(command[2]).name for command in commands] == ["dr10.jsonl.gz"]


def test_a_collection_made_again_gets_what_its_marks_say_was_sent(sender, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SOLR_NODES", ",".join(NODES))
    monkeypatch.setenv("COLLECTION", "g2b-test-a")
    sent = tmp_path / "sent" / "g2b-test-a"
    for name in ("dr1", "dr2.p001", "dr2.p002", "dr3", "dr4"):
        state(tmp_path, name)
        mark(sent, name)
    mark(tmp_path / "sent-clusters" / "g2b-test-a", "dr2.p001")
    mark(tmp_path / "sent" / "g2b-test-b", "dr2")  # of another collection: never touched
    (sent / "dr3.json").write_text(json.dumps({"dr": "dr3", "attempt": 2, "ok": True, "documents": 0}))  # had none to send
    send_all, commands = sender(documents={"dr1": 7})
    assert send_all.main(["--until-done", "dr1", "dr2", "dr3"]) == 0
    assert sorted(Path(command[2]).name for command in commands) == ["dr2.p001.jsonl.gz", "dr2.p002.jsonl.gz"]
    assert [uid for _, uid in FakeSolr.deleted] == ["dr2"]
    assert not (tmp_path / "sent-clusters" / "g2b-test-a" / "dr2.p001.json").exists()
    assert (tmp_path / "sent" / "g2b-test-b" / "dr2.json").exists() and (sent / "dr3.json").exists()
    assert (sent / "dr4.json").exists()  # not asked: left alone
    out = capsys.readouterr().out
    assert out.count("its marks dropped") == 1 and "dr2: marked as sent to g2b-test-a, which has no documents of it" in out


def test_the_documents_per_resource_are_asked_in_one_query(script, monkeypatch, tmp_path, capsys):
    send_all = script("send-all")
    asked = []

    def get_json(url, data=None, timeout=120):
        asked.append((url, data))
        if url.startswith(NODES[0]):
            raise OSError("refused")
        return {"response": {"numFound": 9}, "facet_counts": {"facet_fields": {"dataResourceUid": ["dr1", 7, "dr2", 2]}}}

    monkeypatch.setattr(send_all.common, "get_json", get_json)
    assert send_all.documents_per_resource(NODES, "g2b-test-a") == {"dr1": 7, "dr2": 2}
    assert [url for url, _ in asked] == [f"{node}/g2b-test-a/select" for node in NODES]  # the second node, as the first did not answer
    query = asked[-1][1]
    assert query["rows"] == 0 and query["facet.limit"] == -1 and query["facet.field"] == "dataResourceUid"

    # no node answers: not known, so every mark is kept
    monkeypatch.setattr(send_all.common, "get_json", lambda url, data=None, timeout=120: (_ for _ in ()).throw(OSError("refused")))
    mark(tmp_path / "sent" / "g2b-test-a", "dr1")
    send_all.forget_lost(NODES, "g2b-test-a", set())
    assert (tmp_path / "sent" / "g2b-test-a" / "dr1.json").exists()
    assert "could not be counted: its marks of sent are kept" in capsys.readouterr().out


def last_line(text: str) -> str:
    return text.strip().splitlines()[-1]


def test_convert_all_stopped_with_resources_left_exits_with_3(script, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("OPTS", "--collectory https://c/ws")
    rows = [{"dr": dr, "key": "k", "attempt": 2, "records": n} for dr, n in (("dr1", 30), ("dr2", 20), ("dr3", 10))]
    (tmp_path / "resources.json").write_text(json.dumps(rows))
    folder = str(tmp_path / "exports" / "k" / "2")
    done_before(tmp_path, "dr1", 2, parts=1)  # converted before: not left

    # stopped before anything starts
    convert_all = script("convert-all")
    (tmp_path / "STOP").write_text("")
    monkeypatch.setattr(convert_all, "prepare", lambda row: pytest.fail("prepared"))
    assert convert_all.main([str(tmp_path / "resources.json")]) == 3
    assert last_line(capsys.readouterr().out).endswith("stopped by the file STOP; 2 resources left to convert: dr2 dr3")
    assert not convert_all.common.converting_file().exists()

    # stopped once prepared, before its conversion starts
    (tmp_path / "STOP").unlink()
    convert_all = script("convert-all")
    monkeypatch.setattr(convert_all, "PREPARERS", 1)

    def prepare(row):
        (tmp_path / "STOP").write_text("")
        return [(row["dr"], folder, "")]

    monkeypatch.setattr(convert_all, "prepare", prepare)
    started = fake_conversion(convert_all, monkeypatch, 0, "7 documents\n")
    assert convert_all.main([str(tmp_path / "resources.json"), "dr2"]) == 3 and started == []
    assert last_line(capsys.readouterr().out).endswith("1 resources left to convert: dr2")

    # a failure wins
    convert_all = script("convert-all")
    monkeypatch.setattr(convert_all, "PREPARERS", 1)

    def prepare_or_fail(row):
        if row["dr"] == "dr2":  # the bigger, prepared first
            raise RuntimeError("identifier files not read")
        return prepare(row)

    (tmp_path / "STOP").unlink()
    monkeypatch.setattr(convert_all, "prepare", prepare_or_fail)
    fake_conversion(convert_all, monkeypatch, 0, "7 documents\n")
    assert convert_all.main([str(tmp_path / "resources.json"), "dr2", "dr3"]) == 1
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[-1].endswith("1 resources failed: dr2") and lines[-2].endswith("1 resources left to convert: dr3")

    # stopped with nothing left: done
    convert_all = script("convert-all")
    monkeypatch.setattr(convert_all, "prepare", lambda row: pytest.fail("prepared"))
    assert convert_all.main([str(tmp_path / "resources.json"), "dr1"]) == 0
    assert last_line(capsys.readouterr().out).endswith("convert-all finished")


def test_what_stopped_the_run_is_said(script, monkeypatch, tmp_path):
    common = script("common")
    monkeypatch.setenv("STOP_AT", "07:45")
    assert common.stopped_by() == "STOP_AT 07:45"
    (tmp_path / "STOP").write_text("")
    assert common.stopped_by() == "the file STOP"


def test_send_all_stopped_with_files_left_exits_with_3(sender, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SOLR_NODES", ",".join(NODES))
    monkeypatch.setenv("COLLECTION", "g2b-test-a")
    sent = tmp_path / "sent" / "g2b-test-a"
    for name in ("dr1", "dr2.p001", "dr2.p002", "dr3"):
        state(tmp_path, name)
    mark(sent, "dr1")
    (tmp_path / "STOP").write_text("")
    send_all, commands = sender()
    assert send_all.main(["--until-done", "dr1", "dr2"]) == 3 and commands == []
    assert last_line(capsys.readouterr().out).endswith("send-all stopped by the file STOP; 2 files left to send: dr2.p001 dr2.p002")
    assert not send_all.common.sending_file().exists()

    # without --until-done, stopping is how it ends: with nothing left, done
    for name in ("dr2.p001", "dr2.p002"):
        mark(sent, name)
    send_all, _ = sender()
    assert send_all.main(["dr1", "dr2"]) == 0
    assert last_line(capsys.readouterr().out).endswith("send-all finished")

    # nothing left, but convert-all.py still runs: what it converts is left
    send_all.common.converting_file().write_text(f"{os.getppid()}\n")
    send_all, _ = sender()
    assert send_all.main(["--until-done", "dr1", "dr2"]) == 3
    assert last_line(capsys.readouterr().out).endswith("0 files left to send; convert-all.py still runs")


def test_send_all_failed_and_stopped_exits_with_1(sender, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SOLR_NODES", ",".join(NODES))
    monkeypatch.setenv("COLLECTION", "g2b-test-a")
    for name in ("dr1", "dr2"):
        state(tmp_path, name)
    send_all, _ = sender(fails=("dr1",))
    monkeypatch.setattr(send_all, "TRIES", 1)
    monkeypatch.setattr(send_all, "STREAMS", 1)
    run = send_all.subprocess.run

    def run_then_stop(command, **kwargs):  # stopped as dr1 fails: dr2, if not sent yet, is left
        if "dr1" in Path(command[2]).name:
            (tmp_path / "STOP").write_text("")
        return run(command, **kwargs)

    monkeypatch.setattr(send_all.subprocess, "run", run_then_stop)
    assert send_all.main(["--until-done"]) == 1
    assert last_line(capsys.readouterr().out).endswith("1 files not sent: dr1")
