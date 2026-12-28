"""Every field of the same records in two indexes, as their biocache-services serve them.

`parity` compares the documents this tool writes with a portal, on the fields a search
answer names. This compares two running indexes on every stored field (`fl=*`), so it also
sees what Solr adds to a document and what the later steps of la-pipelines add to an index:
sampling, duplicates, outliers, species lists. It only reads.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Callable

TIMEOUT = 120
# biocache-service answers nothing past this many records of one search.
PAGING_LIMIT = 5000
# When each index was built: never equal, and not a difference between the two.
BUILD_DATES = frozenset({"lastLoadDate", "lastProcessedDate", "firstLoadedDate"})
KINDS = ("equal", "different", "only_ours", "only_theirs")
_HEX = "0123456789abcdef"


def ws_search(ws_url: str) -> Callable[..., dict]:
    def search(**params) -> dict:
        url = f"{ws_url.rstrip('/')}/occurrences/search?{urllib.parse.urlencode(params, doseq=True)}"
        with urllib.request.urlopen(url, timeout=TIMEOUT) as response:
            return json.loads(response.read().decode("utf-8"))

    return search


def flatten(occurrence: dict) -> dict:
    """One record as field and value: the named keys of the answer and, under their Solr
    names, the other stored fields. Empty values are left out."""
    record = {name: value for name, value in occurrence.items() if name != "otherProperties"}
    record.update(occurrence.get("otherProperties") or {})
    return {name: value for name, value in record.items() if value not in (None, "", [], {})}


def sample(search: Callable[..., dict], fq: str, key: str, size: int) -> dict[str, dict]:
    """About `size` records of `fq`, by the value of `key`, spread over the whole of it.

    A search cannot be paged past PAGING_LIMIT, so the records are taken from slices by the
    first characters of the id, which is a UUID in both indexes."""
    slices = min(256, max(1, size // 10))
    per_slice = -(-size // slices)
    found: dict[str, dict] = {}
    for index in range(slices):
        prefix = "{:02x}".format(index * 256 // slices)
        answer = search(q=fq, fq=f"id:{prefix}*", pageSize=per_slice, sort="id", fl="*")
        for occurrence in answer.get("occurrences") or []:
            record = flatten(occurrence)
            if record.get(key) is not None:
                found.setdefault(str(record[key]), record)
    if not found:  # ids that are not UUIDs: the first records
        answer = search(q=fq, pageSize=min(size, PAGING_LIMIT), sort="id", fl="*")
        for occurrence in answer.get("occurrences") or []:
            record = flatten(occurrence)
            if record.get(key) is not None:
                found.setdefault(str(record[key]), record)
    return found


def find(search: Callable[..., dict], fq: str, key: str, values: list[str], batch: int = 20) -> dict[str, dict]:
    """The records of `fq` whose `key` is one of `values`."""
    found: dict[str, dict] = {}
    for start in range(0, len(values), batch):
        quoted = " OR ".join('"{}"'.format(value.replace("\\", "\\\\").replace('"', '\\"')) for value in values[start : start + batch])
        answer = search(q=f"{key}:({quoted})", fq=fq, pageSize=batch * 5, fl="*")
        for occurrence in answer.get("occurrences") or []:
            record = flatten(occurrence)
            if record.get(key) is not None:
                found.setdefault(str(record[key]), record)
    return found


def _normal(value):
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, list):
        if any(isinstance(item, dict | list) for item in value):
            return json.dumps(value, sort_keys=True)
        return sorted((_normal(item) for item in value), key=str)
    return value


class Tally:
    def __init__(self) -> None:
        self.looked_up = 0
        self.found = 0
        self.fields: dict[str, Counter] = defaultdict(Counter)
        self.examples: dict[tuple[str, str], dict] = {}

    def add(self, key: str, ours: dict, theirs: dict) -> None:
        self.found += 1
        for name in set(ours) | set(theirs):
            if name in ours and name in theirs:
                kind = "equal" if _normal(ours[name]) == _normal(theirs[name]) else "different"
            else:
                kind = "only_ours" if name in ours else "only_theirs"
            self.fields[name][kind] += 1
            if kind != "equal":
                self.examples.setdefault((name, kind), {"record": key, "ours": ours.get(name), "theirs": theirs.get(name)})

    def groups(self) -> dict[str, list[tuple[str, int]]]:
        """Per kind of difference, the fields that have it and in how many records, most
        first. "equal" holds the fields equal in every record that has them."""
        scored = {name: counts for name, counts in self.fields.items() if name not in BUILD_DATES}
        groups = {
            kind: sorted(((name, counts[kind]) for name, counts in scored.items() if counts[kind]), key=lambda item: (-item[1], item[0]))
            for kind in KINDS[1:]
        }
        groups["equal"] = sorted((name, counts["equal"]) for name, counts in scored.items() if set(counts) == {"equal"})
        return groups

    def lines(self) -> list[str]:
        groups = self.groups()
        lines = [f"{self.found} of {self.looked_up} records found on the other side, {len(self.fields)} fields"]
        titles = {
            "only_theirs": "only on the other side",
            "different": "on both sides with another value",
            "only_ours": "only on this side",
        }
        for kind, title in titles.items():
            lines.append(f"\n{title}: {len(groups[kind])} fields")
            lines += [f"  {name:<40} {count}" for name, count in groups[kind]]
        lines.append(f"\nequal in every record that has them: {len(groups['equal'])} fields")
        dates = sorted(name for name in self.fields if name in BUILD_DATES)
        if dates:
            lines.append(f"not scored, when each index was built: {', '.join(dates)}")
        return lines

    def as_dict(self) -> dict:
        return {
            "looked_up": self.looked_up,
            "found": self.found,
            "fields": {name: dict(counts) for name, counts in sorted(self.fields.items())},
            "examples": {f"{name}|{kind}": example for (name, kind), example in sorted(self.examples.items())},
        }


def run(ours: Callable[..., dict], theirs: Callable[..., dict], fq: str, key: str = "occurrenceID", size: int = 300) -> Tally:
    tally = Tally()
    mine = sample(ours, fq, key, size)
    tally.looked_up = len(mine)
    other = find(theirs, fq, key, list(mine))
    for value, record in mine.items():
        if value in other:
            tally.add(value, record, other[value])
    return tally
