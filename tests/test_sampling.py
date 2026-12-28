"""The portal's spatial layers at each record's point."""

import io
import json
import zipfile

import pytest
from conftest import ATTRIBUTION, OCCURRENCES, VERBATIMS

from gbif2biocache import sampling
from gbif2biocache.convert import convert
from gbif2biocache.mapping import DocBuilder


class Service:
    """A spatial service: two enabled layers, a job that is running at the first look."""

    def __init__(self, rows, state="finished"):
        self.rows, self.state, self.calls, self.looks = rows, state, [], 0

    def __call__(self, url, form=None):
        self.calls.append((url, form))
        if url.endswith("/fields"):
            return json.dumps([{"id": "cl2", "enabled": True}, {"id": "el7", "enabled": True}, {"id": "cl9", "enabled": False}]).encode()
        if url.endswith("/intersect/batch"):
            return b'{"batchId": "b1"}'
        if url.endswith("/intersect/batch/b1"):
            self.looks += 1
            state = "running" if self.looks == 1 else self.state
            return json.dumps({"status": state, "downloadUrl": "http://files/b1.zip"}).encode()
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("sample.csv", "latitude,longitude,cl2,el7\n" + "\n".join(self.rows) + "\n")
        return archive.getvalue()


def test_the_points_are_sampled_in_one_job(monkeypatch):
    service = Service(["40.5,-3.25,Madrid,12.5", "41.0,2.0,,n/a", "bad row"])
    sampler = sampling.Sampler("http://spatial/ws/", http=service, sleep=lambda seconds: None)
    sampler.prepare([(40.5, -3.25), (41.0, 2.0), (40.5, -3.25), (None, 1.0)])
    assert sampler.values(40.5, -3.25) == {"cl2": "Madrid", "el7": 12.5}
    assert sampler.values(41.0, 2.0) == {}  # an empty value, and a number that is not one
    assert sampler.values(None, 2.0) == {}
    posted = [form for url, form in service.calls if form]
    assert posted == [{"fids": "cl2,el7", "points": "40.5,-3.25,41.0,2.0"}]  # enabled layers, each point once
    assert sampler.jobs == 1 and service.looks == 2
    assert sampler.unanswered == 0
    sampler.prepare([(40.5, -3.25)])  # already known: nothing is asked
    assert sampler.jobs == 1


def test_a_job_that_fails_stops_the_conversion():
    sampler = sampling.Sampler("http://spatial/ws", http=Service([], state="error"), sleep=lambda seconds: None)
    with pytest.raises(sampling.SamplingError, match="ended as 'error'"):
        sampler.prepare([(40.5, -3.25)])

    def down(url, form=None):
        raise OSError("connection refused")

    with pytest.raises(sampling.SamplingError, match="connection refused"):
        sampling.Sampler("http://spatial/ws", http=down).prepare([(1.0, 1.0)])


def test_a_document_gets_a_field_per_layer(schema):
    occ = {**OCCURRENCES[0], "decimalLatitude": 40.5, "decimalLongitude": -3.25}
    sampler = sampling.Sampler("http://spatial/ws", http=Service(["40.5,-3.25,Madrid,12.5"]), sleep=lambda seconds: None)
    doc = DocBuilder(schema, ATTRIBUTION, sampler=sampler).build(occ, VERBATIMS[0])
    assert (doc["cl2"], doc["el7"]) == ("Madrid", 12.5)
    without = DocBuilder(schema, ATTRIBUTION, sampler=sampler).build({**occ, "decimalLatitude": None}, VERBATIMS[0])
    assert "cl2" not in without


def test_an_export_is_sampled_by_batches(export_dir, monkeypatch):
    monkeypatch.setattr("gbif2biocache.convert.POINTS_BATCH", 2)

    class Layers:
        asked = []

        def prepare(self, points):
            self.asked.append(list(points))

        def values(self, lat, lng):
            return {"cl2": "Madrid"}

    layers = Layers()
    docs, _ = convert(export_dir, ATTRIBUTION, sampler=layers)
    docs = list(docs)
    assert len(layers.asked) == -(-len(docs) // 2)
    assert all(doc.get("cl2") == "Madrid" for doc in docs if "lat_long" in doc) and any("lat_long" in doc for doc in docs)


def test_a_point_without_an_answer_is_counted_and_small_numbers_go_as_java_writes_them():
    service = Service(["40.5,-3.25,Madrid,12.5"])
    sampler = sampling.Sampler("http://spatial/ws", http=service, sleep=lambda seconds: None)
    sampler.prepare([(40.5, -3.25), (41.15, -2e-05)])
    assert sampler.unanswered == 1 and sampler.values(41.15, -2e-05) == {}
    assert [form["points"] for url, form in service.calls if form] == ["40.5,-3.25,41.15,-2.0E-5"]
