import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from conftest import ATTRIBUTION

from gbif2biocache.cli import main
from gbif2biocache.parity import FIELDS, KNOWN, Tally, compare, run, ws_lookup

DOC = {
    "dynamicProperties_gbifID": "1001",
    "occurrenceID": "GCRL:19915",
    "scientificName": "Vinciguerria attenuata",
    "taxonConceptID": "9756166",
    "taxonRankID": 7000,
    "class": "Actinopterygii",
    "genusID": "2346827",
    "names_and_lsid": "Vinciguerria attenuata|9756166||Animalia|Phosichthyidae",
    "decimalLatitude": 40.0,
    "lat_long": "40.0,6.0",
    "point-1": "40,6",
    "year": 1972,
    "month": 2,
    "eventDate": "1972-02-18T00:00:00Z",
    "spatiallyValid": True,
    "assertions": ["B", "A"],
    "recordedBy": "NORDA",
}
# As registros-ws.gbif.es returns the same record.
RECORD = {
    "scientificName": "Vinciguerria attenuata",
    "taxonConceptID": "9756166",
    "taxonRankID": 7000,
    "classs": "Actinopterygii",
    "genusGuid": "2346827",
    "namesLsid": "Vinciguerria attenuata|9756166||Animalia|Phosichthyidae",
    "decimalLatitude": 40.0,
    "latLong": "40.0,6.0",
    "point1": "40,6",
    "year": 1972,
    "month": "02",
    "eventDate": 67219200000,
    "spatiallyValid": True,
    "assertions": ["A", "B"],
    "recordedBy": ["NORDA"],
}


def test_the_same_record_agrees_on_every_field():
    result = compare(DOC, RECORD)
    assert len(result) == 15
    assert {outcome for outcome, _, _ in result.values()} == {"equal"}


def test_a_corrupted_value_is_flagged():
    """The comparison must be able to fail: one wrong value on either side is a difference."""
    for name, wrong in (("taxonConceptID", "1"), ("decimalLatitude", 40.0001), ("month", "03"),
                        ("point1", "41,6"), ("spatiallyValid", False), ("eventDate", 67215600000)):  # fmt: skip
        result = compare(DOC, {**RECORD, name: wrong})
        assert result[name][0] == "different", name
        assert sum(outcome != "equal" for outcome, _, _ in result.values()) == 1


def test_a_value_only_one_side_has():
    result = compare({**DOC, "country": "Spain"}, {**RECORD, "kingdom": "Animalia"})
    assert result["country"][0] == "only_ours"
    assert result["kingdom"][0] == "only_theirs"
    assert "phylum" not in result  # neither side has it


def test_run_looks_records_up_by_gbif_id_and_tallies():
    seen = []

    def lookup(value):
        seen.append(value)
        return {**RECORD, "taxonConceptID": "1"} if value == "1001" else None

    docs = [DOC, {**DOC, "dynamicProperties_gbifID": "1002"}, {"id": "no key"}]
    tally = run(docs, lookup, sample=10)
    assert seen == ["1001", "1002"]
    assert (tally.looked_up, tally.found) == (2, 1)
    assert tally.fields["taxonConceptID"]["different"] == 1
    assert tally.agreement("scientificName") == 1.0
    assert tally.agreement("taxonConceptID") == 0.0
    assert tally.examples["taxonConceptID"] == [{"record": "1001", "ours": "9756166", "theirs": "1"}]
    report = tally.as_dict()
    assert report["fields"]["taxonConceptID"]["different"] == 1
    assert tally.another_taxon == 1
    assert "1 of the compared records are matched to another taxon there" in tally.lines()


def test_run_stops_at_the_sample_and_can_key_on_occurrence_id():
    seen = []

    def lookup(value):
        seen.append(value)
        return RECORD

    tally = run([DOC] * 5, lookup, key="occurrenceid", sample=2)
    assert tally.found == 2 and seen == ["GCRL:19915"] * 2


def test_known_differences_are_shown_not_hidden():
    tally = Tally(looked_up=1, found=1)
    tally.add("1", compare(DOC, {**RECORD, "eventDate": 67215600000}))
    line = next(line for line in tally.lines() if line.startswith("eventDate"))
    assert "1 different" in line and "[known]" in line
    assert tally.as_dict()["fields"]["eventDate"]["known_difference"] == KNOWN["eventDate"]
    assert set(KNOWN) <= set(FIELDS)


class FakeBiocache(BaseHTTPRequestHandler):
    """Answers /occurrences/search like biocache-service, knowing one record (gbifID 1001)."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.paths.append(self.path)
        found = [RECORD] if "%221001%22" in self.path else []
        data = json.dumps({"totalRecords": len(found), "occurrences": found}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)


def test_parity_command_against_a_service(export_dir, tmp_path, capsys):
    httpd = HTTPServer(("127.0.0.1", 0), FakeBiocache)
    httpd.paths = []
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    ws = f"http://127.0.0.1:{httpd.server_port}"
    try:
        assert ws_lookup(ws, "dataResourceUid:dr603")("1001")["taxonConceptID"] == "9756166"
        assert ws_lookup(ws)("1002") is None
        assert "fq=dataResourceUid%3Adr603" in httpd.paths[0] and "q=occurrenceID%3A%221001%22" in httpd.paths[0]
        attribution = tmp_path / "map.json"
        attribution.write_text(json.dumps(ATTRIBUTION))
        out = tmp_path / "parity.json"
        code = main(["parity", str(export_dir), "--attribution", str(attribution), "--ws", ws, "--out", str(out)])
    finally:
        httpd.shutdown()
    assert code == 0
    printed = capsys.readouterr().out
    assert "1 of 3 records found on the other side" in printed
    report = json.loads(out.read_text())
    assert report["found"] == 1
    assert report["fields"]["taxonConceptID"]["equal"] == 1
    # The fixture's coordinates are not the other side's: the comparison says so.
    assert report["fields"]["decimalLatitude"]["different"] == 1


def test_parity_command_when_the_service_is_down(export_dir, tmp_path, capsys):
    attribution = tmp_path / "map.json"
    attribution.write_text(json.dumps(ATTRIBUTION))
    assert main(["parity", str(export_dir), "--attribution", str(attribution), "--ws", "http://127.0.0.1:9"]) == 1
    assert "did not answer" in capsys.readouterr().err


def test_dates_agree_once_the_other_sides_time_zone_is_given():
    """registros.gbif.es has 2008-08-06T10:40:32Z for a record GBIF dates 2008-08-06T12:40:32,
    because its la-pipelines ran in Madrid."""
    ours = {"eventDate": "2008-08-06T12:40:32Z"}
    theirs = {"eventDate": 1218019232000}
    assert compare(ours, theirs)["eventDate"][0] == "different"
    assert compare(ours, theirs, "Europe/Madrid")["eventDate"][0] == "equal"
    # A wrong zone, or a date that is wrong for another reason, still shows.
    assert compare(ours, theirs, "Australia/Sydney")["eventDate"][0] == "different"
    assert compare({"eventDate": "2008-08-07T12:40:32Z"}, theirs, "Europe/Madrid")["eventDate"][0] == "different"


def test_what_the_other_side_has_and_we_lack_is_reported():
    record = {**RECORD, "left": 840625, "right": 840631, "speciesGroups": ["Animals", "Fishes"],
              "uuid": "x", "someNewField": 1}  # fmt: skip
    result = compare(DOC, record)
    assert result["left"][0] == result["speciesGroups"][0] == "only_theirs"
    tally = Tally(looked_up=1, found=1)
    tally.add("1001", result, record)
    assert tally.not_compared == {"someNewField": 1}  # uuid is its id, not a value
    assert "not compared: someNewField (1)" in tally.lines()[-1]
    assert tally.as_dict()["fields"]["left"]["known_difference"].startswith("from the portal's names index")


def test_records_the_other_side_generalised_are_set_apart_and_counted():
    """Their coordinates were rounded on purpose, so comparing them would only add noise; but
    the count is shown, because this tool leaves those records exact."""
    generalised = {**RECORD, "sensitive": "generalised", "decimalLatitude": 40.1}
    tally = run([DOC, DOC], lambda value: generalised, sample=5)
    assert (tally.looked_up, tally.found, tally.sensitive) == (2, 0, 2)
    assert not tally.fields
    assert "does NOT generalise" in tally.lines()[1]
    assert tally.as_dict()["sensitive_on_the_other_side"] == 2


def test_an_unexplained_difference_is_marked():
    tally = Tally(looked_up=1, found=1)
    tally.add("1", compare(DOC, {**RECORD, "decimalLatitude": 41.0}))
    assert any(line.startswith("decimalLatitude") and "UNEXPLAINED" in line for line in tally.lines())
