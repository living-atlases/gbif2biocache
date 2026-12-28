"""Two indexes compared on every field. The answers have the shape biocache-service gives."""

import json

from gbif2biocache import compare
from gbif2biocache.cli import main


def answer(*records):
    return {"occurrences": [{"uuid": r["id"], "occurrenceID": r["occurrenceID"], "year": r.get("year"),
                             "otherProperties": {k: v for k, v in r.items() if k not in ("id", "occurrenceID", "year")}}
                            for r in records]}  # fmt: skip


class Index:
    def __init__(self, records):
        self.records, self.calls = records, []

    def __call__(self, **params):
        self.calls.append(params)
        records = self.records
        prefix = str(params.get("fq", "")).removeprefix("id:").rstrip("*") if str(params.get("fq", "")).startswith("id:") else None
        if prefix is not None:
            records = [r for r in records if r["id"].startswith(prefix)]
        if params["q"].startswith("occurrenceID:("):
            records = [r for r in records if f'"{r["occurrenceID"]}"' in params["q"]]
        return answer(*records[: params["pageSize"]])


OURS = [
    {"id": "00aa", "occurrenceID": "A", "year": 1990, "cl2": None, "assertions": ["X", "Y"], "decimalLatitude": 40.1234561,
     "continent": "EUROPE", "lastLoadDate": "2026-12-27"},
    {"id": "55bb", "occurrenceID": "B", "year": 2001, "assertions": ["X"], "decimalLatitude": 41.0},
    {"id": "aacc", "occurrenceID": 'C "quoted"', "year": 2002},
]  # fmt: skip
THEIRS = [
    {"id": "1111", "occurrenceID": "A", "year": 1990, "cl2": "Huesca", "assertions": ["Y", "X"], "decimalLatitude": 40.1234562,
     "lastLoadDate": "2026-11-13"},
    {"id": "2222", "occurrenceID": "B", "year": 2000, "cl2": "Teruel", "assertions": ["X", "Z"], "decimalLatitude": 41.0},
]  # fmt: skip


def test_a_record_is_its_named_keys_and_its_other_stored_fields():
    record = compare.flatten(answer(OURS[0])["occurrences"][0])
    assert record["uuid"] == "00aa" and record["continent"] == "EUROPE" and "cl2" not in record


def test_the_sample_is_spread_over_the_ids_because_a_search_cannot_be_paged_far():
    index = Index(OURS)
    found = compare.sample(index, "dataResourceUid:dr1", "occurrenceID", 30)
    assert set(found) == {"A", "B", 'C "quoted"'}
    assert [call["fq"] for call in index.calls] == ["id:00*", "id:55*", "id:aa*"]
    assert all(call["fl"] == "*" and call["pageSize"] == 10 for call in index.calls)


def test_every_field_is_compared_and_the_build_dates_are_not_scored():
    tally = compare.run(Index(OURS), Index(THEIRS), "dataResourceUid:dr1", size=2560)
    assert (tally.looked_up, tally.found) == (3, 2)  # the third record is not on the other side
    groups = tally.groups()
    assert groups["only_theirs"] == [("cl2", 2)]
    assert groups["different"] == [("uuid", 2), ("assertions", 1), ("year", 1)]  # a list in another order is equal
    assert groups["only_ours"] == [("continent", 1)]
    assert groups["equal"] == [("decimalLatitude", 2), ("occurrenceID", 2)]  # equal to six decimals
    assert "lastLoadDate" not in dict(groups["different"])
    assert tally.as_dict()["examples"]["year|different"] == {"record": "B", "ours": 2001, "theirs": 2000}
    text = "\n".join(tally.lines())
    assert "2 of 3 records found" in text and "not scored, when each index was built: lastLoadDate" in text


def test_the_other_side_is_asked_for_the_same_keys_escaped():
    theirs = Index(THEIRS)
    compare.find(theirs, "dataResourceUid:dr1", "occurrenceID", ["A", 'C "quoted"'])
    assert theirs.calls[0]["q"] == 'occurrenceID:("A" OR "C \\"quoted\\"")'
    assert theirs.calls[0]["fq"] == "dataResourceUid:dr1"


def test_the_command(tmp_path, monkeypatch, capsys):
    indexes = {"http://ours": Index(OURS), "http://theirs": Index(THEIRS)}
    monkeypatch.setattr("gbif2biocache.compare.ws_search", lambda url: indexes[url])
    out = tmp_path / "compare.json"
    code = main(["compare", "--ours", "http://ours", "--theirs", "http://theirs", "--fq", "dataResourceUid:dr1",
                 "--sample", "2560", "--out", str(out)])  # fmt: skip
    assert code == 0
    assert "only on the other side: 1 fields" in capsys.readouterr().out
    assert json.loads(out.read_text())["fields"]["cl2"] == {"only_theirs": 2}
