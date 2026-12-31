"""The ids the records already have in the portal.

la-pipelines gives a record a random UUID the first time it sees its unique key, and keeps
the pair for later loads, so the id of a record never changes: links, annotations and the
duplicates of other records point at it. The key is the data resource and the values of the
terms the collectory names for it (`termsForUniqueKey`, most often the occurrenceID),
joined with `|`: `dr320|BDBC-L.0724.27.2266.1250`.

An index built here must keep those ids. This reads them from a running index, key by key,
into a file `convert` and `load` take with `--ids`. For a whole portal the source is
la-pipelines' own identifier files; a running index is slow to read in full (about a second
per thousand records) and a search cannot be paged past five thousand.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .compare import PAGING_LIMIT, flatten

JOIN = "|"
_HEX = "0123456789abcdef"
MAX_PREFIX = 8  # the first group of a UUID: past it the prefix would hold a hyphen


class IncompleteRead(Exception):
    """The index did not give every record it says it has."""


def key_of(data_resource: str, values: list, strip: bool = False) -> str | None:
    """la-pipelines' unique key (`ValidationUtils.generateUniqueKey`), or None when the record
    has none of the values. A term without a value is left out of the key, as there."""
    cleaned = []
    for value in values:
        text = "" if value is None else str(value)
        text = re.sub(r"\s", "", text) if strip else text.strip()
        if text:
            cleaned.append(text)
    if not cleaned:
        return None
    return JOIN.join([data_resource, *cleaned])


@dataclass
class Reading:
    """What was read from an index: the ids by key, and what could not be used."""

    total: int = 0  # records the index says the data resource has
    seen: int = 0  # records it gave
    requests: int = 0
    without_key: int = 0  # records with none of the key's terms: they cannot be found again
    repeated_keys: int = 0  # records whose key another record already had
    pairs: dict[str, str] = field(default_factory=dict)


def read(search: Callable[..., dict], data_resource: str, terms: list[str], strip: bool = False) -> Reading:
    """The id of every record of a data resource in a running index, by its unique key.

    The index is read in slices by the first characters of the id, as few as fit one answer
    each; a slice that comes short is read again in smaller ones."""
    fq = f"dataResourceUid:{data_resource}"
    fields = ",".join(["id", *terms, *(f"raw_{term}" for term in terms)])
    reading = Reading()

    def slice_of(prefix: str) -> None:
        answer = search(q=fq, fq=f"id:{prefix}*", pageSize=PAGING_LIMIT, sort="id", fl=fields, facet="off")
        reading.requests += 1
        occurrences = answer.get("occurrences") or []
        if len(occurrences) < (answer.get("totalRecords") or 0):
            if len(prefix) >= MAX_PREFIX:
                raise IncompleteRead(f"ids starting with {prefix}: {answer['totalRecords']} records, {len(occurrences)} given")
            for digit in _HEX:
                slice_of(prefix + digit)
            return
        for occurrence in occurrences:
            record = flatten(occurrence)
            reading.seen += 1
            # the published value is under the term's name, or under raw_ when la-pipelines
            # also has an interpreted one
            values = [record.get(f"raw_{term}", record.get(term)) for term in terms]
            key = key_of(data_resource, values, strip)
            if key is None or not record.get("uuid"):
                reading.without_key += 1
            elif key in reading.pairs:
                reading.repeated_keys += 1
            else:
                reading.pairs[key] = str(record["uuid"])

    reading.total = search(q=fq, pageSize=0, facet="off").get("totalRecords") or 0
    reading.requests += 1
    depth = 0
    while reading.total / (16**depth) > PAGING_LIMIT:
        depth += 1
    prefixes = [""]
    for _ in range(depth):
        prefixes = [prefix + digit for prefix in prefixes for digit in _HEX]
    for prefix in prefixes:
        slice_of(prefix)
    if reading.seen != reading.total:
        raise IncompleteRead(f"{data_resource}: the index has {reading.total} records and gave {reading.seen}")
    return reading


def read_solr(select: Callable[..., dict], data_resource: str, terms: list[str], strip: bool = False,
              reading: Reading | None = None, rows: int = 5000):  # fmt: skip
    """The id of every record of a data resource in a Solr collection, by its unique key, as
    (key, id) pairs, one at a time: a big resource has millions. `select(query, **params)`
    is `Solr.select` of the collection the portal reads, which is only read, in pages of
    `rows` by a cursor (no paging limit, unlike a search of biocache-service).

    `reading` counts what was seen; once every page is read, IncompleteRead when the
    collection gave fewer records than it said it has, so the caller never takes a short
    read for the whole."""
    reading = reading if reading is not None else Reading()
    fields = ",".join(["id", *terms, *(f"raw_{term}" for term in terms)])
    fq = f'dataResourceUid:"{data_resource}"'
    cursor = "*"
    while True:
        answer = select("*:*", fq=fq, fl=fields, sort="id asc", rows=rows, cursorMark=cursor)
        reading.requests += 1
        reading.total = answer["response"]["numFound"]
        for doc in answer["response"]["docs"]:
            reading.seen += 1

            def value(name: str):
                found = doc.get(name)
                return found[0] if isinstance(found, list) and found else found

            # the published value is under the term's name, or under raw_ when la-pipelines
            # also has an interpreted one
            values = [value(f"raw_{term}") if value(f"raw_{term}") not in (None, "") else value(term) for term in terms]
            key = key_of(data_resource, values, strip)
            if key is None or not doc.get("id"):
                reading.without_key += 1
                continue
            yield key, str(doc["id"])
        following = answer.get("nextCursorMark")
        if not following or following == cursor:
            break
        cursor = following
    if reading.seen != reading.total:
        raise IncompleteRead(f"{data_resource}: the collection has {reading.total} records and gave {reading.seen}")


def write(path: str | Path, pairs) -> int:
    count = 0
    with Path(path).open("w", encoding="utf-8") as out:
        for key, record_id in pairs:
            if "\t" in key or "\n" in key:
                continue  # cannot be a line of this file; such a record gets a new id
            out.write(f"{key}\t{record_id}\n")
            count += 1
    return count


SQLITE = b"SQLite format 3\x00"


class Stored:
    """The ids of a data resource kept in a file `store` wrote, and read a key at a time.

    For a data resource of millions of records: as a dict its ids take gigabytes in every
    process that converts a part of it; this way they stay on disk, shared."""

    def __init__(self, path: str | Path):
        self._db = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True, check_same_thread=False)

    def get(self, key: str, default: str | None = None) -> str | None:
        row = self._db.execute("SELECT id FROM ids WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def __len__(self) -> int:
        return self._db.execute("SELECT count(*) FROM ids").fetchone()[0]


def store(path: str | Path, pairs) -> int:
    """As `write`, into a file that `load` reads without taking it to memory. The same keys
    are left out as there, so both forms give a record the same id."""
    path = Path(path)
    path.unlink(missing_ok=True)
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE ids (key TEXT PRIMARY KEY, id TEXT NOT NULL) WITHOUT ROWID")
    with db:
        db.executemany(
            "INSERT OR REPLACE INTO ids VALUES (?, ?)",
            ((key, record_id) for key, record_id in pairs if key and record_id and "\t" not in key and "\n" not in key),
        )
    count = db.execute("SELECT count(*) FROM ids").fetchone()[0]
    db.close()
    return count


def load(path: str | Path) -> dict[str, str] | Stored:
    with Path(path).open("rb") as head:
        if head.read(len(SQLITE)) == SQLITE:
            return Stored(path)
    ids: dict[str, str] = {}
    with Path(path).open(encoding="utf-8") as lines:
        for line in lines:
            key, _, record_id = line.rstrip("\n").rpartition("\t")
            if key and record_id:
                ids[key] = record_id
    return ids
