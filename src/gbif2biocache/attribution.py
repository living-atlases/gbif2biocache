"""Which data resource of the portal's collectory each GBIF dataset is.

biocache needs a `dataResourceUid` in every record: la-pipelines takes it from the folder it
is run on, and here it comes from a map the operator gives, keyed by GBIF dataset key:

    {
      "001db2b9-e713-43e4-ac5d-2c52ef009ef1": {
        "dataResourceUid": "dr603",
        "dataResourceName": "Satellite tracking of sea turtles",
        "dataProviderUid": "dp2",
        "dataProviderName": "GBIF ES IPT",
        "license": "CC-BY-NC",
        "defaultValues": {"institutionCode": "GBIF.ES"}
      }
    }

Only `dataResourceUid` is required. `defaultValues` are Darwin Core values for the records
of that data resource that lack them. `gbif2biocache attribution` writes the map from a
collectory.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ALLOWED = frozenset(
    {
        "dataResourceUid", "dataResourceName", "dataProviderUid", "dataProviderName",
        "institutionUid", "institutionName", "collectionUid", "collectionName",
        "dataHubUid", "dataHubName", "contentTypes", "provenance", "license", "defaultValues", "taxonomyHints", "uniqueKeyTerms", "uniqueKeyStrip",
    }
)  # fmt: skip

_UID = re.compile(r"^dr\d+$")


class BadAttribution(ValueError):
    pass


def load(path: str | Path) -> dict[str, dict]:
    try:
        data = json.loads(Path(path).read_text())
    except ValueError as error:
        raise BadAttribution(f"{path} is not JSON: {error}") from error
    return validate(data, str(path))


def validate(data, where: str = "the attribution map") -> dict[str, dict]:
    if not isinstance(data, dict):
        raise BadAttribution(f"{where} must be an object keyed by GBIF dataset key")
    for dataset_key, entry in data.items():
        if not isinstance(entry, dict):
            raise BadAttribution(f"{where}: the entry of {dataset_key} must be an object")
        uid = entry.get("dataResourceUid")
        if not isinstance(uid, str) or not _UID.match(uid):
            raise BadAttribution(
                f"{where}: {dataset_key} needs a dataResourceUid like dr123, got {uid!r}"
            )
        for name in ("defaultValues", "taxonomyHints"):
            if not isinstance(entry.get(name, {}), dict):
                raise BadAttribution(f"{where}: {name} of {dataset_key} must be an object")
        unknown = sorted(set(entry) - ALLOWED)
        if unknown:
            raise BadAttribution(
                f"{where}: {dataset_key} has unknown keys {unknown}; allowed: {sorted(ALLOWED)}"
            )
    return data


def single(data_resource_uid: str, dataset_key: str, name: str | None = None) -> dict[str, dict]:
    """A map for one dataset, for loading it without writing a file."""
    entry = {"dataResourceUid": data_resource_uid}
    if name:
        entry["dataResourceName"] = name
    return validate({dataset_key: entry})
