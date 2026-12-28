"""The portal's authoritative species lists: which lists a record's taxon is in, and its
conservation or invasive status.

la-pipelines' species-list step downloads from the portal's lists tool every list marked
authoritative, and gives a record whose taxon is an item of a list:

- `speciesListUid`: the lists the taxon is in;
- `countryConservation` or `stateConservation`: the status of the taxon in a list of
  threatened species whose region is the record's country or province;
- `countryInvasive` or `stateInvasive`: `INVASIVE`, the same way for a list of invasive
  species.

The taxon is matched by its id alone (`taxonConceptID` equal to the item's `guid`): a
subspecies of a listed species is not in the list. The region of a list is read as a
province by the portal's list of province names, else as a country, and a country is then
known by GBIF's name for it in capitals (`SPAIN`, `UNITED_KINGDOM`), which is compared with
the country's title (`Spain`, `United Kingdom…`): la-pipelines only finds the countries
whose two names are the same word. That is copied here.
"""

from __future__ import annotations

import csv
import io
import json
import urllib.error
import urllib.request
from importlib import resources

from . import net

TIMEOUT = 120
INVASIVE = "INVASIVE"


class ListsError(Exception):
    pass


def _http(url: str) -> bytes:
    return net.read(urllib.request.Request(url, headers={"Accept": "application/json, text/csv, */*;q=0.8"}), TIMEOUT)


def _country_names() -> dict[str, str]:
    """Every way a list may name a country (ISO codes, title, GBIF's name), in capitals,
    to GBIF's name for it."""
    codes = json.loads(resources.files("gbif2biocache.data").joinpath("country-codes.json").read_text(encoding="utf-8"))
    titles = json.loads(resources.files("gbif2biocache.data").joinpath("countries.json").read_text(encoding="utf-8"))
    names = {}
    for iso2, entry in codes.items():
        for form in (iso2, entry["iso3"], entry["enumName"], entry["enumName"].replace("_", " "), titles.get(iso2, "")):
            if form:
                names.setdefault(form.upper(), entry["enumName"])
    return names


class SpeciesLists:
    def __init__(self, base_url: str, http=_http, state_name=None):
        """`state_name` gives the portal's name for a province, or None (the geocoder's
        `formal_state`); without it no list is read as a province's."""
        self.base = base_url.rstrip("/")
        self.http = http
        self.state_name = state_name
        self.lists: list[dict] = []
        self.unused: list[str] = []  # lists without a `guid` column
        self._taxa: dict[str, dict] | None = None

    def _region(self, region) -> str | None:
        if region is None:
            return None
        state = self.state_name(region) if self.state_name is not None else None
        if state:
            return state
        return _country_names().get(str(region).strip().upper(), region)

    def load(self) -> dict[str, dict]:
        if self._taxa is not None:
            return self._taxa
        taxa: dict[str, dict] = {}
        try:
            listed = json.loads(self.http(f"{self.base}/ws/speciesList?isAuthoritative=eq:true&max=1000"))["lists"]
            for one in listed:
                uid = one["dataResourceUid"]
                text = self.http(f"{self.base}/speciesListItem/downloadList/{uid}?fetch=%7BkvpValues%3Dselect%7").decode("utf-8")
                rows = csv.reader(io.StringIO(text))
                header = next(rows, [])
                # la-pipelines reads these by position and takes the first column for "none"
                guid, status, source = (header.index(name) if name in header else -1 for name in ("guid", "status", "sourceStatus"))
                self.lists.append(one)
                if guid <= 0:
                    self.unused.append(uid)
                    continue
                region = self._region(one.get("region"))
                for row in rows:
                    if len(row) != len(header):
                        break  # la-pipelines stops reading a list at such a row
                    if not row[guid]:
                        continue
                    profile = taxa.setdefault(row[guid], {"lists": [], "conservation": [], "invasive": []})
                    profile["lists"].append(uid)
                    item_status = row[status] if status > 0 else None
                    if one.get("isThreatened") and (item_status or (source > 0 and row[source])):
                        profile["conservation"].append((region, item_status))
                    elif one.get("isInvasive"):
                        profile["invasive"].append(region)
        except (OSError, ValueError, KeyError, urllib.error.URLError) as error:
            raise ListsError(f"the lists of {self.base}: {error}") from error
        self._taxa = taxa
        return taxa

    def fields(self, taxon_id, country: str | None, state: str | None) -> dict:
        """The index fields of a record of that taxon in that country and province."""
        profile = self.load().get(str(taxon_id)) if taxon_id is not None else None
        if not profile:
            return {}
        fields: dict = {"speciesListUid": list(profile["lists"])}

        def same(region, place) -> bool:
            return region is not None and place is not None and str(region).lower() == str(place).lower()

        for region, status in profile["conservation"]:
            if status and status.strip():
                if same(region, state):
                    fields["stateConservation"] = status
                if same(region, country):
                    fields["countryConservation"] = status
        for region in profile["invasive"]:
            if same(region, state):
                fields["stateInvasive"] = INVASIVE
            if same(region, country):
                fields["countryInvasive"] = INVASIVE
        return fields
