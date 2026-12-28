"""The Solr client against a small HTTP server that records what it is sent."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from gbif2biocache.solr import Solr, SolrError, WouldDuplicate, WouldRemoveOthers, is_local, load


class Recorder(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _answer(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, body))
        if self.server.fail_rollback and isinstance(body, dict) and "rollback" in body:
            self._answer(400, {"error": {"msg": "Rollback is currently not supported in SolrCloud mode"}})
        elif self.server.fail and isinstance(body, list) and body:
            self._answer(400, {"error": {"msg": "ERROR: [doc=1] unknown field 'nope'"}})
        else:
            self._answer(200, {"responseHeader": {"status": 0}})

    def do_GET(self):
        self.server.requests.append((self.path, None))
        self._answer(200, {"response": {"numFound": self.server.found, "docs": []}})


@pytest.fixture
def server():
    httpd = HTTPServer(("127.0.0.1", 0), Recorder)
    httpd.requests, httpd.fail, httpd.fail_rollback, httpd.found = [], False, False, 7
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()


def client(server) -> Solr:
    return Solr(f"http://127.0.0.1:{server.server_port}/solr/biocache/")


def test_load_deletes_the_resource_adds_in_batches_and_commits_once(server):
    docs = ({"id": str(n), "dataResourceUid": "dr1"} for n in range(5))
    assert load(client(server), docs, ["dr1", "dr1"], batch=2) == 5
    paths = [path for path, _ in server.requests]
    bodies = [body for _, body in server.requests]
    assert bodies[0] == {"delete": {"query": 'dataResourceUid:"dr1"'}}
    assert [len(body) for body in bodies[1:4]] == [2, 2, 1]
    assert paths[-1] == "/solr/biocache/update?wt=json&commit=true"
    assert sum("commit=true" in path for path in paths) == 1


def test_load_of_nothing_still_clears_the_resource(server):
    assert load(client(server), [], ["dr1"]) == 0
    assert server.requests[0][1] == {"delete": {"query": 'dataResourceUid:"dr1"'}}
    assert len(server.requests) == 2  # the delete and the commit


def test_a_conversion_that_fails_half_way_leaves_solr_untouched(server):
    def docs():
        yield {"id": "1", "dataResourceUid": "dr1"}
        raise RuntimeError("names service down")

    with pytest.raises(RuntimeError, match="names service down"):
        load(client(server), docs(), ["dr1"])
    assert server.requests == []  # not even the delete


def test_when_solr_refuses_a_batch_the_pending_changes_are_rolled_back(server):
    server.fail = True
    with pytest.raises(SolrError, match="unknown field 'nope'"):
        load(client(server), [{"id": "1", "nope": 1}], ["dr1"])
    bodies = [body for _, body in server.requests]
    assert bodies[0] == {"delete": {"query": 'dataResourceUid:"dr1"'}}
    assert bodies[-1] == {"rollback": {}}
    assert not any("commit=true" in path for path, _ in server.requests)


def test_a_failed_rollback_says_the_collection_has_uncommitted_changes(server):
    server.fail = server.fail_rollback = True
    with pytest.raises(SolrError, match="uncommitted changes"):
        load(client(server), [{"id": "1", "nope": 1}], ["dr1"])


def test_solr_refusal_carries_its_message(server):
    server.fail = True
    with pytest.raises(SolrError, match="400.*unknown field 'nope'"):
        client(server).add([{"id": "1", "nope": 1}])


def test_count_and_select_encode_the_query(server):
    solr = client(server)
    assert solr.count('eventDate:[2004-01-01T00:00:00Z TO *]') == 7
    assert "q=eventDate%3A%5B2004-01-01T00%3A00%3A00Z+TO+%2A%5D" in server.requests[0][0]
    solr.select("*:*", fq=["a:1", "b:2"], rows=0)
    assert "fq=a%3A1&fq=b%3A2" in server.requests[1][0]


def test_unreachable_solr():
    with pytest.raises(SolrError, match="cannot reach Solr"):
        Solr("http://127.0.0.1:9/solr/biocache").count()


def test_is_local():
    assert is_local("http://localhost:8983/solr/biocache")
    assert is_local("http://127.0.0.1:8983/solr/biocache")
    assert not is_local("https://solr.example.org/solr/biocache")
    assert not is_local("http://localhost.example.org/solr/biocache")


# -- a data resource that many GBIF datasets share ------------------------------------------

FIELD = "dynamicProperties_gbifDatasetKey"


def test_replacing_by_dataset_leaves_the_rest_of_the_resource(server):
    server.found = 0  # no documents without a dataset key
    docs = [{"id": "1", "dataResourceUid": "dr603", FIELD: "key-a"}]
    assert load(client(server), docs, ["dr603"], datasets=[("dr603", "key-a")], replace="dataset") == 1
    bodies = [body for _, body in server.requests if body is not None]
    assert bodies[0] == {"delete": {"query": f'dataResourceUid:"dr603" AND {FIELD}:"key-a"'}}
    assert not any(body == {"delete": {"query": 'dataResourceUid:"dr603"'}} for body in bodies)


def test_replacing_the_resource_is_refused_when_it_holds_other_datasets(server):
    server.found = 12  # documents of that resource with another dataset key
    with pytest.raises(WouldRemoveOthers, match="12 documents of other GBIF datasets.*--replace dataset"):
        load(client(server), [{"id": "1"}], ["dr603"], datasets=[("dr603", "key-a")])
    asked, changed = server.requests[0][0], [body for _, body in server.requests if body is not None]
    assert "NOT+dynamicProperties_gbifDatasetKey" in asked and "key-a" in asked
    assert changed == []  # nothing was deleted, added or rolled back


def test_replacing_the_resource_goes_on_when_it_holds_only_these_datasets(server):
    server.found = 0
    assert load(client(server), [{"id": "1"}], ["dr1"], datasets=[("dr1", "key-a")]) == 1
    assert {"delete": {"query": 'dataResourceUid:"dr1"'}} in [body for _, body in server.requests]


def test_replacing_by_dataset_needs_the_dataset_keys(server):
    with pytest.raises(SolrError, match="needs the dataset key"):
        load(client(server), [], ["dr1"], replace="dataset")
    assert server.requests == []


def test_replacing_by_dataset_is_refused_when_the_resource_holds_documents_without_a_key(server):
    server.found = 22  # documents of that resource loaded by another tool
    with pytest.raises(WouldDuplicate, match="22 documents without a GBIF dataset key.*--replace resource"):
        load(client(server), [{"id": "1"}], ["dr603"], datasets=[("dr603", "key-a")], replace="dataset")
    asked, changed = server.requests[0][0], [body for _, body in server.requests if body is not None]
    assert "dr603" in asked and "NOT+dynamicProperties_gbifDatasetKey" in asked
    assert changed == []  # nothing was deleted, added or rolled back


def test_replacing_nothing_only_adds(server):
    # A data resource sent in several files: each call adds its documents and removes none.
    docs = [{"id": "1", "dataResourceUid": "dr278", FIELD: "key-a"}, {"id": "2", "dataResourceUid": "dr278", FIELD: "key-a"}]
    assert load(client(server), docs, ["dr278"], datasets=[("dr278", "key-a")], replace="none", batch=1) == 2
    bodies = [body for path, body in server.requests if "/update" in path]
    assert not any(isinstance(body, dict) and "delete" in body for body in bodies)
    assert [len(body) for body in bodies[:2]] == [1, 1]
    assert not any("/select" in path for path, _ in server.requests)  # and asks nothing first


def test_a_solr_that_does_not_answer_in_time_is_an_error_of_its_own(server, monkeypatch):
    def late(*args, **kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr("urllib.request.urlopen", late)
    with pytest.raises(SolrError, match="did not answer /update in 1800 s"):
        client(server).commit()


def test_a_load_without_commit_leaves_it_to_the_collection(server):
    docs = [{"id": "1", "dataResourceUid": "dr278"}]
    assert load(client(server), docs, ["dr278"], replace="none", commit=False) == 1
    assert not any("commit=true" in path for path, _ in server.requests)
