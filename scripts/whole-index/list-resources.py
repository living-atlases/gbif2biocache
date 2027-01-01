"""List the data resources of a portal that have an export in GBIF's bucket: the list
convert-all.py takes. Per resource: its uid, the key of its dataset in GBIF, the latest attempt
of the export that finished, the records the portal has of it today, the bytes of the export
and when GBIF wrote that attempt's _SUCCESS (`successAt`).
It only reads: the collectory, one facet query of biocache-service and the listings of the bucket,
and, with --collection, one facet query of a Solr collection.

    python list-resources.py --collectory https://collections.example.org/ws \
        --biocache https://biocache-ws.example.org --out work/conf/resources.json

With --status-out it also writes the status of every data resource the portal has records of,
those without a dataset key or a finished export too, for the toolkit to show. With --collection
(a collection or alias of Solr) that status says, per resource, whether what the collection has
of it is the latest export or an older one; a collection that does not exist has nothing of any
(`collectionExists` false).
"""

from __future__ import annotations

import argparse
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

BUCKET = "https://gbif-pipelines-experimental.s3.eu-north-1.amazonaws.com/"
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# The fields gbif2biocache writes in every document: which export of GBIF it comes from
ATTEMPT_FIELD = "dynamicProperties_gbifAttempt"
SUCCESS_AT_FIELD = "dynamicProperties_gbifSuccessAt"
STATUSES = ("loaded", "outdated", "available", "missing", "noKey")


def get(url: str, timeout: int = 120, data: dict | None = None) -> bytes:
    """The body of a GET, or of a POST of a form when there is data."""
    body = urllib.parse.urlencode(data).encode() if data else None
    with urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=timeout) as response:
        return response.read()


def records_per_resource(biocache: str) -> dict[str, int]:
    found = json.loads(get(f"{biocache}/occurrences/search?q=*:*&pageSize=0&facets=dataResourceUid&flimit=5000"))
    counts = {}
    for value in found["facetResults"][0]["fieldResult"]:
        uid = re.search(r'dataResourceUid:"?(dr\d+)', value.get("fq") or "")
        if uid:
            counts[uid.group(1)] = value["count"]
    return counts


def dataset_key(resource: dict) -> str | None:
    """The key of the resource's dataset in GBIF, as the collectory has it."""
    detail = json.loads(get(resource["uri"]))
    key = str(detail.get("gbifRegistryKey") or detail.get("guid") or "").lower()
    return key if UUID.match(key) else None


def listing(bucket: str, key: str) -> list[tuple[str, int, str | None]]:
    """Every file of a dataset in the bucket: (name, bytes, LastModified)."""
    files, token = [], None
    while True:
        query = {"list-type": "2", "prefix": f"{key}/", "max-keys": "1000"}
        if token:
            query["continuation-token"] = token
        text = get(bucket + "?" + urllib.parse.urlencode(query)).decode()
        found = re.findall(r"<Key>([^<]+)</Key>(?:\s*<LastModified>([^<]+)</LastModified>)?.*?<Size>(\d+)</Size>", text)
        files += [(name, int(size), modified or None) for name, modified, size in found]
        more = re.search(r"<NextContinuationToken>([^<]+)<", text)
        if not more:
            return files
        token = more.group(1)


def latest_export(files: list[tuple]) -> tuple[int, int] | None:
    """The latest attempt that finished (it has `Occurrence/_SUCCESS`) and the bytes of its
    Parquet files. None when no attempt did: a dataset that is only in slices by country has
    no `Occurrence` folder of its own."""
    finished, size = set(), {}
    for name, bytes_, *_ in files:
        parts = name.split("/")
        if len(parts) < 4 or not parts[1].isdigit() or parts[2] != "Occurrence":
            continue
        attempt = int(parts[1])
        if parts[3] == "_SUCCESS":
            finished.add(attempt)
        elif parts[3].endswith(".parquet"):
            size[attempt] = size.get(attempt, 0) + bytes_
    if not finished:
        return None
    return max(finished), size.get(max(finished), 0)


def success_at(files: list[tuple], attempt: int) -> str | None:
    """When GBIF wrote the `Occurrence/_SUCCESS` of an attempt: its LastModified in the bucket."""
    for name, _, *modified in files:
        parts = name.split("/")
        if len(parts) == 4 and parts[1:] == [str(attempt), "Occurrence", "_SUCCESS"]:
            return modified[0] if modified else None
    return None


def instant(value) -> datetime | None:
    """A time as S3 or Solr give it (`…:00.000Z`, `…:00Z`, or milliseconds since 1970), so two
    can be compared whatever their form."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000, timezone.utc)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def iso(value) -> str | None:
    """A time from Solr as text: a date stays as Solr wrote it, milliseconds become a date."""
    if isinstance(value, (int, float)):
        return instant(value).strftime("%Y-%m-%dT%H:%M:%SZ")
    return value or None


class NoCollection(Exception):
    """Solr has no collection or alias of that name."""


def facet_query(attempts: bool) -> str:
    """Per data resource: the attempts and _SUCCESS times its documents say, and its last load."""
    per_resource = {"loadedAt": "max(lastLoadDate)"}
    if attempts:
        per_resource["attempts"] = {"type": "terms", "field": ATTEMPT_FIELD, "limit": -1}
        per_resource["successes"] = {"type": "terms", "field": SUCCESS_AT_FIELD, "limit": -1}
    return json.dumps({"drs": {"type": "terms", "field": "dataResourceUid", "limit": -1, "facet": per_resource}})


def loaded_per_resource(collection: str) -> tuple[dict[str, dict], str]:
    """What a collection has of each data resource, and how to compare it with the bucket:
    "attempt" when its documents say their attempt (gbif2biocache wrote them), "date" when they
    do not (la-pipelines did). A Solr without the attempt field refuses the first query; the
    second asks only the date of the last load. Raises NoCollection when Solr has no collection
    or alias of that name: it answers 404."""
    try:
        body = json.loads(get(f"{collection}/select", 300, {"q": "*:*", "rows": 0, "wt": "json", "json.facet": facet_query(True)}))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise NoCollection(collection) from error
        if error.code != 400:
            raise
        body = json.loads(get(f"{collection}/select", 300, {"q": "*:*", "rows": 0, "wt": "json", "json.facet": facet_query(False)}))
    loaded, any_attempt = {}, False
    for bucket in body.get("facets", {}).get("drs", {}).get("buckets", []):
        attempts = sorted(int(b["val"]) for b in bucket.get("attempts", {}).get("buckets", []) if str(b["val"]).isdigit())
        successes = sorted((str(b["val"]) for b in bucket.get("successes", {}).get("buckets", [])), key=instant)
        any_attempt = any_attempt or bool(attempts)
        loaded[str(bucket["val"])] = {
            "documents": bucket.get("count", 0), "attempts": attempts, "successes": successes, "loadedAt": iso(bucket.get("loadedAt"))}  # fmt: skip
    return loaded, "attempt" if any_attempt else "date"


def status_of(row: dict, loaded: dict | None, compared_by: str | None) -> tuple[str, list[str]]:
    """The status of a data resource and why. `row` has its key, attempt and successAt (the
    latest export that finished); `loaded`, what the collection has of it (None when nothing).
    With several attempts in the collection the lowest counts: the resource is outdated if any
    part of it is. A resource without attempts in a collection compared by attempt (loaded
    before the documents said it) is compared by the date of its last load."""
    if not row.get("key"):
        return "noKey", []
    if row.get("attempt") is None:
        return "missing", []
    if compared_by is None or not loaded or not loaded.get("documents"):
        return "available", []
    success, loaded_success = instant(row.get("successAt")), instant((loaded.get("successes") or [None])[0])
    if compared_by == "attempt" and loaded.get("attempts"):
        lowest = loaded["attempts"][0]
        if lowest < row["attempt"]:
            return "outdated", ["attempt"]
        if lowest == row["attempt"] and success and loaded_success and loaded_success < success:
            return "outdated", ["reprocessed"]
        return "loaded", []
    loaded_at = instant(loaded.get("loadedAt"))
    if success and loaded_at and success > loaded_at:
        return "outdated", ["newer"]
    return "loaded", []


def status_document(
    counts: dict[str, int], names: dict[str, str], keys: dict[str, str], exports: dict[str, dict],
    loaded: dict[str, dict], compared_by: str | None, collection: str | None, synced_at: str,
    collection_exists: bool | None = None, bucket: str | None = None,
) -> dict:  # fmt: skip
    """The status of every data resource the portal has records of (`counts`): `keys` maps a uid
    to its dataset key, `exports` to its latest finished export (attempt, successAt, bytes).
    `collectionExists` is null without a collection, else whether it exists (by default, yes)."""
    resources = []
    for uid in sorted(counts, key=lambda uid: (-counts[uid], uid)):
        export = exports.get(uid) or {}
        mine = loaded.get(uid) if compared_by else None
        row = {"dr": uid, "name": names.get(uid), "key": keys.get(uid), "records": counts[uid],
               "attempt": export.get("attempt"), "successAt": export.get("successAt"), "bytes": export.get("bytes"),
               "loadedAttempt": (mine["attempts"] or [None])[0] if mine else None,
               "loadedSuccessAt": (mine["successes"] or [None])[0] if mine else None,
               "loadedAt": mine["loadedAt"] if mine else None}  # fmt: skip
        row["status"], row["reasons"] = status_of(row, mine, compared_by)
        resources.append(row)
    total = {status: 0 for status in STATUSES}
    records = dict(total)
    for row in resources:
        total[row["status"]] += 1
        records[row["status"]] += row["records"]
    return {
        "syncedAt": synced_at, "bucket": bucket, "collection": collection,
        "collectionExists": None if collection is None else collection_exists is not False, "comparedBy": compared_by,
        "counts": {"all": len(resources), **total}, "records": {"all": sum(records.values()), **records},
        "resources": resources,
    }  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--collectory", required=True, help="the collectory's web services: https://…/ws")
    parser.add_argument("--biocache", required=True, help="biocache-service")
    parser.add_argument("--bucket", default=BUCKET)
    parser.add_argument("--out", required=True)
    parser.add_argument("--status-out", help="also write the status of every data resource the portal has records of")
    parser.add_argument("--collection", help="a Solr collection or alias to compare with: http://solr-1:8983/solr/g2b-test-…")
    args = parser.parse_args(argv)

    counts = records_per_resource(args.biocache.rstrip("/"))
    resources = [r for r in json.loads(get(f"{args.collectory.rstrip('/')}/dataResource")) if r["uid"] in counts]
    with ThreadPoolExecutor(4) as pool:
        keys = list(pool.map(dataset_key, resources))
    keyed = [(r["uid"], key) for r, key in zip(resources, keys) if key]
    with ThreadPoolExecutor(8) as pool:
        listings = list(pool.map(lambda pair: listing(args.bucket, pair[1]), keyed))
    exports = [latest_export(files) for files in listings]

    rows = [{"dr": uid, "key": key, "attempt": export[0], "records": counts[uid], "bytes": export[1], "successAt": success_at(files, export[0])}
            for (uid, key), files, export in zip(keyed, listings, exports) if export]  # fmt: skip
    rows.sort(key=lambda row: -row["records"])
    with open(args.out, "w", encoding="utf-8") as out:
        json.dump(rows, out, indent=1)

    listed = {row["dr"] for row in rows}
    without = sorted(((counts[uid], uid) for uid in counts if uid not in listed), reverse=True)
    print(f"{len(counts)} data resources with records in the portal: {sum(counts.values())} records")
    print(f"{len(rows)} with an export: {sum(row['records'] for row in rows)} records, {sum(row['bytes'] for row in rows) / 1e9:.1f} GB")
    print(f"{len(without)} without (no dataset key, or no finished export): {sum(n for n, _ in without)} records; "
          f"the largest: {[(uid, n) for n, uid in without[:8]]}")  # fmt: skip

    if args.status_out:
        found = {uid: {"attempt": export[0], "bytes": export[1], "successAt": success_at(files, export[0])}
                 for (uid, _), files, export in zip(keyed, listings, exports) if export}  # fmt: skip
        collection = args.collection.rstrip("/") if args.collection else None
        loaded, compared_by, exists = {}, None, None
        if collection:
            try:
                (loaded, compared_by), exists = loaded_per_resource(collection), True
            except NoCollection:
                exists = False
                print(f"the collection {collection} does not exist: nothing of any resource is loaded there")
        status = status_document(
            counts, {r["uid"]: r.get("name") for r in resources}, dict(keyed), found, loaded, compared_by, collection,
            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), exists, bucket=args.bucket,
        )  # fmt: skip
        with open(args.status_out, "w", encoding="utf-8") as out:
            json.dump(status, out, indent=1, ensure_ascii=False)
        print(f"status: {status['counts']}" + (f", compared with {collection} by {compared_by}" if compared_by else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
