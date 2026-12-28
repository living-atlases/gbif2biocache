"""Checks against a running ala-namematching-server on the name index of the portal.

`scripts/names-up.sh` starts one; without it these tests are skipped, and the skip says so.
The expected values are those of the index built from the GBIF backbone of 2023-08-28
(namematching-gbif-backbone-lucene-8-2024101001), set NAMES_BACKBONE_2023=1 to check them.
"""

from __future__ import annotations

import os
import urllib.error
import urllib.parse
import urllib.request

import pytest

from gbif2biocache.taxonomy import NameMatcher

NAMES_URL = os.environ.get("G2B_NAMES_URL", "http://127.0.0.1:9179")

pytestmark = pytest.mark.solr


@pytest.fixture(scope="module")
def matcher():
    try:
        urllib.request.urlopen(f"{NAMES_URL}/api/search?q=Animalia", timeout=3).close()
    except (urllib.error.URLError, OSError):
        pytest.skip(f"no names server at {NAMES_URL}: start it with scripts/names-up.sh")
    return NameMatcher(NAMES_URL, by="id")


def test_a_taxon_id_brings_its_nested_set_values(matcher):
    kingdom = matcher.match({"taxonConceptID": "1", "scientificName": "Animalia"})
    assert kingdom is not None
    assert int(kingdom["lft"]) < int(kingdom["rgt"])
    species = matcher.match({"taxonConceptID": "5231190", "scientificName": "Passer domesticus"})
    assert species is not None
    assert int(kingdom["lft"]) < int(species["lft"]) <= int(species["rgt"]) < int(kingdom["rgt"])


@pytest.mark.skipif(not os.environ.get("NAMES_BACKBONE_2023"), reason="values of one index: set NAMES_BACKBONE_2023=1")
def test_values_of_the_2023_backbone_index(matcher):
    species = matcher.match({"taxonConceptID": "5231190", "scientificName": "Passer domesticus"})
    assert (species["lft"], species["rgt"]) == (538482, 538512)
    assert "Birds" in species["speciesGroup"]
    # a synonym answers with the accepted taxon and its values
    synonym = matcher.match({"taxonConceptID": "10000006", "scientificName": "Clathrofenella cerithina"})
    assert synonym["taxonConceptID"] == "6497659"
    assert (synonym["lft"], synonym["rgt"]) == (1247263, 1247263)


# -- biocache-service turns a taxon into its lft-rgt range ---------------------------------

WS_URL = os.environ.get("G2B_WS_URL", "http://localhost:8985")
SOLR_URL = os.environ.get("G2B_SOLR_URL", "http://localhost:8984/solr/biocache")
UID = "dr999003"


def _json(url: str):
    import json

    with urllib.request.urlopen(url, timeout=60) as response:
        return json.loads(response.read())


@pytest.fixture(scope="module")
def loaded(matcher, tmp_path_factory, schema):
    """The fixture records, matched against the names server and loaded into the local Solr."""
    from conftest import DATASET, OCCURRENCES, VERBATIMS, write_table

    from gbif2biocache.convert import convert
    from gbif2biocache.solr import Solr, load

    try:
        title = _json(f"{WS_URL}/occurrences/search?q=lsid:1&pageSize=0").get("queryTitle") or ""
    except (urllib.error.URLError, OSError):
        pytest.skip(f"no biocache-service at {WS_URL}: start it with scripts/e2e-up.sh")
    if "Animalia" not in title:
        pytest.skip("biocache-service has no names server: start scripts/e2e-up.sh with NAMES_INDEX and NAMES_JAR")
    root = tmp_path_factory.mktemp("names") / "export"
    write_table(root / "occurrence" / "part-0.parquet", "occurrence", OCCURRENCES)
    write_table(root / "verbatim" / "part-0.parquet", "verbatim", VERBATIMS)
    attribution = {DATASET: {"dataResourceUid": UID, "dataResourceName": "gbif2biocache names test"}}
    docs, _ = convert(root, attribution, schema, matcher=matcher)
    docs = list(docs)
    if not any(doc.get("lft") for doc in docs):
        pytest.skip("the name index has none of the fixture's taxa (they are GBIF backbone keys)")
    client = Solr(SOLR_URL)
    load(client, docs, [UID])
    yield docs
    client.delete_data_resource(UID)
    client.commit()


@pytest.mark.parametrize("rank", ["kingdomID", "familyID", "genusID", "taxonConceptID"])
def test_a_search_by_taxon_finds_everything_under_it(loaded, rank):
    taxa = {doc[rank] for doc in loaded if doc.get(rank) and doc.get("lft")}
    assert taxa
    for taxon in taxa:
        under = sum(1 for doc in loaded if taxon in {doc.get(name) for name in
                    ("kingdomID", "phylumID", "classID", "orderID", "familyID", "genusID", "speciesID", "taxonConceptID")})  # fmt: skip
        query = urllib.parse.urlencode({"q": f"lsid:{taxon}", "fq": f"dataResourceUid:{UID}", "pageSize": 0})
        assert _json(f"{WS_URL}/occurrences/search?{query}")["totalRecords"] == under, (rank, taxon)
