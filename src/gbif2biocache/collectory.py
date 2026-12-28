"""What the portal's collectory knows about a record: its data resource and its collection.

la-pipelines asks the collectory two things, and so does this:

- the data resource (`dataResource/<uid>`): its name, provider, licence, hubs;
- the collection of each record, by the institution and collection codes the record was
  published with (`lookup/inst/<code>/coll/<code>`), which gives the institution too.

One request per data resource and per distinct pair of codes: the answers are kept.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

from . import net

TIMEOUT = 60

_UUID = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")


class CollectoryError(Exception):
    pass


def _http_json(url: str):
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    return json.loads(net.read(request, TIMEOUT).decode("utf-8"))


def dataset_key(metadata: dict) -> str | None:
    """The GBIF dataset key of a data resource, or None when the collectory has none.

    It is in `gbifRegistryKey`, or in `guid`, where an IPT adds the version (`<key>/v2.4`)."""
    for value in (metadata.get("gbifRegistryKey"), metadata.get("guid")):
        key = str(value or "").strip().lower().split("/")[0]
        if _UUID.match(key):
            return key
    return None


def _hints(coverage) -> dict[str, list[str]]:
    hints: dict[str, list[str]] = {}
    for element in coverage or []:
        for rank, name in (element or {}).items():
            if name is not None:
                hints.setdefault(str(rank).lower(), []).append(str(name).strip().lower())
    return hints


def entry(metadata: dict) -> dict:
    """The attribution of a data resource, as the attribution map holds it."""
    provider = metadata.get("provider") or {}
    hubs = metadata.get("hubMembership") or []
    found = {
        "dataResourceUid": metadata.get("uid"),
        "dataResourceName": metadata.get("name"),
        "dataProviderUid": provider.get("uid"),
        "dataProviderName": provider.get("name"),
        "license": metadata.get("licenseType"),
        "provenance": metadata.get("provenance"),
        "contentTypes": metadata.get("contentTypes"),
        "dataHubUid": [hub.get("uid") for hub in hubs if hub.get("uid")],
        "dataHubName": [hub.get("name") for hub in hubs if hub.get("name")],
        # What names a record of the resource from one load to the next (ids.py)
        "uniqueKeyTerms": (metadata.get("connectionParameters") or {}).get("termsForUniqueKey"),
        "uniqueKeyStrip": (metadata.get("connectionParameters") or {}).get("strip") or None,
        # Taxa the resource is about, by rank: the names service prefers a match within them
        "taxonomyHints": _hints(metadata.get("taxonomyCoverageHints")),
        # Darwin Core values the collectory gives every record of the resource that lacks them
        "defaultValues": {
            term: str(value)
            for term, value in (metadata.get("defaultDarwinCoreValues") or {}).items()
            if value not in (None, "")
        },
    }
    return {name: value for name, value in found.items() if value not in (None, "", [], {})}


class Collectory:
    def __init__(self, base_url: str, http_json=_http_json):
        self.base_url = base_url.rstrip("/")
        self.http_json = http_json
        self.collections: dict[tuple[str, str], dict | None] = {}
        self.requests = 0

    def _get(self, path: str, refused_is_missing: bool = False):
        """`refused_is_missing`: any 4xx counts as not found. For addresses built from the
        records' own values, which a server can refuse (an escaped `/` gets a 404 from the
        web server, before the collectory sees it)."""
        self.requests += 1
        try:
            return self.http_json(f"{self.base_url}/{path}")
        except urllib.error.HTTPError as error:
            if error.code == 404 or (refused_is_missing and 400 <= error.code < 500):
                return None
            raise CollectoryError(f"the collectory answered {error.code} to {path}") from error
        except (urllib.error.URLError, TimeoutError, ValueError) as error:
            raise CollectoryError(f"the collectory did not answer {path}: {error}") from error

    def metadata(self, uid: str) -> dict:
        found = self._get(f"dataResource/{urllib.parse.quote(uid, safe='')}")
        if not isinstance(found, dict) or found.get("uid") != uid:
            raise CollectoryError(f"the collectory has no data resource {uid}")
        return found

    def data_resource(self, uid: str) -> dict:
        return entry(self.metadata(uid))

    def collection(self, institution_code, collection_code) -> dict | None:
        """The collection and institution of a pair of codes, or None when the collectory
        maps them to none. Without both codes there is nothing to look up."""
        institution_code = str(institution_code or "").strip()
        collection_code = str(collection_code or "").strip()
        if not institution_code or not collection_code:
            return None
        pair = (institution_code, collection_code)
        if pair not in self.collections:
            quote = urllib.parse.quote
            found = self._get(
                f"lookup/inst/{quote(institution_code, safe='')}/coll/{quote(collection_code, safe='')}",
                refused_is_missing=True,
            )
            match = None
            if isinstance(found, dict) and found.get("collectionUid"):
                names = ("collectionUid", "collectionName", "institutionUid", "institutionName")
                match = {name: found[name] for name in names if found.get(name)}
            self.collections[pair] = match
        return self.collections[pair]

    def attribution_map(self) -> tuple[dict[str, dict], dict[str, str]]:
        """The attribution of every data resource that has a GBIF dataset key, by that key,
        and the data resources left out, each with the reason."""
        listed = self._get("dataResource")
        if not isinstance(listed, list):
            raise CollectoryError("the collectory did not list its data resources")
        found: dict[str, dict] = {}
        left_out: dict[str, str] = {}
        for item in sorted(listed, key=lambda item: int(str(item.get("uid", "dr0"))[2:] or 0)):
            uid = item.get("uid")
            metadata = self.metadata(uid)
            key = dataset_key(metadata)
            if key is None:
                left_out[uid] = "no GBIF dataset key"
            elif key in found:
                left_out[uid] = f"the same GBIF dataset key as {found[key]['dataResourceUid']}"
            else:
                found[key] = entry(metadata)
        return found, left_out
