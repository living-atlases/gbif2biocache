import json
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import pytest
from conftest import ATTRIBUTION, OCCURRENCES

from gbif2biocache.mapping import DocBuilder, Options
from gbif2biocache.taxonomy import NameMatcher, from_response

# A real answer of ala-namematching-service (namematching-ws.ala.org.au, /api/search).
REAL = json.loads((Path(__file__).parent / "data" / "namematching-match.json").read_text())
TAXON = {"taxonConceptID": "9756166", "scientificName": "Vinciguerria attenuata", "kingdom": "Animalia",
         "class": "Actinopterygii", "family": "Phosichthyidae", "taxonRank": "species"}  # fmt: skip


class FakeService:
    def __init__(self, by_id=None, by_name=None):
        self.by_id, self.by_name, self.calls = by_id, by_name, []

    def __call__(self, url, body=None):
        self.calls.append((url, body))
        if "/getByTaxonID" in url:
            if isinstance(self.by_id, Exception):
                raise self.by_id
            return self.by_id
        return self.by_name


def test_a_real_answer_becomes_index_fields():
    taxon = from_response(REAL)
    assert taxon["taxonConceptID"] == REAL["taxonConceptID"]
    assert taxon["class"] == "Mammalia" and "classs" not in taxon
    assert (taxon["taxonRank"], taxon["taxonRankID"]) == ("species", 7000)
    assert isinstance(taxon["lft"], int) and isinstance(taxon["rgt"], int)
    assert taxon["speciesGroup"] == ["Animals", "Mammals"]
    assert taxon["vernacularName"] == "Red Kangaroo"


def test_no_match():
    assert from_response({"success": False, "issues": ["noMatch"]}) is None
    assert from_response(None) is None
    assert from_response({"success": True}) is None


def test_match_by_id_asks_once_per_taxon():
    service = FakeService(by_id=REAL)
    matcher = NameMatcher("http://names/", http_json=service)
    assert matcher.match(TAXON)["scientificName"] == "Osphranter rufus"
    assert matcher.match(dict(TAXON)) is matcher.match(TAXON)
    assert matcher.requests == 1
    assert service.calls[0][0] == "http://names/api/getByTaxonID?taxonID=9756166&follow=true"


def test_unknown_id_falls_back_to_the_name():
    service = FakeService(by_id={"success": False}, by_name=REAL)
    matcher = NameMatcher("http://names", http_json=service)
    assert matcher.match(TAXON) is not None
    url, body = service.calls[1]
    assert url == "http://names/api/searchByClassification"
    assert body == {"scientificName": "Vinciguerria attenuata", "kingdom": "Animalia",
                    "clazz": "Actinopterygii", "family": "Phosichthyidae", "rank": "species"}  # fmt: skip


def test_match_by_name_does_not_ask_by_id():
    service = FakeService(by_name=REAL)
    NameMatcher("http://names", by="name", http_json=service).match(TAXON)
    assert [url for url, _ in service.calls] == ["http://names/api/searchByClassification"]


def test_a_404_is_no_match_and_other_errors_stop_the_run():
    not_found = urllib.error.HTTPError("u", 404, "Not Found", {}, None)
    assert NameMatcher("http://n", http_json=FakeService(by_id=not_found, by_name=None)).match(TAXON) is None
    broken = urllib.error.HTTPError("u", 500, "Server Error", {}, None)
    with pytest.raises(urllib.error.HTTPError):
        NameMatcher("http://n", http_json=FakeService(by_id=broken)).match(TAXON)


def test_by_must_be_id_or_name():
    with pytest.raises(ValueError):
        NameMatcher("http://n", by="guess")


def test_documents_take_the_names_index_taxonomy(schema):
    matcher = NameMatcher("http://names", http_json=FakeService(by_id=REAL))
    builder = DocBuilder(schema, ATTRIBUTION, Options(now=datetime(2026, 1, 1, tzinfo=timezone.utc)), matcher)
    doc = builder.build(dict(OCCURRENCES[0]), None)
    assert doc["taxonConceptID"] == REAL["taxonConceptID"]
    assert (doc["lft"], doc["rgt"]) == (REAL["lft"], REAL["rgt"])
    assert doc["speciesGroup"] == ["Animals", "Mammals"]
    assert doc["speciesSubgroup"] == ["Herbivorous Marsupials"]
    assert doc["vernacularName"] == "Red Kangaroo"
    assert doc["class"] == "Mammalia"
    assert doc["names_and_lsid"].split("|")[2] == "Red Kangaroo"
    assert doc["common_name_and_lsid"].startswith("Red Kangaroo|Osphranter rufus|")


def test_taxon_the_names_index_does_not_know_leaves_no_taxonomy(schema):
    matcher = NameMatcher("http://names", http_json=FakeService(by_id={"success": False}, by_name={"success": False}))
    builder = DocBuilder(schema, ATTRIBUTION, matcher=matcher)
    doc = builder.build(dict(OCCURRENCES[0]), None)
    assert "taxonConceptID" not in doc and "lft" not in doc
    assert builder.report.unmatched_taxa == 1


def test_answers_are_kept_between_runs(tmp_path):
    from gbif2biocache.taxonomy import Answers

    calls = []

    def service(url, body=None):
        calls.append(url)
        if "check" in url:
            raise urllib.error.HTTPError(url, 404, "", {}, None)
        return {"success": True, "taxonConceptID": "5", "scientificName": "Puma concolor", "issues": ["noIssue"]}

    verb = {"scientificName": "Puma concolor", "kingdom": "Animalia"}
    first = NameMatcher("http://names", by="verbatim", http_json=service, answers=Answers(str(tmp_path / "names.db")))
    taxon, issues = first.match_record(verb)
    assert first.kingdom_known("Animalia") is None and first.requests == 2
    # another run: the same questions are answered from the file, the one that found nothing too
    second = NameMatcher("http://names", by="verbatim", http_json=service, answers=Answers(str(tmp_path / "names.db")))
    assert second.match_record(verb) == (taxon, issues) and second.kingdom_known("Animalia") is None
    assert second.requests == 0 and len(calls) == 2
    second.match_record({"scientificName": "Lynx pardinus"})
    assert second.requests == 1
