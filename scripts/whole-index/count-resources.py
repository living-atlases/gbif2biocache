"""Records per data resource in the trial collection and in the one the portal reads (one
facet query each), beside what convert-all.py converted. It writes `logs/counts.json` in the
folder of the run, which compare-facets.py reads. It only reads from Solr.

    python count-resources.py resources.json
"""

from __future__ import annotations

import glob
import json
import sys

import common


def main(argv: list[str]) -> int:
    work = common.work()
    trial_url = f"{common.solr_nodes()[0]}/{common.trial_collection()}"
    live_url = common.setting("LIVE").rstrip("/")
    converted, new_ids = {}, {}
    for name in glob.glob(str(work / "state" / "*.json")):
        state = json.load(open(name))
        if state.get("ok"):
            converted[state["dr"]] = converted.get(state["dr"], 0) + state["documents"]
            new_ids[state["dr"]] = new_ids.get(state["dr"], 0) + (state.get("new_ids") or 0)
    listed = [row["dr"] for row in json.load(open(argv[0]))]
    n_trial, trial = common.facet(trial_url, "dataResourceUid")
    n_live, live = common.facet(live_url, "dataResourceUid")
    print(f"trial {n_trial} in {len(trial)} resources | live {n_live} in {len(live)} | converted {sum(converted.values())} in {len(converted)}")
    same = [dr for dr in trial if trial[dr] == live.get(dr)]
    print("resources with the same count in both:", len(same), "records", sum(trial[dr] for dr in same))
    print("trial != converted:", [(dr, trial.get(dr), converted[dr]) for dr in converted if trial.get(dr) != converted[dr]][:10])
    differ = sorted(((dr, trial[dr], live.get(dr, 0), new_ids.get(dr, 0)) for dr in trial if trial[dr] != live.get(dr)), key=lambda row: -abs(row[1] - row[2]))
    print(f"different count (resource, trial, live, new ids): {len(differ)} | trial {sum(row[1] for row in differ)} live {sum(row[2] for row in differ)}")
    for row in differ[:25]:
        print("  ", *row)
    print("new ids in resources of equal count:", sum(new_ids.get(dr, 0) for dr in same), "| new ids in all:", sum(new_ids.values()))
    missing = [dr for dr in listed if dr not in trial]
    print("resources of the list not in the trial:", len(missing), missing[:15])
    (work / "logs").mkdir(parents=True, exist_ok=True)
    with open(work / "logs" / "counts.json", "w") as out:
        json.dump({"trial": trial, "live": live, "converted": converted, "new_ids": new_ids}, out)
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    raise SystemExit(main(sys.argv[1:]))
