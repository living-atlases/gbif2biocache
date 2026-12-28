"""The portal's authoritative species lists."""

import json

import pytest
from conftest import ATTRIBUTION, OCCURRENCES, VERBATIMS

from gbif2biocache import lists
from gbif2biocache.mapping import DocBuilder

LISTS = [
    {"dataResourceUid": "dr1", "region": "ESP", "isThreatened": True, "isInvasive": False},
    {"dataResourceUid": "dr2", "region": "Madrid", "isThreatened": False, "isInvasive": True},
    {"dataResourceUid": "dr3", "region": "GBR", "isThreatened": True, "isInvasive": False},
    {"dataResourceUid": "dr4", "region": "ESP", "isThreatened": True, "isInvasive": False},
]
ITEMS = {
    "dr1": 'Supplied Name,guid,status\n"Lynx pardinus",2435261,"En peligro"\n"Ursus arctos",2433433,\n"No match",,"x"\n',
    "dr2": "Supplied Name,guid\nLynx pardinus,2435261\n",
    "dr3": "Supplied Name,guid,status\nLynx pardinus,2435261,Vulnerable\n",
    "dr4": "guid,Supplied Name,status\n2435261,Lynx pardinus,Rare\n",  # the id in the first column: la-pipelines does not see it
}


def service(url):
    if "/ws/speciesList" in url:
        return json.dumps({"lists": LISTS}).encode()
    return ITEMS[url.split("/downloadList/")[1].split("?")[0]].encode()


def test_what_a_record_of_a_listed_taxon_gets():
    found = lists.SpeciesLists("http://lists/", http=service, state_name={"Madrid": "Madrid"}.get)
    assert found.fields("2435261", "Spain", "Madrid") == {
        "speciesListUid": ["dr1", "dr2", "dr3"],
        "countryConservation": "En peligro",
        "stateInvasive": "INVASIVE",
    }
    # another province: in the lists, without the status of that one
    assert found.fields("2435261", "Spain", "Toledo") == {"speciesListUid": ["dr1", "dr2", "dr3"], "countryConservation": "En peligro"}
    # a list of a country of two words is never matched: la-pipelines compares UNITED_KINGDOM with the title
    assert "countryConservation" not in found.fields("2435261", "United Kingdom of Great Britain and Northern Ireland", None)
    # an item without a status is in the list, with no conservation status
    assert found.fields("2433433", "Spain", None) == {"speciesListUid": ["dr1"]}
    assert found.fields("999", "Spain", None) == {} and found.fields(None, "Spain", None) == {}
    assert found.unused == ["dr4"]


def test_a_list_stops_at_a_broken_row():
    def broken(url):
        if "/ws/speciesList" in url:
            return json.dumps({"lists": LISTS[:1]}).encode()
        return b"Supplied Name,guid,status\nA,1,x\nbroken row\nB,2,y\n"

    found = lists.SpeciesLists("http://lists", http=broken)
    assert set(found.load()) == {"1"}


def test_a_lists_tool_that_does_not_answer():
    def down(url):
        raise OSError("connection refused")

    with pytest.raises(lists.ListsError, match="connection refused"):
        lists.SpeciesLists("http://lists", http=down).fields("1", "Spain", None)


def test_a_document_of_a_listed_taxon(schema):
    builder = DocBuilder(schema, ATTRIBUTION, species_lists=lists.SpeciesLists("http://lists", http=service))
    doc = builder.build(OCCURRENCES[0], VERBATIMS[0])
    taxon = doc["taxonConceptID"]
    assert "speciesListUid" not in doc

    def with_taxon(url):
        if "/ws/speciesList" in url:
            return json.dumps({"lists": LISTS[:1]}).encode()
        return f"Supplied Name,guid,status\nX,{taxon},Vulnerable\n".encode()

    country = doc["country"]
    region = {"dataResourceUid": "dr1", "region": country, "isThreatened": True}
    listed = lists.SpeciesLists("http://lists", http=lambda url: json.dumps({"lists": [region]}).encode() if "/ws/" in url else with_taxon(url))
    doc = DocBuilder(schema, ATTRIBUTION, species_lists=listed).build(OCCURRENCES[0], VERBATIMS[0])
    assert doc["speciesListUid"] == ["dr1"]
    assert doc.get("countryConservation") == ("Vulnerable" if " " not in country else None)


def test_a_taxon_that_two_items_of_a_list_name_is_in_it_twice(schema):
    """As in la-pipelines: the list is added once per item (the node has `dr888` twice in 104 records of one resource)."""
    taxon = DocBuilder(schema, ATTRIBUTION).build(OCCURRENCES[0], VERBATIMS[0])["taxonConceptID"]

    def http(url):
        if "/ws/" in url:
            return json.dumps({"lists": [{"dataResourceUid": "dr1"}]}).encode()
        return f"Supplied Name,guid,status\nOne name,{taxon},\nAnother name,{taxon},\n".encode()

    doc = DocBuilder(schema, ATTRIBUTION, species_lists=lists.SpeciesLists("http://lists", http=http)).build(OCCURRENCES[0], VERBATIMS[0])
    assert doc["speciesListUid"] == ["dr1", "dr1"]
