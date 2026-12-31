"""The scripts of a run of a whole index (scripts/whole-index): what can be checked without a
SolrCloud, HDFS or the bucket."""

import importlib.util
import json
import py_compile
import sys
import types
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
