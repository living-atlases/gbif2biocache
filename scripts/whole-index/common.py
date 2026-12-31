"""What the scripts of a run of a whole index share: their settings, read from the environment
(env.example.sh says what each is), and the rule that keeps them off the collection the portal
reads."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

TRIAL_PREFIX = "g2b-test-"


def work() -> Path:
    """The folder of the run: downloads, ids, documents, state and logs."""
    return Path(os.environ.get("G2B_WORK", "work")).resolve()


def setting(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"{name} is not set: see env.example.sh")
    return value


def solr_nodes() -> list[str]:
    """The Solr nodes, each as the address of its `/solr`: `http://solr-1:8983/solr`."""
    return [node.strip().rstrip("/") for node in setting("SOLR_NODES").split(",") if node.strip()]


def trial_collection(name: str | None = None) -> str:
    """The collection the run writes to. Only one made for a trial: its name starts with
    `g2b-test-`, so the alias the portal reads and its collections are never written to."""
    name = setting("COLLECTION") if name is None else name
    if not name.startswith(TRIAL_PREFIX) or name == TRIAL_PREFIX or "/" in name:
        raise SystemExit(f"refusing: {name} is not a trial collection (its name must start with {TRIAL_PREFIX})")
    return name


def stopping(now: str | None = None) -> bool:
    """True when nothing else should start: a file STOP in the folder of the run (watch-solr.py
    writes it), or the time of STOP_AT (HH:MM) has come. A run is started in the evening to
    stop in the morning, so an hour from 20:00 on is still before STOP_AT."""
    if (work() / "STOP").exists():
        return True
    stop_at = os.environ.get("STOP_AT", "")
    now = now or time.strftime("%H:%M")
    return bool(stop_at) and stop_at <= now < "20"


def converting_file() -> Path:
    """Where convert-all.py notes its process id while it runs."""
    return work() / "converting.pid"


def converting() -> bool:
    """True while a convert-all.py of this run is alive: its pid file names a live process.
    Asked by pid file and not by the command line, since any shell that started it (an ssh
    session, a script) has `convert-all.py` in its own command line too."""
    try:
        pid = int(converting_file().read_text().strip())
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    return True


def get_json(url: str, data: dict | None = None, timeout: int = 120):
    body = urllib.parse.urlencode(data).encode() if data else None
    with urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=timeout) as response:
        return json.load(response)


def facet(collection_url: str, field: str, fq: str | None = None, limit: int = -1, missing: bool = False):
    """Records, and records per value of a field, of a collection: one query, no documents."""
    query = {"q": "*:*", "rows": 0, "facet": "true", "facet.field": field, "facet.limit": limit, "facet.mincount": 1, "wt": "json"}
    if fq:
        query["fq"] = fq
    if missing:
        query["facet.missing"] = "true"
    body = get_json(f"{collection_url}/select", query, timeout=300)
    values = body["facet_counts"]["facet_fields"][field]
    return body["response"]["numFound"], dict(zip(map(str, values[::2]), values[1::2]))


def re_sent(text: str) -> int | None:
    """The documents `gbif2biocache send` says it sent, or None when it does not say."""
    found = re.search(r"sent (\d+) documents", text)
    return int(found.group(1)) if found else None
