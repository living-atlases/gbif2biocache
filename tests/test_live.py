"""Against the real things: a Solr with the biocache configset, and biocache-service 3.8.1
reading it. `scripts/e2e-up.sh` starts both; without them these tests are skipped, and the
skip says so.

They load the small fixture export under a data resource of their own (dr999001) and remove
it at the end, so they can run next to anything else loaded in that Solr.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request

import pytest
from conftest import DATASET

from gbif2biocache.convert import convert
from gbif2biocache.mapping import record_uuid
from gbif2biocache.solr import Solr, load

SOLR_URL = os.environ.get("G2B_SOLR_URL", "http://localhost:8984/solr/biocache")
WS_URL = os.environ.get("G2B_WS_URL", "http://localhost:8985")
UID = "dr999001"
MINE = f"dataResourceUid:{UID}"
ATTRIBUTION = {DATASET: {"dataResourceUid": UID, "dataResourceName": "gbif2biocache live test"}}

pytestmark = pytest.mark.solr


def _up(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError):
        return False


@pytest.fixture(scope="module")
def solr(tmp_path_factory, schema):
    if not _up(f"{SOLR_URL}/admin/ping"):
        pytest.skip(f"no Solr at {SOLR_URL}: start it with scripts/solr-up.sh")
    from conftest import OCCURRENCES, VERBATIMS, write_table

    root = tmp_path_factory.mktemp("live") / "export"
    write_table(root / "occurrence" / "part-0.parquet", "occurrence", OCCURRENCES)
    write_table(root / "verbatim" / "part-0.parquet", "verbatim", VERBATIMS)
    client = Solr(SOLR_URL)
    docs, _ = convert(root, ATTRIBUTION, schema)
    assert load(client, docs, [UID]) == 3
    client.export_dir = root
    yield client
    client.delete_data_resource(UID)
    client.commit()


@pytest.fixture(scope="module")
def ws(solr):
    if not _up(f"{WS_URL}/index/fields"):
        pytest.skip(f"no biocache-service at {WS_URL}: start it with scripts/e2e-up.sh")

    def get(path: str, **params):
        query = urllib.parse.urlencode(params, doseq=True)
        with urllib.request.urlopen(f"{WS_URL}{path}?{query}", timeout=60) as response:
            body = response.read()
            if response.headers.get_content_type() == "application/json":
                return json.loads(body)
            return response.headers.get_content_type(), body

    return get


# -- Solr accepts the documents and answers the queries biocache-service builds ------------


def test_solr_took_every_document(solr):
    assert solr.count(MINE) == 3


def test_loading_again_replaces_and_does_not_duplicate(solr, schema):
    docs, _ = convert(solr.export_dir, ATTRIBUTION, schema)
    assert load(solr, docs, [UID]) == 3
    assert solr.count(MINE) == 3


@pytest.mark.parametrize(
    "query, expected",
    [
        ("text:attenuata", 1),  # copyField into text
        ("taxonConceptID:9756166", 1),
        ("eventDate:[1972-01-01T00:00:00Z TO 1973-01-01T00:00:00Z]", 1),
        ("occurrence_year:[1970-01-01T00:00:00Z TO 1980-01-01T00:00:00Z]", 1),  # copyField
        ("spatiallyValid:false", 1),
        ("-lat_long:*", 2),
        ('geohash:"Intersects(POLYGON((-10 35, 5 35, 5 45, -10 45, -10 35)))"', 1),
        ("{!geofilt sfield=location pt=40.4168,-3.7038 d=1}", 1),
        ("{!geofilt sfield=location pt=0,0 d=1}", 0),
        ("identifiedBy:\"L. Okafor\"", 1),
        ("dynamicProperties_gbifID:1001", 1),
        ("raw_scientificName:*", 3),
    ],
)
def test_solr_queries(solr, query, expected):
    found = solr.select(query if query.startswith("{!") else f"({query})", fq=MINE, rows=0)
    assert found["response"]["numFound"] == expected, query


def test_solr_sort_and_facets_biocache_service_uses(solr):
    # The default sort of biocache-service, and its filter that hides nested annotation docs.
    result = solr.select("*:*", fq=[MINE, "-_nest_parent_:*"], sort="firstLoadedDate desc", rows=3, fl="id")
    assert len(result["response"]["docs"]) == 3
    result = solr.select(
        "*:*", fq=MINE, rows=0, facet="true", **{"facet.field": ["point-1", "country", "decade", "taxonRank"]}
    )
    fields = result["facet_counts"]["facet_fields"]
    assert fields["point-1"][:2] == ["40,-4", 1]
    assert "Spain" in fields["country"] and "1970" in fields["decade"]


def test_solr_refuses_a_field_outside_the_schema(solr):
    """Proof the schema check matters: Solr itself rejects what the builder would have dropped."""
    from gbif2biocache.solr import SolrError

    with pytest.raises(SolrError, match="unknown field"):
        solr.add([{"id": "g2b-bad", "dataResourceUid": UID, "notABiocacheField": "x"}])


def test_a_load_solr_refuses_leaves_the_resource_as_it_was(solr):
    """The delete of a failed load is rolled back on a real Solr: the three documents stay."""
    from gbif2biocache.solr import SolrError

    bad = [{"id": "g2b-bad", "dataResourceUid": UID, "notABiocacheField": "x"}]
    with pytest.raises(SolrError):
        load(solr, bad, [UID])
    solr.commit()  # what the next loader on this collection would do
    assert solr.count(MINE) == 3


# -- biocache-service 3.8.1 serves them ----------------------------------------------------


def test_ws_search(ws):
    result = ws("/occurrences/search", q="*:*", fq=MINE, pageSize=10, facets="country,scientificName")
    assert result["status"] == "OK" and result["totalRecords"] == 3
    record = next(o for o in result["occurrences"] if o["uuid"] == record_uuid(1001))
    assert record["scientificName"] == "Vinciguerria attenuata"
    assert record["taxonConceptID"] == "9756166"
    assert record["raw_scientificName"] == "Vinciguerria attenuata (Cocco, 1838)"
    assert record["country"] == "Spain"
    assert (record["decimalLatitude"], record["decimalLongitude"]) == (40.4168, -3.7038)
    assert record["year"] == 1972
    assert record["basisOfRecord"] == "PRESERVED_SPECIMEN"
    assert record["dataResourceUid"] == UID
    assert record["namesLsid"] == "Vinciguerria attenuata|9756166||Animalia|Phosichthyidae"
    assert record["latLong"] == "40.4168,-3.7038"
    assert record["spatiallyValid"] is True
    facets = {f["fieldName"]: {r["label"]: r["count"] for r in f["fieldResult"]} for f in result["facetResults"]}
    assert facets["country"]["Spain"] == 1


@pytest.mark.parametrize(
    "params, expected",
    [
        ({"q": "text:attenuata"}, 1),
        ({"q": "year:[1970 TO 1975]"}, 1),
        ({"q": "*:*", "wkt": "POLYGON((-10 35,5 35,5 45,-10 45,-10 35))"}, 1),
        ({"q": "*:*", "lat": 40.4168, "lon": -3.7038, "radius": 5}, 1),
        ({"q": "*:*", "lat": 0, "lon": 0, "radius": 5}, 0),
        ({"q": "country:Spain"}, 1),
        ({"q": "taxonRank:subspecies"}, 1),
    ],
)
def test_ws_queries(ws, params, expected):
    result = ws("/occurrences/search", fq=MINE, pageSize=0, facet="off", **params)
    assert result["status"] == "OK", result.get("errorMessage")
    assert result["totalRecords"] == expected, params


def test_ws_search_by_taxon_needs_lft_when_there_is_a_names_service(ws):
    """biocache-service asks its names service for the taxon's lft-rgt range and searches that
    range. These records were converted without --namematching and have no lft: with a names
    service that knows the taxon they are not found by it; without one the id is searched as
    it is. tests/test_live_names.py has the other side: with lft, everything under a taxon."""
    result = ws("/occurrences/search", q="taxonConceptID:9756166", fq=MINE, pageSize=0, facet="off")
    assert result["status"] == "OK", result.get("errorMessage")
    turned_into_a_range = "Vinciguerria" in (result.get("queryTitle") or "")
    assert result["totalRecords"] == (0 if turned_into_a_range else 1)


def test_ws_record_page(ws):
    record = ws(f"/occurrences/{record_uuid(1001)}")
    assert record["raw"]["classification"]["scientificName"] == "Vinciguerria attenuata (Cocco, 1838)"
    assert record["processed"]["classification"]["scientificName"] == "Vinciguerria attenuata"
    assert record["processed"]["classification"]["taxonConceptID"] == "9756166"
    assert record["processed"]["location"]["country"] == "Spain"
    assert record["processed"]["attribution"]["dataResourceUid"] == UID
    assert record["raw"]["occurrence"]["catalogNumber"] == "GCRL 19915"
    assert record["processed"]["event"]["eventDate"] == "1972-02-18"


def test_ws_map_tile(ws):
    content_type, body = ws(
        "/ogc/wms/reflect", q="*:*", fq=MINE, BBOX="-10,35,5,45", WIDTH=256, HEIGHT=256,
        SRS="EPSG:4326", FORMAT="image/png", ENV="color:cd3844;size:4;opacity:1",
    )  # fmt: skip
    assert content_type == "image/png"
    assert body[:8] == b"\x89PNG\r\n\x1a\n" and len(body) > 200


def test_ws_facet_and_field_listing(ws):
    facets = ws("/occurrence/facets", q="*:*", fq=MINE, facets="basisOfRecord")
    labels = {r["label"]: r["count"] for r in facets[0]["fieldResult"]}
    # biocache-service shows its own labels for the values of basisOfRecord.
    assert labels == {"Human observation": 2, "Preserved specimen": 1}
    names = {field["name"] for field in ws("/index/fields")}
    assert {"taxonConceptID", "dataResourceUid", "decimalLatitude"} <= names
