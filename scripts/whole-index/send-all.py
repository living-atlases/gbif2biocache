"""Send the files convert-all.py writes to the trial collection, a few at a time, as they get
ready: `send --replace none --no-commit`, each file to a Solr node in turn. Only a collection
whose name starts with `g2b-test-` is written to.

It waits while the collection is not whole (a node down, a replica not active), sends a file
again when a send fails (the same ids again do no harm) and notes each file sent in the folder
of the run (`sent/`), so a second run sends what is left.

    python send-all.py [--until-done]

Without `--until-done` it goes on waiting for new files until it is told to stop.
"""

from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import common

STREAMS = int(os.environ.get("STREAMS", "4"))  # files sent at a time
CLUSTERS = os.environ.get("CLUSTERS", "")  # the file `cluster` wrote, when the duplicates go in
TRIES = 6
G = common.work()
taken: set[str] = set()
tries: dict[str, int] = {}
turns = itertools.count()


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


def wait_whole(nodes: list[str], collection: str) -> None:
    waited = 0
    while not whole(nodes, collection) and not common.stopping():
        if waited % 300 == 0:
            print(time.strftime("%T"), "the trial collection is not whole: waiting", flush=True)
        time.sleep(30)
        waited += 30
    if waited:
        time.sleep(120)  # let it settle: a node of a restart round can go down twice


def converted(state_file: Path) -> bool:
    try:
        return bool(json.loads(state_file.read_text()).get("ok"))
    except ValueError:  # being written
        return False


def send(name: str, nodes: list[str], collection: str, sent: Path) -> None:
    wait_whole(nodes, collection)
    if common.stopping():
        taken.discard(name)
        return
    t0 = time.time()
    solr = f"{nodes[next(turns) % len(nodes)]}/{collection}"  # a node each, in turn
    command = ["gbif2biocache", "send", str(G / "docs" / f"{name}.jsonl.gz"), "--solr", solr, "--allow-remote", "--replace", "none", "--no-commit"]
    if CLUSTERS:
        command += ["--clusters", CLUSTERS]
    done = subprocess.run(command, capture_output=True, text=True)
    text = (done.stdout + done.stderr).strip()
    found = common.re_sent(text)
    tries[name] = tries.get(name, 0) + 1
    result = {"dr": name, "ok": done.returncode == 0 and found is not None, "documents": found, "send_s": round(time.time() - t0, 1),
              "at": time.strftime("%F %T"), "tries": tries[name]}  # fmt: skip
    if not result["ok"]:
        result["tail"] = text[-500:]
        if tries[name] < TRIES:
            print(time.strftime("%T"), "will retry", json.dumps(result)[:300], flush=True)
            time.sleep(60)
            taken.discard(name)
            return
    (sent / f"{name}.json").write_text(json.dumps(result))
    print(time.strftime("%T"), json.dumps(result)[:300], flush=True)


def main(argv: list[str]) -> int:
    nodes, collection = common.solr_nodes(), common.trial_collection()
    state, sent = G / "state", G / ("sent-clusters" if CLUSTERS else "sent")
    sent.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(STREAMS) as pool:
        idle = 0
        while not common.stopping():
            ready = [f.stem for f in state.glob("*.json") if f.stem not in taken and not (sent / f.name).exists() and converted(f)]
            for name in ready:
                taken.add(name)
                pool.submit(send, name, nodes, collection, sent)
            converting = subprocess.run(["pgrep", "-f", "convert-all.py"], capture_output=True).returncode == 0
            idle = 0 if (ready or converting) else idle + 1
            if idle > 3 and "--until-done" in argv:
                break
            time.sleep(20)
    print(time.strftime("%T"), "send-all finished", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
