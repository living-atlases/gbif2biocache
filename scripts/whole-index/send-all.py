"""Send the files convert-all.py writes to the trial collection, a few at a time, as they get
ready: `send --replace none --no-commit`, each file to a Solr node in turn. Only a collection
whose name starts with `g2b-test-` is written to, and only one that exists.

Before the first file of a data resource is sent, the documents the collection has of it are
deleted, once, by a query and without a commit: so the records its publisher removed since do not
stay. The other files of that resource wait for the delete. With CLUSTERS nothing is deleted: that
pass writes the same ids again.

It waits while the collection is not whole (a node down, a replica not active), sends a file
again when a send fails (the same ids again do no harm) and notes each file sent, with the
attempt of the export it comes from, in the folder of the run (`sent/<collection>/`): a second run
sends what is left, and a file is sent again to another collection, or when it is of a newer
attempt.

    python send-all.py [--until-done]

Without `--until-done` it goes on waiting for new files until it is told to stop. It exits with 1
when the collection does not exist, or when a file could not be sent.
"""

from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import common
from gbif2biocache.solr import Solr, SolrError

STREAMS = int(os.environ.get("STREAMS", "4"))  # files sent at a time
CLUSTERS = os.environ.get("CLUSTERS", "")  # the file `cluster` wrote, when the duplicates go in
TRIES = 6
G = common.work()
taken: set[tuple[str, int | None]] = set()  # (file, attempt) being sent, or given up on
tries: dict[tuple[str, int | None], int] = {}
failed: set[str] = set()  # files given up on: for the exit code
cleared: set[tuple[str, int | None]] = set()  # (data resource, attempt) whose old documents were deleted
locks: dict[str, threading.Lock] = {}
locking = threading.Lock()
missing = threading.Event()  # the collection does not exist
turns = itertools.count()


def exists(nodes: list[str], collection: str) -> bool | None:
    """Whether the collection exists, by the first node that answers; None when none does."""
    for node in nodes:
        try:
            listed = common.get_json(f"{node}/admin/collections?action=LIST&wt=json", timeout=20)["collections"]
        except Exception:  # noqa: BLE001
            continue
        return collection in listed
    return None


def no_collection(collection: str) -> str:
    return f"the collection {collection} does not exist: create it with the portal's configset first"


def whole(nodes: list[str], collection: str) -> bool:
    """True when every node answers and every replica of the collection is active: with one
    copy of each shard, a node that restarts takes a shard with it."""
    try:
        for node in nodes:
            urllib.request.urlopen(f"{node}/admin/info/system?wt=json", timeout=10).read()
        status = common.get_json(f"{nodes[0]}/admin/collections?action=CLUSTERSTATUS&collection={collection}&wt=json", timeout=20)
        shards = status["cluster"]["collections"][collection]["shards"]
        return all(replica["state"] == "active" for shard in shards.values() for replica in shard["replicas"].values())
    except Exception:  # noqa: BLE001
        return False


def halted() -> bool:
    return missing.is_set() or common.stopping()


def wait_whole(nodes: list[str], collection: str) -> None:
    """Wait while the collection is not whole. A collection that does not exist is never waited
    for: it stops the run."""
    waited = 0
    while not whole(nodes, collection) and not halted():
        if exists(nodes, collection) is False:
            if not missing.is_set():
                missing.set()
                print(time.strftime("%T"), no_collection(collection), flush=True)
            return
        if waited % 300 == 0:
            print(time.strftime("%T"), "the trial collection is not whole: waiting", flush=True)
        time.sleep(30)
        waited += 30
    if waited:
        time.sleep(120)  # let it settle: a node of a restart round can go down twice


def ready(state_file: Path) -> dict | None:
    """The state of a file converted well, with its attempt, or None: not converted, failed, or
    being written."""
    try:
        state = json.loads(state_file.read_text())
    except (OSError, ValueError):
        return None
    if not state.get("ok"):
        return None
    state["attempt"] = common.attempt_of(state)  # a state of before says it by its note
    return state


def converted(state_file: Path) -> bool:
    return ready(state_file) is not None


def sent_already(sent: Path, name: str, attempt: int | None) -> bool:
    """True when the file was sent to this collection, well, from the same attempt."""
    try:
        mark = json.loads((sent / f"{name}.json").read_text())
    except (OSError, ValueError):
        return False
    return bool(mark.get("ok")) and mark.get("attempt") == attempt


def lock_of(dr: str) -> threading.Lock:
    with locking:
        return locks.setdefault(dr, threading.Lock())


def clear(dr: str, attempt: int | None, solr: str, sent: Path) -> None:
    """Delete the documents the collection has of a data resource, once, before the first of its
    files is sent: not again in this run, nor when a file of it of this attempt was sent before
    (a second run goes on, it does not start again). The other files of the resource wait here
    until the delete is done. Raises SolrError when it fails."""
    with lock_of(dr):
        if (dr, attempt) in cleared:
            return
        parts = [*sent.glob(f"{dr}.json"), *sent.glob(f"{dr}.p[0-9]*.json")]  # never those of dr10
        if not any(sent_already(sent, mark.stem, attempt) for mark in parts):
            Solr(solr).delete_data_resource(dr)
            print(time.strftime("%T"), f"{dr}: its documents in the collection deleted, to be sent again", flush=True)
        cleared.add((dr, attempt))


def send(name: str, attempt: int | None, nodes: list[str], collection: str, sent: Path) -> None:
    key = (name, attempt)
    wait_whole(nodes, collection)
    state = ready(G / "state" / f"{name}.json")
    if halted() or state is None or state.get("attempt") != attempt:  # stopped, or a newer attempt came
        taken.discard(key)
        return
    t0 = time.time()
    solr = f"{nodes[next(turns) % len(nodes)]}/{collection}"  # a node each, in turn
    try:
        if not CLUSTERS:
            clear(name.split(".")[0], attempt, solr, sent)
    except SolrError as error:
        done, text, found = None, f"not sent: the delete before it failed: {error}", None
    else:
        command = ["gbif2biocache", "send", str(G / "docs" / f"{name}.jsonl.gz"), "--solr", solr, "--allow-remote", "--replace", "none", "--no-commit"]
        if CLUSTERS:
            command += ["--clusters", CLUSTERS]
        done = subprocess.run(command, capture_output=True, text=True)
        text = (done.stdout + done.stderr).strip()
        found = common.re_sent(text)
    tries[key] = tries.get(key, 0) + 1
    result = {"dr": name, "attempt": attempt, "ok": done is not None and done.returncode == 0 and found is not None, "documents": found,
              "send_s": round(time.time() - t0, 1), "at": time.strftime("%F %T"), "tries": tries[key]}  # fmt: skip
    if not result["ok"]:
        result["tail"] = text[-500:]
        if tries[key] < TRIES:
            print(time.strftime("%T"), "will retry", json.dumps(result)[:300], flush=True)
            time.sleep(60)
            taken.discard(key)
            return
        failed.add(name)  # stays taken: not tried again in this run; a second run tries it again
    (sent / f"{name}.json").write_text(json.dumps(result))
    print(time.strftime("%T"), json.dumps(result)[:300], flush=True)


def main(argv: list[str]) -> int:
    nodes, collection = common.solr_nodes(), common.trial_collection()
    if exists(nodes, collection) is False:
        print(time.strftime("%T"), no_collection(collection), file=sys.stderr, flush=True)
        return 1
    state, sent = G / "state", G / ("sent-clusters" if CLUSTERS else "sent") / collection
    sent.mkdir(parents=True, exist_ok=True)
    pending: dict[Future, str] = {}
    with ThreadPoolExecutor(STREAMS) as pool:
        idle = 0
        while not halted():
            found = []
            for state_file in state.glob("*.json"):
                converted_well = ready(state_file)
                key = (state_file.stem, converted_well.get("attempt")) if converted_well else None
                if key and key not in taken and not sent_already(sent, *key):
                    found.append(key)
            for key in found:
                taken.add(key)
                pending[pool.submit(send, *key, nodes, collection, sent)] = key[0]
            for future in [f for f in pending if f.done()]:
                name = pending.pop(future)
                if future.exception():  # it stays taken: not tried again in this run
                    failed.add(name)
                    print(time.strftime("%T"), name, "broke:", repr(future.exception())[:300], flush=True)
            # a file being sent may still fail and come back: not idle while any is
            idle = 0 if (found or pending or common.converting()) else idle + 1
            if idle > 3 and "--until-done" in argv:
                break
            time.sleep(20)
    if missing.is_set():
        print(time.strftime("%T"), no_collection(collection), file=sys.stderr, flush=True)
        return 1
    if failed:
        print(time.strftime("%T"), f"send-all finished; {len(failed)} files not sent:", *sorted(failed), flush=True)
        return 1
    print(time.strftime("%T"), "send-all finished", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
