"""Watch the SolrCloud while a trial loads: a line a minute with the load, the heap and the
free disk of each node, and how long the collection the portal reads takes to answer a query.
It writes a file STOP in the folder of the run, which convert-all.py and send-all.py obey
before starting anything else, when a node has little disk left or the portal's collection
answers slowly three times running. It only reads from Solr.

    python watch-solr.py >> work/logs/watch.log
"""

from __future__ import annotations

import os
import time
import urllib.error
import urllib.parse

import common

MIN_FREE_GB = float(os.environ.get("MIN_SOLR_FREE_GB", "200"))
SLOW = float(os.environ.get("SLOW_SECONDS", "8"))
QUERY = os.environ.get("WATCH_QUERY", "genus:Quercus")  # a search the portal answers in well under a second
METRICS = "admin/metrics?group=jvm,node&prefix=os.systemLoadAverage,memory.heap.used,memory.heap.max,CONTAINER.fs.coreRoot.usableSpace&wt=json"


def main() -> None:
    nodes, live = common.solr_nodes(), common.setting("LIVE").rstrip("/")
    collection = live.rsplit("/", 1)[1]
    select = f"{collection}/select?" + urllib.parse.urlencode({"q": QUERY, "rows": 0, "facet": "true", "facet.field": "dataResourceUid", "facet.limit": 5, "wt": "json"})
    stop = common.work() / "STOP"
    slow = 0
    while True:
        line, reason = [time.strftime("%T")], None
        for node in nodes:
            host = urllib.parse.urlsplit(node).hostname or node
            try:
                metrics = common.get_json(f"{node}/{METRICS}", timeout=20)["metrics"]
                jvm, disk = metrics["solr.jvm"], metrics["solr.node"]["CONTAINER.fs.coreRoot.usableSpace"] / 2**30
                line.append(f"{host} load {jvm['os.systemLoadAverage']:.1f} heap {jvm['memory.heap.used'] / jvm['memory.heap.max']:.0%} free {disk:.0f}G")
                if disk < MIN_FREE_GB:
                    reason = f"{host}: {disk:.0f} GB free"
            except Exception as error:  # noqa: BLE001
                line.append(f"{host} ERR {str(error)[:40]}")
        took, wrong = 30.0, None
        for node in nodes:  # the first node that answers: one may be restarting
            t0 = time.time()
            try:
                common.get_json(f"{node}/{select}", timeout=30)
                took = time.time() - t0
                break
            except urllib.error.HTTPError as error:
                if error.code < 500:  # the query is wrong, which says nothing of the cluster
                    wrong, took = f"live query refused: {error.code}", 0.0
                    break
            except Exception:  # noqa: BLE001
                continue
        slow = slow + 1 if took > SLOW else 0
        line.append(wrong or f"live query {took:.2f}s")
        if slow >= 3:
            reason = f"the live collection answered in {took:.0f} s three times running"
        if reason and not stop.exists():
            stop.write_text(reason + "\n")
            line.append("STOP: " + reason)
        print(" | ".join(line), flush=True)
        time.sleep(60)


if __name__ == "__main__":
    main()
