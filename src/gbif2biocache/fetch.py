"""Downloading the export of one dataset from a public bucket, over plain HTTPS.

Layout of the bucket (format 1.2.0):

    <datasetKey>/<attempt>/_SUCCESS
    <datasetKey>/<attempt>/_export.json
    <datasetKey>/<attempt>/occurrence/*.parquet
    <datasetKey>/<attempt>/verbatim/*.parquet

and of the pipelines layout (`occurrence` 1.0.0, nested), which has no verbatim table:

    <datasetKey>/<attempt>/Occurrence/_SUCCESS
    <datasetKey>/<attempt>/Occurrence/*.parquet

The highest attempt that has `_SUCCESS` is the one to take.

Large global datasets also have, in the pipelines layout, one slice per country:

    <datasetKey>/<attempt>/country_splits/Occurrence/<CC>/_SUCCESS
    <datasetKey>/<attempt>/country_splits/Occurrence/<CC>/*.parquet

With countries, the highest attempt where every wanted country has a finished slice is taken
and only those folders are downloaded; without such an attempt, the whole
dataset is downloaded and the conversion filters it.
"""

from __future__ import annotations

import shutil
import urllib.parse
import urllib.request
from pathlib import Path
from xml.etree import ElementTree

TIMEOUT = 120
WANTED_TABLES = ("occurrence", "verbatim", "Occurrence")


class NoExport(LookupError):
    pass


def _open(url: str):
    return urllib.request.urlopen(url, timeout=TIMEOUT)


def list_keys(bucket_url: str, prefix: str, opener=_open) -> list[str]:
    """Every key under `prefix`, following the listing's pages."""
    keys: list[str] = []
    token = None
    while True:
        params = {"list-type": "2", "prefix": prefix}
        if token:
            params["continuation-token"] = token
        with opener(f"{bucket_url.rstrip('/')}/?{urllib.parse.urlencode(params)}") as response:
            root = ElementTree.fromstring(response.read())
        namespace = root.tag[: root.tag.index("}") + 1] if root.tag.startswith("{") else ""
        keys += [el.text for el in root.iter(f"{namespace}Key")]
        token = root.findtext(f"{namespace}NextContinuationToken")
        if root.findtext(f"{namespace}IsTruncated") != "true" or not token:
            return keys


def latest_attempt(keys: list[str], dataset_key: str) -> str:
    finished = []
    for key in keys:
        parts = key.split("/")
        flat = len(parts) == 3 and parts[2] == "_SUCCESS"
        nested = len(parts) == 4 and parts[2] == "Occurrence" and parts[3] == "_SUCCESS"
        if (flat or nested) and parts[0] == dataset_key and parts[1].isdigit():
            finished.append(int(parts[1]))
    if not finished:
        raise NoExport(f"no finished export of dataset {dataset_key} in the bucket")
    return str(max(finished))


def slice_attempt(keys: list[str], dataset_key: str, countries: list[str]) -> str | None:
    """The highest attempt where every wanted country has a finished slice, or None."""
    finished: dict[int, set[str]] = {}
    for key in keys:
        parts = key.split("/")
        if len(parts) == 6 and parts[0] == dataset_key and parts[1].isdigit():
            if parts[2:4] == ["country_splits", "Occurrence"] and parts[5] == "_SUCCESS":
                finished.setdefault(int(parts[1]), set()).add(parts[4])
    complete = [attempt for attempt, have in finished.items() if set(countries) <= have]
    return str(max(complete)) if complete else None


def fetch(
    bucket_url: str,
    dataset_key: str,
    out_dir: str | Path,
    opener=_open,
    countries: list[str] | None = None,
) -> Path:
    """Download the latest finished export of `dataset_key` into `out_dir/<datasetKey>/<attempt>`.

    With `countries`, only their slices when the dataset has them (see the module's notes).
    Returns that folder. Files already there with the same name are downloaded again.
    """
    keys = list_keys(bucket_url, f"{dataset_key}/", opener)
    wanted = [country.upper() for country in countries or ()]
    attempt = slice_attempt(keys, dataset_key, wanted) if wanted else None
    slices = [f"country_splits/Occurrence/{country}/" for country in wanted] if attempt else []
    if attempt is None:
        attempt = latest_attempt(keys, dataset_key)
    target = Path(out_dir) / dataset_key / attempt
    base = f"{dataset_key}/{attempt}/"
    for key in keys:
        if not key.startswith(base):
            continue
        relative = key[len(base) :]
        table = relative.split("/")[0]
        if slices:
            is_table_file = relative.startswith(tuple(slices)) and relative.endswith(".parquet")
        else:
            is_table_file = table in WANTED_TABLES and relative.endswith(".parquet")
        if not (is_table_file or relative == "_export.json"):
            continue
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        url = f"{bucket_url.rstrip('/')}/{urllib.parse.quote(key)}"
        with opener(url) as response, open(destination, "wb") as out:
            shutil.copyfileobj(response, out)
    return target
