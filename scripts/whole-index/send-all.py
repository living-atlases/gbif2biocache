"""Send the files convert-all.py writes to the trial collection, a few at a time, as they get
ready: `send --replace none --no-commit`, each file to a Solr node in turn. Only a collection
whose name starts with `g2b-test-` is written to, and only one that exists.

Before the first file of a data resource is sent, the documents the collection has of it are
deleted, once, by a query and without a commit: so the records its publisher removed since do not
stay. The other files of that resource wait for the delete. With CLUSTERS nothing is deleted: that
pass writes the same ids again.

It waits while the collection is not whole (a node down, a replica not active), sends a file
again when a send fails (the same ids again do no harm) and notes each file sent, with the
attempt of the export it comes from and when GBIF wrote it (`successAt`), in the folder of the run
(`sent/<collection>/`): a second run sends what is left, and a file is sent again to another
collection, or when it is of a newer attempt or of the same one written again. At the start it
asks the collection, in one facet query, how many documents it has of each data resource, and
drops the marks of those it has none of, so a collection deleted and made again with the same
name gets them again; only committed documents are counted.

    python send-all.py [--until-done] [dr123 …]

Given uids, it sends only the files of those data resources (their parts too) and leaves the rest
of the folder of the run alone; without, every file converted. Without `--until-done` it goes on
waiting for new files until it is told to stop. It exits with
- 0 when every file it was to send is sent;
- 1 when the collection does not exist, or when a file could not be sent, and at once when
  another send-all.py runs in the same folder of the run (its `sending.pid` names a live
  process); a convert-all.py may run beside it;
- 3 when it was stopped (a file STOP in the folder of the run, or STOP_AT) with files left to
  send, or while convert-all.py still runs: run it again to go on. Its last line says what is
  left. A failure wins: 1 when both.
"""

from __future__ import annotations

import argparse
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
Version = tuple[str, "int | None", "str | None"]  # a file or a data resource, its attempt and the attempt's successAt
taken: set[Version] = set()  # files being sent, or given up on
tries: dict[Version, int] = {}
failed: set[str] = set()  # files given up on: for the exit code
cleared: set[Version] = set()  # data resources whose old documents were deleted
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


def sent_already(sent: Path, name: str, attempt: int | None, success_at: str | None = None) -> bool:
    """True when the file was sent to this collection, well, from the same export: the same
    attempt, written by GBIF at the same time (when both say it)."""
    try:
        mark = json.loads((sent / f"{name}.json").read_text())
    except (OSError, ValueError):
        return False
    return bool(mark.get("ok")) and mark.get("attempt") == attempt and common.same_success(mark.get("successAt"), success_at)


def wanted(name: str, drs: set[str]) -> bool:
    """Whether a file is of one of the data resources asked: `dr1` and `dr1.p002`, not `dr10`."""
    return not drs or name.split(".")[0] in drs


def lock_of(dr: str) -> threading.Lock:
    with locking:
        return locks.setdefault(dr, threading.Lock())


def clear(dr: str, attempt: int | None, solr: str, sent: Path, success_at: str | None = None) -> None:
    """Delete the documents the collection has of a data resource, once, before the first of its
    files is sent: not again in this run, nor when a file of it of this export was sent before
    (a second run goes on, it does not start again). The other files of the resource wait here
    until the delete is done. Raises SolrError when it fails."""
    with lock_of(dr):
        if (dr, attempt, success_at) in cleared:
            return
        parts = [*sent.glob(f"{dr}.json"), *sent.glob(f"{dr}.p[0-9]*.json")]  # never those of dr10
        if not any(sent_already(sent, mark.stem, attempt, success_at) for mark in parts):
            Solr(solr).delete_data_resource(dr)
            print(time.strftime("%T"), f"{dr}: its documents in the collection deleted, to be sent again", flush=True)
        cleared.add((dr, attempt, success_at))


def documents_per_resource(nodes: list[str], collection: str) -> dict[str, int] | None:
    """The documents the collection has of each data resource, by the first node that answers:
    one facet query, no documents, nothing written. Only those committed are counted. None when
    no node answers."""
    for node in nodes:
        try:
            return common.facet(f"{node}/{collection}", "dataResourceUid")[1]
        except Exception:  # noqa: BLE001, S112 - the next node may answer
            continue
    return None


def forget_lost(nodes: list[str], collection: str, drs: set[str]) -> None:
    """Drop the marks of having sent to the collection the data resources it has no documents
    of, in sent/<collection>/ and sent-clusters/<collection>/: a collection deleted and made
    again with the same name has lost them, and they are sent again. A resource whose marks say
    it had no documents to send is left alone, and so are those not asked when uids are given."""
    documents = documents_per_resource(nodes, collection)
    if documents is None:
        print(time.strftime("%T"), f"the documents of {collection} per data resource could not be counted: its marks of sent are kept", flush=True)
        return
    marks: dict[str, list[Path]] = {}
    loaded: set[str] = set()
    for top in (G / "sent" / collection, G / "sent-clusters" / collection):
        for path in sorted(top.glob("*.json")) if top.is_dir() else ():
            dr = path.stem.split(".")[0]
            if not wanted(dr, drs):
                continue
            try:
                mark = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            marks.setdefault(dr, []).append(path)
            if mark.get("ok") and mark.get("documents"):
                loaded.add(dr)
    for dr in sorted(loaded):
        if dr in documents:
            continue
        for path in marks[dr]:
            path.unlink(missing_ok=True)
        print(time.strftime("%T"), f"{dr}: marked as sent to {collection}, which has no documents of it: its marks dropped, to be sent again", flush=True)


def send(name: str, attempt: int | None, nodes: list[str], collection: str, sent: Path, success_at: str | None = None) -> None:
    key = (name, attempt, success_at)
    wait_whole(nodes, collection)
    state = ready(G / "state" / f"{name}.json")
    # stopped, or convert-all dropped it for a newer export
    if halted() or state is None or state.get("attempt") != attempt or state.get("successAt") != success_at:
        taken.discard(key)
        return
    t0 = time.time()
    solr = f"{nodes[next(turns) % len(nodes)]}/{collection}"  # a node each, in turn
    try:
        if not CLUSTERS:
            clear(name.split(".")[0], attempt, solr, sent, success_at)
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
    result = {"dr": name, "attempt": attempt, "successAt": success_at, "ok": done is not None and done.returncode == 0 and found is not None, "documents": found,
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
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--until-done", action="store_true", help="stop once nothing is left to send and convert-all.py no longer runs")
    parser.add_argument("drs", nargs="*", help="send only the files of these data resources")
    args = parser.parse_args(argv)
    nodes, collection = common.solr_nodes(), common.trial_collection()
    pid_file = common.sending_file()
    other = common.claim(pid_file)
    if other is not None:
        print(time.strftime("%T"), f"refusing: another send-all.py (pid {other}) runs in {G}; let it finish or stop it first", file=sys.stderr, flush=True)
        return 1
    try:
        return sending(args, nodes, collection)
    finally:
        common.release(pid_file)


def sending(args: argparse.Namespace, nodes: list[str], collection: str) -> int:
    drs = set(args.drs)
    if exists(nodes, collection) is False:
        print(time.strftime("%T"), no_collection(collection), file=sys.stderr, flush=True)
        return 1
    state, sent = G / "state", G / ("sent-clusters" if CLUSTERS else "sent") / collection
    sent.mkdir(parents=True, exist_ok=True)
    forget_lost(nodes, collection, drs)
    pending: dict[Future, str] = {}
    with ThreadPoolExecutor(STREAMS) as pool:
        idle, done = 0, False
        while not halted():
            found = []
            for state_file in state.glob("*.json"):
                converted_well = ready(state_file) if wanted(state_file.stem, drs) else None
                key = (state_file.stem, converted_well["attempt"], converted_well.get("successAt")) if converted_well else None
                if key and key not in taken and not sent_already(sent, *key):
                    found.append(key)
            for key in found:
                taken.add(key)
                pending[pool.submit(send, key[0], key[1], nodes, collection, sent, key[2])] = key[0]
            for future in [f for f in pending if f.done()]:
                name = pending.pop(future)
                if future.exception():  # it stays taken: not tried again in this run
                    failed.add(name)
                    print(time.strftime("%T"), name, "broke:", repr(future.exception())[:300], flush=True)
            # a file being sent may still fail and come back: not idle while any is
            idle = 0 if (found or pending or common.converting()) else idle + 1
            if idle > 3 and args.until_done:
                done = True
                break
            time.sleep(20)
    if missing.is_set():
        print(time.strftime("%T"), no_collection(collection), file=sys.stderr, flush=True)
        return 1
    # stopped: what convert-all.py still writes is left too; asked first, so its last files are seen
    running = not done and common.converting()
    left = [] if done else unsent(state, sent, drs)
    if left or running:
        said = f"{len(left)} files left to send" + (": " + " ".join(left) if left else "") + ("; convert-all.py still runs" if running else "")
        print(time.strftime("%T"), f"send-all stopped by {common.stopped_by()}; {said}", flush=True)
    if failed:
        print(time.strftime("%T"), f"send-all finished; {len(failed)} files not sent:", *sorted(failed), flush=True)
        return 1
    if left or running:
        return 3
    print(time.strftime("%T"), "send-all finished", flush=True)
    return 0


def unsent(state: Path, sent: Path, drs: set[str]) -> list[str]:
    """The files converted well, of the data resources asked, not sent to the collection, nor
    given up on in this run."""
    left = []
    for state_file in sorted(state.glob("*.json")):
        converted_well = ready(state_file) if wanted(state_file.stem, drs) and state_file.stem not in failed else None
        if converted_well and not sent_already(sent, state_file.stem, converted_well["attempt"], converted_well.get("successAt")):
            left.append(state_file.stem)
    return left


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
