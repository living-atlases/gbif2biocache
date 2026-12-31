import io
import json
import urllib.parse

import pytest

from gbif2biocache import fetch

KEY = "001db2b9-e713-43e4-ac5d-2c52ef009ef1"
BUCKET = "https://bucket.example.org"
OBJECTS = {
    f"{KEY}/222/_SUCCESS": b"",
    f"{KEY}/222/occurrence/old.parquet": b"old",
    f"{KEY}/223/_SUCCESS": b"",
    f"{KEY}/223/_export.json": b'{"version": "1.2.0"}',
    f"{KEY}/223/occurrence/_SUCCESS": b"",
    f"{KEY}/223/occurrence/_gbif_schema.json": b"{}",
    f"{KEY}/223/occurrence/part-0.zstd.parquet": b"occurrences",
    f"{KEY}/223/verbatim/part-0.zstd.parquet": b"verbatims",
    f"{KEY}/223/multimedia/part-0.zstd.parquet": b"media",
    f"{KEY}/224/occurrence/part-0.zstd.parquet": b"half written",  # no _SUCCESS
}
# LastModified of some objects, as the bucket's listing gives it
MODIFIED = {
    f"{KEY}/222/_SUCCESS": "2026-11-02T08:00:00.000Z",
    f"{KEY}/223/_SUCCESS": "2026-12-04T09:41:12.000Z",
    f"{KEY}/223/occurrence/_SUCCESS": "2026-12-04T09:40:58.000Z",
}


def bucket(page_size=1000):
    """An opener that answers like a public S3 bucket: a paged XML listing, and the objects."""
    calls = []

    def opener(url):
        calls.append(url)
        parsed = urllib.parse.urlparse(url)
        query = urllib.parse.parse_qs(parsed.query)
        if "list-type" not in query:
            return io.BytesIO(OBJECTS[urllib.parse.unquote(parsed.path.lstrip("/"))])
        keys = sorted(key for key in OBJECTS if key.startswith(query["prefix"][0]))
        start = int(query.get("continuation-token", ["0"])[0])
        page = keys[start : start + page_size]
        more = start + page_size < len(keys)
        xml = '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        xml += f"<IsTruncated>{'true' if more else 'false'}</IsTruncated>"
        if more:
            xml += f"<NextContinuationToken>{start + page_size}</NextContinuationToken>"
        xml += "".join(
            f"<Contents><Key>{key}</Key>" + (f"<LastModified>{MODIFIED[key]}</LastModified>" if key in MODIFIED else "") + "</Contents>"
            for key in page
        )
        return io.BytesIO((xml + "</ListBucketResult>").encode())

    opener.calls = calls
    return opener


def test_listing_follows_pages():
    opener = bucket(page_size=3)
    assert fetch.list_keys(BUCKET, f"{KEY}/", opener) == sorted(OBJECTS)
    assert len(opener.calls) == 4


def test_latest_attempt_is_the_highest_finished_one():
    assert fetch.latest_attempt(list(OBJECTS), KEY) == "223"
    with pytest.raises(fetch.NoExport):
        fetch.latest_attempt([f"{KEY}/224/occurrence/p.parquet"], KEY)


def test_fetch_downloads_the_two_tables_of_the_latest_attempt(tmp_path):
    target = fetch.fetch(BUCKET, KEY, tmp_path, bucket())
    assert target == tmp_path / KEY / "223"
    files = sorted(str(p.relative_to(target)) for p in target.rglob("*") if p.is_file() and p.name != fetch.NOTE)
    assert files == ["_export.json", "occurrence/part-0.zstd.parquet", "verbatim/part-0.zstd.parquet"]
    assert (target / "occurrence" / "part-0.zstd.parquet").read_bytes() == b"occurrences"


def test_dataset_that_is_not_in_the_bucket(tmp_path):
    with pytest.raises(fetch.NoExport, match="no finished export"):
        fetch.fetch(BUCKET, "00000000-0000-0000-0000-000000000000", tmp_path, bucket())


def test_fetch_downloads_the_pipelines_layout(tmp_path, monkeypatch):
    nested = "8360b042-f762-11e1-a439-00145eb45e9a"
    monkeypatch.setitem(OBJECTS, f"{nested}/1/Occurrence/_SUCCESS", b"")
    monkeypatch.setitem(OBJECTS, f"{nested}/1/Occurrence/part-0.zstd.parquet", b"first")
    monkeypatch.setitem(OBJECTS, f"{nested}/3/Occurrence/_SUCCESS", b"")
    monkeypatch.setitem(OBJECTS, f"{nested}/3/Occurrence/_gbif_schema.json", b"{}")
    monkeypatch.setitem(OBJECTS, f"{nested}/3/Occurrence/part-0.zstd.parquet", b"third")
    monkeypatch.setitem(OBJECTS, f"{nested}/3/Event/part-0.zstd.parquet", b"events")
    monkeypatch.setitem(OBJECTS, f"{nested}/4/Occurrence/part-0.zstd.parquet", b"half written")
    target = fetch.fetch(BUCKET, nested, tmp_path, bucket())
    assert target == tmp_path / nested / "3"
    files = sorted(str(p.relative_to(target)) for p in target.rglob("*") if p.is_file() and p.name != fetch.NOTE)
    assert files == ["Occurrence/part-0.zstd.parquet"]
    assert (target / "Occurrence" / "part-0.zstd.parquet").read_bytes() == b"third"


def test_fetch_takes_the_slice_of_a_country_when_there_is_one(tmp_path, monkeypatch):
    world = "50c9509d-22c7-4a22-a47d-8c48425ef4a7"
    for attempt, countries in (("237", ("ES", "PT")), ("238", ("PT",))):
        for country in countries:
            base = f"{world}/{attempt}/country_splits/Occurrence/{country}"
            monkeypatch.setitem(OBJECTS, f"{base}/_SUCCESS", b"")
            monkeypatch.setitem(OBJECTS, f"{base}/part-0.zstd.parquet", f"{attempt} {country}".encode())
    monkeypatch.setitem(OBJECTS, f"{world}/238/Occurrence/_SUCCESS", b"")
    monkeypatch.setitem(OBJECTS, f"{world}/238/Occurrence/part-0.zstd.parquet", b"the whole world")
    # Spain's slice is finished in attempt 237 only
    target = fetch.fetch(BUCKET, world, tmp_path / "es", bucket(), countries=["es"])
    files = sorted(str(p.relative_to(target)) for p in target.rglob("*") if p.is_file() and p.name != fetch.NOTE)
    assert target.name == "237" and files == ["country_splits/Occurrence/ES/part-0.zstd.parquet"]
    # Portugal's is in 238, the newest
    assert fetch.fetch(BUCKET, world, tmp_path / "pt", bucket(), countries=["PT"]).name == "238"
    # a country without a slice, or no country: the whole dataset of the latest attempt
    for countries in (["FR"], None):
        target = fetch.fetch(BUCKET, world, tmp_path / str(countries), bucket(), countries=countries)
        files = sorted(str(p.relative_to(target)) for p in target.rglob("*") if p.is_file() and p.name != fetch.NOTE)
        assert target.name == "238" and files == ["Occurrence/part-0.zstd.parquet"]


def test_fetch_notes_the_attempt_and_when_its_success_was_written(tmp_path):
    target = fetch.fetch(BUCKET, KEY, tmp_path, bucket())
    note = json.loads((target / fetch.NOTE).read_text())
    assert note == {"datasetKey": KEY, "attempt": "223", "successAt": "2026-12-04T09:41:12.000Z"}
    assert fetch.export_version(target) == ("223", "2026-12-04T09:41:12.000Z")


def test_the_success_of_what_is_taken():
    objects = [
        (f"{KEY}/5/Occurrence/_SUCCESS", "2026-12-01T00:00:00.000Z"),
        (f"{KEY}/5/Event/_SUCCESS", "2026-12-02T00:00:00.000Z"),  # the newer of the two
        (f"{KEY}/5/country_splits/Occurrence/ES/_SUCCESS", "2026-12-03T00:00:00.000Z"),
        (f"{KEY}/5/country_splits/Occurrence/PT/_SUCCESS", "2026-12-05T00:00:00.000Z"),
        (f"{KEY}/4/Occurrence/_SUCCESS", "2026-12-09T00:00:00.000Z"),  # another attempt
    ]
    assert fetch.success_at(objects, KEY, "5") == "2026-12-02T00:00:00.000Z"
    assert fetch.success_at(objects, KEY, "5", ["country_splits/Occurrence/ES/"]) == "2026-12-03T00:00:00.000Z"
    assert fetch.success_at(objects, KEY, "6") is None


def test_an_export_without_a_note_takes_the_attempt_from_its_folder(tmp_path):
    for name, attempt in (("223", "223"), ("attempt=142", "142"), ("export", None)):
        (tmp_path / name).mkdir()
        assert fetch.export_version(tmp_path / name) == (attempt, None)
