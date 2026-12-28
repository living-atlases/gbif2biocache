import gzip
import json

from conftest import ATTRIBUTION

from gbif2biocache.cli import main


def attribution_file(tmp_path):
    path = tmp_path / "map.json"
    path.write_text(json.dumps(ATTRIBUTION))
    return str(path)


def test_convert_writes_json_lines_and_a_report(export_dir, tmp_path, capsys):
    out, report = tmp_path / "docs.jsonl", tmp_path / "report.json"
    code = main(["convert", str(export_dir), "--attribution", attribution_file(tmp_path),
                 "--out", str(out), "--report", str(report)])  # fmt: skip
    assert code == 0
    docs = [json.loads(line) for line in out.read_text().splitlines()]
    assert len(docs) == 3 and docs[0]["dataResourceUid"] == "dr603"
    summary = json.loads(report.read_text())
    assert summary["docs"] == 3 and summary["fields"]["id"] == 3
    err = capsys.readouterr().err
    assert "3 documents" in err
    assert "left out 1 records: dataset without a data resource" in err


def test_convert_gzip_and_gbif_ids(export_dir, tmp_path):
    out = tmp_path / "docs.jsonl.gz"
    assert main(["convert", str(export_dir), "--attribution", attribution_file(tmp_path),
                 "--out", str(out), "--id", "gbifid", "--limit", "1"]) == 0  # fmt: skip
    with gzip.open(out, "rt") as lines:
        assert [json.loads(line)["id"] for line in lines] == ["1001"]


def test_data_resource_for_the_whole_export(export_dir, tmp_path):
    out = tmp_path / "docs.jsonl"
    assert main(["convert", str(export_dir), "--data-resource", "dr7", "--data-resource-name", "Seven",
                 "--out", str(out)]) == 0  # fmt: skip
    docs = [json.loads(line) for line in out.read_text().splitlines()]
    assert {doc["dataResourceUid"] for doc in docs} == {"dr7"}
    assert docs[0]["dataResourceName"] == "Seven"


def test_load_refuses_a_solr_on_another_machine(export_dir, tmp_path, capsys):
    code = main(["load", str(export_dir), "--attribution", attribution_file(tmp_path),
                 "--solr", "https://solr.example.org/solr/biocache"])  # fmt: skip
    assert code == 2
    assert "--allow-remote" in capsys.readouterr().err


def test_load_reports_a_solr_it_cannot_reach(export_dir, tmp_path, capsys):
    code = main(["load", str(export_dir), "--attribution", attribution_file(tmp_path),
                 "--solr", "http://127.0.0.1:9/solr/biocache"])  # fmt: skip
    assert code == 1
    assert "cannot reach Solr" in capsys.readouterr().err


def test_errors_are_one_line_not_a_traceback(tmp_path, capsys):
    assert main(["convert", str(tmp_path), "--data-resource", "dr1", "--out", str(tmp_path / "o")]) == 1
    assert capsys.readouterr().err.startswith("error: ")
    (tmp_path / "bad.json").write_text("{}x")
    assert main(["convert", str(tmp_path), "--attribution", str(tmp_path / "bad.json"), "--out", "o"]) == 1


def test_columns(export_dir, capsys):
    assert main(["columns", str(export_dir), "--kind", "rule"]) == 0
    captured = capsys.readouterr()
    assert "occurrence\teventDateGte\trule\teventDate" in captured.out
    assert "\tfield\t" not in captured.out
    assert "occurrence: 42 taxonomy" in captured.err


def test_parity_writes_the_report_of_what_it_converted(export_dir, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("gbif2biocache.parity.ws_lookup", lambda ws, fq: lambda value: None)
    report = tmp_path / "report.json"
    code = main(["parity", str(export_dir), "--attribution", attribution_file(tmp_path),
                 "--ws", "http://ws.example.org", "--report", str(report)])  # fmt: skip
    assert code == 0
    assert json.loads(report.read_text())["docs"] == 3
    assert "0 of 3 records found" in capsys.readouterr().out
