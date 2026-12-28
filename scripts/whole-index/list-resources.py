"""List the data resources of a portal that have an export in GBIF's bucket: the list
convert-all.py takes. Per resource: its uid, the key of its dataset in GBIF, the latest attempt
of the export that finished, the records the portal has of it today and the bytes of the export.
It only reads: the collectory, one facet query of biocache-service and the listings of the bucket.

    python list-resources.py --collectory https://collections.example.org/ws \
        --biocache https://biocache-ws.example.org --out work/conf/resources.json
"""

from __future__ import annotations

import argparse
import json
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BUCKET = "https://gbif-pipelines-experimental.s3.eu-north-1.amazonaws.com/"
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def get(url: str, timeout: int = 120) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as response:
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


def listing(bucket: str, key: str) -> list[tuple[str, int]]:
    """Every file of a dataset in the bucket: (name, bytes)."""
    files, token = [], None
    while True:
        query = {"list-type": "2", "prefix": f"{key}/", "max-keys": "1000"}
        if token:
            query["continuation-token"] = token
        text = get(bucket + "?" + urllib.parse.urlencode(query)).decode()
        files += [(name, int(size)) for name, size in re.findall(r"<Key>([^<]+)</Key>.*?<Size>(\d+)</Size>", text)]
        more = re.search(r"<NextContinuationToken>([^<]+)<", text)
        if not more:
            return files
        token = more.group(1)


def latest_export(files: list[tuple[str, int]]) -> tuple[int, int] | None:
    """The latest attempt that finished (it has `Occurrence/_SUCCESS`) and the bytes of its
    Parquet files. None when no attempt did: a dataset that is only in slices by country has
    no `Occurrence` folder of its own."""
    finished, size = set(), {}
    for name, bytes_ in files:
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--collectory", required=True, help="the collectory's web services: https://…/ws")
    parser.add_argument("--biocache", required=True, help="biocache-service")
    parser.add_argument("--bucket", default=BUCKET)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)

    counts = records_per_resource(args.biocache.rstrip("/"))
    resources = [r for r in json.loads(get(f"{args.collectory.rstrip('/')}/dataResource")) if r["uid"] in counts]
    with ThreadPoolExecutor(4) as pool:
        keys = list(pool.map(dataset_key, resources))
    keyed = [(r["uid"], key) for r, key in zip(resources, keys) if key]
    with ThreadPoolExecutor(8) as pool:
        exports = list(pool.map(lambda pair: latest_export(listing(args.bucket, pair[1])), keyed))

    rows = [{"dr": uid, "key": key, "attempt": export[0], "records": counts[uid], "bytes": export[1]}
            for (uid, key), export in zip(keyed, exports) if export]  # fmt: skip
    rows.sort(key=lambda row: -row["records"])
    with open(args.out, "w", encoding="utf-8") as out:
        json.dump(rows, out, indent=1)

    listed = {row["dr"] for row in rows}
    without = sorted(((counts[uid], uid) for uid in counts if uid not in listed), reverse=True)
    print(f"{len(counts)} data resources with records in the portal: {sum(counts.values())} records")
    print(f"{len(rows)} with an export: {sum(row['records'] for row in rows)} records, {sum(row['bytes'] for row in rows) / 1e9:.1f} GB")
    print(f"{len(without)} without (no dataset key, or no finished export): {sum(n for n, _ in without)} records; "
          f"the largest: {[(uid, n) for n, uid in without[:8]]}")  # fmt: skip
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
