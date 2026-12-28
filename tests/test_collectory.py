"""The collectory asked as la-pipelines asks it. The answers are cut from real ones."""

import json
import urllib.error

import pytest
from conftest import ATTRIBUTION, OCCURRENCES

from gbif2biocache.cli import main
from gbif2biocache.collectory import Collectory, CollectoryError, dataset_key, entry
from gbif2biocache.mapping import DocBuilder

KEY = "73319645-c321-48ed-b923-b3782a203589"
RESOURCE = {
    "uid": "dr1278", "name": "IberArthro", "guid": f"{KEY}/v2.4", "gbifRegistryKey": None,
    "provider": {"name": "An IPT", "uri": "https://collections.example.org/ws/dataProvider/dp2", "uid": "dp2"},
    "institution": {"name": "A department", "uid": "in76"},
    "licenseType": "CC-BY-NC", "licenseVersion": "4.0", "provenance": "Published dataset",
    "contentTypes": ["point occurrence data"], "hubMembership": [{"uid": "dh1", "name": "A hub"}],
}  # fmt: skip
SHARED = {"uid": "dr603", "name": "Repatriated", "guid": "https://ipt.example.org/resource?id=x/v2.12"}
MATCH = {"collectionUid": "co186", "collectionName": "Water beetles", "institutionUid": "in76",
         "institutionName": "A department", "derivedCollCodes": ["IberArthro"]}  # fmt: skip


class FakeCollectory:
    def __init__(self):
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        path = url.split("/ws/", 1)[1]
        if path == "dataResource":
            return [{"uid": "dr603"}, {"uid": "dr1278"}, {"uid": "dr1300"}]
        if path == "dataResource/dr1278":
            return RESOURCE
        if path == "dataResource/dr1300":  # another resource of the same dataset
            return dict(RESOURCE, uid="dr1300", gbifRegistryKey=KEY.upper(), guid="x")
        if path == "dataResource/dr603":
            return SHARED
        if path == "lookup/inst/UMU/coll/IberArthro":
            return MATCH
        if path.startswith("lookup/inst/A%2FB"):  # the web server refuses an escaped slash
            raise urllib.error.HTTPError(url, 400, "Bad Request", None, None)
        if path.startswith("lookup/inst/DOWN"):
            raise urllib.error.HTTPError(url, 500, "Server Error", None, None)
        if path.startswith("lookup/"):  # the real one answers 200 with an error
            return {"error": "unable to find collection with inst code = X and coll code = Y"}
        raise urllib.error.HTTPError(url, 404, "Not Found", None, None)


def collectory():
    return Collectory("https://collections.example.org/ws/", FakeCollectory())


def test_the_dataset_key_of_a_data_resource():
    assert dataset_key(RESOURCE) == KEY  # an IPT adds the version to the guid
    assert dataset_key(dict(RESOURCE, gbifRegistryKey=KEY.upper(), guid="x")) == KEY
    assert dataset_key(SHARED) is None


def test_the_attribution_of_a_data_resource():
    assert entry(RESOURCE) == {
        "dataResourceUid": "dr1278", "dataResourceName": "IberArthro", "dataProviderUid": "dp2",
        "dataProviderName": "An IPT", "license": "CC-BY-NC", "provenance": "Published dataset",
        "contentTypes": ["point occurrence data"], "dataHubUid": ["dh1"], "dataHubName": ["A hub"],
    }  # fmt: skip
    # the institution linked to the data resource is not the record's: la-pipelines takes it
    # from the collection the record's codes are mapped to
    assert "institutionUid" not in entry(RESOURCE)
    defaults = {"institutionCode": "GBIF.ES", "collectionCode": "GBIF-REPATRIADOS", "rights": ""}
    assert entry(dict(SHARED, defaultDarwinCoreValues=defaults))["defaultValues"] == {
        "institutionCode": "GBIF.ES", "collectionCode": "GBIF-REPATRIADOS"}  # fmt: skip
    assert entry(SHARED) == {"dataResourceUid": "dr603", "dataResourceName": "Repatriated"}


def test_a_collection_is_looked_up_once_per_pair_of_codes():
    service = collectory()
    wanted = {"collectionUid": "co186", "collectionName": "Water beetles",
              "institutionUid": "in76", "institutionName": "A department"}  # fmt: skip
    assert service.collection("UMU", "IberArthro") == wanted
    assert service.collection("UMU", "IberArthro") == wanted
    assert service.collection("X", "Y") is None and service.collection("X", "Y") is None
    assert service.requests == 2
    # nothing to look up without both codes
    assert service.collection(None, "IberArthro") is None and service.collection("UMU", " ") is None
    assert service.requests == 2


def test_codes_are_escaped_in_the_address():
    service = collectory()
    assert service.collection("A/B", "C D?") is None  # refused with a 400: no collection, not an error
    assert service.http_json.calls[-1].endswith("/ws/lookup/inst/A%2FB/coll/C%20D%3F")


def test_a_collectory_that_fails_is_an_error_not_a_record_without_collection():
    with pytest.raises(CollectoryError, match="answered 500"):
        collectory().collection("DOWN", "X")
    with pytest.raises(CollectoryError, match="no data resource dr9"):
        collectory().data_resource("dr9")


def test_the_attribution_map_of_a_collectory():
    found, left_out = collectory().attribution_map()
    assert list(found) == [KEY] and found[KEY]["dataResourceUid"] == "dr1278"
    assert left_out == {"dr603": "no GBIF dataset key", "dr1300": "the same GBIF dataset key as dr1278"}


def test_a_document_gets_the_collection_of_its_codes(schema):
    builder = DocBuilder(schema, ATTRIBUTION, collectory=collectory())
    occ = dict(OCCURRENCES[0])
    doc = builder.build(occ, {"gbifID": occ["gbifID"], "institutionCode": "UMU", "collectionCode": "IberArthro"})
    assert (doc["collectionUid"], doc["institutionUid"]) == ("co186", "in76")
    assert (doc["collectionName"], doc["institutionName"]) == ("Water beetles", "A department")
    doc = builder.build(occ, {"gbifID": occ["gbifID"], "institutionCode": "X", "collectionCode": "Y"})
    assert "collectionUid" not in doc
    assert builder.report.as_dict()["unmapped_collections"] == {"X / Y": 1}


def test_the_record_s_own_licence_comes_before_the_collectory_s(schema):
    source = {OCCURRENCES[0]["datasetKey"]: {"dataResourceUid": "dr1", "license": "CC-BY"}}
    builder = DocBuilder(schema, source)
    occ = dict(OCCURRENCES[0])
    published = {"gbifID": occ["gbifID"], "license": "http://creativecommons.org/licenses/by-nc/4.0/"}
    assert builder.build(occ, published)["license"] == "CC-BY-NC 4.0 (Int)"
    assert builder.build(occ, {"gbifID": occ["gbifID"]})["license"] == "CC-BY"
    assert DocBuilder(schema, {occ["datasetKey"]: {"dataResourceUid": "dr1"}}).build(occ, None)["license"] == occ["license"]


def test_the_attribution_command_writes_the_map(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("gbif2biocache.collectory._http_json", FakeCollectory())
    monkeypatch.setattr(Collectory.__init__, "__defaults__", (FakeCollectory(),))
    out = tmp_path / "map.json"
    assert main(["attribution", "--collectory", "https://collections.example.org/ws", "--out", str(out)]) == 0
    assert json.loads(out.read_text())[KEY]["dataResourceUid"] == "dr1278"
    assert "left out: dr603: no GBIF dataset key" in capsys.readouterr().err


def test_default_values_fill_in_what_the_record_lacks(schema):
    defaults = {"institutionCode": "UMU", "collectionCode": "IberArthro"}
    source = {OCCURRENCES[0]["datasetKey"]: {"dataResourceUid": "dr1", "defaultValues": defaults}}
    builder = DocBuilder(schema, source, collectory=collectory())
    occ = dict(OCCURRENCES[0])
    # a record without codes gets the defaults, and the collection they are mapped to
    doc = builder.build(occ, {"gbifID": occ["gbifID"], "institutionCode": None})
    assert (doc["institutionCode"], doc["collectionCode"]) == ("UMU", "IberArthro")
    assert doc["collectionUid"] == "co186" and doc["defaultValuesUsed"] is True
    # the record's own codes stay, as in la-pipelines (putIfAbsent)
    doc = builder.build(occ, {"gbifID": occ["gbifID"], "institutionCode": "X", "collectionCode": "Y"})
    assert (doc["institutionCode"], doc["collectionCode"]) == ("X", "Y")
    assert "collectionUid" not in doc and doc["defaultValuesUsed"] is True
    # a data resource without defaults
    assert DocBuilder(schema, ATTRIBUTION).build(occ, None)["defaultValuesUsed"] is False
