"""Matching GBIF's taxa to the portal's own names index, with ala-namematching-service.

Without this step the taxonomy of a document is GBIF's (keys of the checklist as ids), and
the fields only the names index knows are missing: `lft` and `rgt` (which biocache-service
uses to search a taxon and everything under it), species groups and vernacular names.

One request per distinct taxon, not per record: the answers are kept in memory.
"""

from __future__ import annotations

import json
import sqlite3
import urllib.error
import urllib.parse
import urllib.request

from . import net

TIMEOUT = 30

# Response keys of the service that have another name in the index.
_RENAMED = {"classs": "class", "rank": "taxonRank", "rankID": "taxonRankID"}
_KEPT = (
    "scientificName", "scientificNameAuthorship", "taxonConceptID", "lft", "rgt", "matchType",
    "nameType", "kingdom", "kingdomID", "phylum", "phylumID", "classID", "order", "orderID",
    "family", "familyID", "genus", "genusID", "species", "speciesID", "vernacularName",
    "speciesGroup", "speciesSubgroup",
)  # fmt: skip


# The published terms la-pipelines sends to the names service, and their names there.
_SEARCH_TERMS = (
    ("taxonID", "taxonID"), ("kingdom", "kingdom"), ("phylum", "phylum"), ("class", "clazz"),
    ("order", "order"), ("family", "family"), ("genus", "genus"), ("scientificName", "scientificName"),
    ("taxonRank", "rank"), ("verbatimTaxonRank", "verbatimTaxonRank"),
    ("specificEpithet", "specificEpithet"), ("infraspecificEpithet", "infraspecificEpithet"),
    ("scientificNameAuthorship", "scientificNameAuthorship"), ("vernacularName", "vernacularName"),
)  # fmt: skip


def _http_json(url: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json", "Accept": "application/json, text/plain;q=0.9"}
    )
    text = net.read(request, TIMEOUT).decode("utf-8")  # a lookup: safe to try again
    return json.loads(text) if text.strip() else None  # 204: the service cannot say


def from_response(response: dict | None) -> dict | None:
    """A taxon in the index's field names from a NameUsageMatch, or None when no match."""
    if not response or not response.get("success") or not response.get("taxonConceptID"):
        return None
    taxon = {key: response[key] for key in _KEPT if response.get(key) is not None}
    for theirs, ours in _RENAMED.items():
        if response.get(theirs) is not None:
            taxon[ours] = response[theirs]
    return taxon


class Answers:
    """The names service's answers, kept in a file between runs.

    A data resource is matched against the portal's names service with thousands of calls
    that give the same answers every time, until the portal changes its names index. Then
    the file must be deleted: nothing here can tell that an answer went stale."""

    def __init__(self, path: str):
        # each answer is written as it comes: a run that stops half way keeps what it asked
        # Several conversions share the file: one that starts while another writes waits for it.
        self.db = sqlite3.connect(path, isolation_level=None, timeout=120)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS answers (question TEXT PRIMARY KEY, answer TEXT NOT NULL)")

    def get(self, question: str):
        """(True, the answer) or (False, None)."""
        row = self.db.execute("SELECT answer FROM answers WHERE question = ?", (question,)).fetchone()
        return (True, json.loads(row[0])) if row else (False, None)

    def put(self, question: str, answer) -> None:
        self.db.execute("INSERT OR REPLACE INTO answers VALUES (?, ?)", (question, json.dumps(answer, ensure_ascii=False)))


class NameMatcher:
    """`by` says how a GBIF taxon is looked up:

    - "id": by its key in the checklist. Right when the names index was built from the same
      checklist (a portal on the GBIF backbone); falls back to the name when the key is
      unknown to the index.
    - "name": by its name and classification. For a portal with its own taxonomy.
    - "verbatim": as la-pipelines does, by the names the record was published with
      (`match_record`). It gives the taxon, match type and issues la-pipelines would.
    """

    def __init__(self, base_url: str, by: str = "id", http_json=_http_json, answers: Answers | None = None):
        if by not in ("id", "name", "verbatim"):
            raise ValueError(f"by must be 'id', 'name' or 'verbatim', got {by!r}")
        self.base_url = base_url.rstrip("/")
        self.by = by
        self.http_json = http_json
        self.answers = answers
        self.cache: dict[str, dict | None] = {}
        self.records: dict[str, tuple[dict | None, list[str]]] = {}
        self.kingdoms: dict[str, bool | None] = {}
        self.requests = 0

    def match(self, taxon: dict) -> dict | None:
        key = str(taxon.get("taxonConceptID"))
        if key not in self.cache:
            found = self._by_id(key) if self.by == "id" else None
            self.cache[key] = found or self._by_name(taxon)
        return self.cache[key]

    def match_record(self, verb: dict, hints: dict | None = None) -> tuple[dict | None, list[str]]:
        """The match of a record as la-pipelines asks for it (`ALATaxonomyInterpreter`): the
        published names and classification, the published taxonID, and the data resource's
        taxonomic hints. Returns the taxon (None without a match) and the issues the names
        service reports."""
        body = {theirs: verb[ours] for ours, theirs in _SEARCH_TERMS if verb.get(ours) is not None}
        if "genus" not in body and verb.get("genericName") is not None:
            body["genus"] = verb["genericName"]
        if hints:
            body["hints"] = hints
        key = json.dumps(body, sort_keys=True, ensure_ascii=False)
        if key not in self.records:
            response = self._call(f"{self.base_url}/api/searchByClassification", body) or {}
            self.records[key] = (from_response(response), list(response.get("issues") or []))
        return self.records[key]

    def kingdom_known(self, kingdom: str) -> bool | None:
        """Whether the names index has this kingdom; None when the service cannot say."""
        if kingdom not in self.kingdoms:
            query = urllib.parse.urlencode({"name": kingdom, "rank": "kingdom"})
            answer = self._call(f"{self.base_url}/api/check?{query}")
            self.kingdoms[kingdom] = answer if isinstance(answer, bool) else None
        return self.kingdoms[kingdom]

    def _call(self, url: str, body: dict | None = None) -> dict | None:
        question = url if body is None else f"{url}\n{json.dumps(body, sort_keys=True, ensure_ascii=False)}"
        if self.answers is not None:
            known, answer = self.answers.get(question)
            if known:
                return answer
        self.requests += 1
        try:
            answer = self.http_json(url, body)
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
            answer = None
        if self.answers is not None:
            self.answers.put(question, answer)
        return answer

    def _by_id(self, key: str) -> dict | None:
        query = urllib.parse.urlencode({"taxonID": key, "follow": "true"})
        return from_response(self._call(f"{self.base_url}/api/getByTaxonID?{query}"))

    def _by_name(self, taxon: dict) -> dict | None:
        if not taxon.get("scientificName"):
            return None
        body = {"scientificName": taxon["scientificName"]}
        for ours, theirs in (
            ("kingdom", "kingdom"), ("phylum", "phylum"), ("class", "clazz"),
            ("order", "order"), ("family", "family"), ("genus", "genus"),
            ("taxonRank", "rank"),
        ):  # fmt: skip
            if taxon.get(ours):
                body[theirs] = taxon[ours]
        return from_response(self._call(f"{self.base_url}/api/searchByClassification", body))
