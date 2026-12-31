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
from datetime import datetime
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


def stopped_by() -> str:
    """What stopped the run, to be said: the file STOP or the time of STOP_AT."""
    return "the file STOP" if (work() / "STOP").exists() else f"STOP_AT {os.environ.get('STOP_AT', '')}".strip()


def converting_file() -> Path:
    """Where convert-all.py notes its process id while it runs."""
    return work() / "converting.pid"


def sending_file() -> Path:
    """Where send-all.py notes its process id while it runs."""
    return work() / "sending.pid"


def holder(pid_file: Path) -> int | None:
    """The live process a pid file names, or None: no file, no pid in it, or a process gone."""
    try:
        pid = int(pid_file.read_text().strip())
        os.kill(pid, 0)
    except (OSError, ValueError):
        return None
    return pid


def converting() -> bool:
    """True while a convert-all.py of this run is alive: its pid file names a live process.
    Asked by pid file and not by the command line, since any shell that started it (an ssh
    session, a script) has `convert-all.py` in its own command line too."""
    return holder(converting_file()) is not None


def claim(pid_file: Path) -> int | None:
    """Note this process in a pid file, so that a second run of the same script in the same
    folder does not start: two would share its notes, states and marks. Returns the pid of the
    live process that holds it already, and then notes nothing; a file of a process gone is
    taken over."""
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(3):
        try:
            handle = os.open(pid_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            pid = holder(pid_file)
            if pid is not None and pid != os.getpid():
                return pid
            pid_file.unlink(missing_ok=True)  # of a process gone, or of this one
            continue
        with os.fdopen(handle, "w") as out:
            out.write(f"{os.getpid()}\n")
        return None
    raise SystemExit(f"{pid_file} could not be written")


def release(pid_file: Path) -> None:
    """Remove a pid file this process claimed; never one that names another."""
    try:
        if int(pid_file.read_text().strip()) == os.getpid():
            pid_file.unlink()
    except (OSError, ValueError):
        pass


def noted_attempt(note: dict) -> int | None:
    """The attempt a note of prep/ is of. A note written before it said so is of the attempt its
    folders are named after: exports/<key>/<attempt> or parts/<name>/<key>/<attempt>."""
    if note.get("attempt") is not None:
        return int(note["attempt"])
    try:
        return int(Path(note["tasks"][0][1]).name)
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def same_success(one: str | None, other: str | None) -> bool:
    """Whether two times of an attempt's _SUCCESS are the same: when either is missing, they
    are taken to be, and the attempt alone tells two exports apart."""
    if not one or not other:
        return True
    return _instant(one) == _instant(other)


def newer_success(one: str | None, than: str | None) -> bool:
    """Whether `one` is a later _SUCCESS than `than`: GBIF wrote the same attempt again. False
    when either is missing."""
    return bool(one and than) and _instant(one) > _instant(than)


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def attempt_of(state: dict) -> int | None:
    """The attempt a state of state/ is of. One written before it said so is of its note's."""
    if state.get("attempt") is not None:
        return int(state["attempt"])
    dr = state.get("dr") or str(state.get("name", "")).split(".")[0]
    try:
        return noted_attempt(json.loads((work() / "prep" / f"{dr}.json").read_text()))
    except (OSError, ValueError):
        return None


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
