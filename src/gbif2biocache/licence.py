"""The licence name la-pipelines gives a record, from the licence it was published with.

la-pipelines matches the record's `dcterms:license` against a list of patterns, first match
wins, and indexes the name of the pattern (`CC-BY-NC 4.0 (Int)`); a text none of them knows
is `Custom`. `data/licence-names.txt` is that list, copied from la-pipelines
(`livingatlas/pipelines/src/main/resources/license.txt`).
"""

from __future__ import annotations

import re
from functools import cache
from importlib import resources


@cache
def _patterns() -> list[tuple[str, re.Pattern]]:
    text = resources.files("gbif2biocache").joinpath("data/licence-names.txt").read_text()
    patterns = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "\t" not in line:
            continue
        name, regex = line.split("\t")[:2]
        # As Java's `input.matches("(?i).*" + regex)`: the whole text, ASCII case only.
        patterns.append((name, re.compile(".*" + regex, re.IGNORECASE | re.ASCII)))
    return patterns


@cache
def name_of(published: str) -> str:
    for name, pattern in _patterns():
        if pattern.fullmatch(published):
            return name
    return "Custom"
