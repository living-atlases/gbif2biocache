"""The trial collection against the one the portal reads, field by field, by the records of
each value (facets, no documents). Over the data resources that have the same number of
records in both and kept every id, as count-resources.py found them. One query per field and
collection, one after another. It only reads from Solr.

    python compare-facets.py [field …]
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error

import common

FIELDS = """country countryCode stateProvince kingdom phylum class order family taxonRank taxonomicStatus matchType nameType
basisOfRecord occurrenceStatus year month decade license assertions speciesGroup speciesSubgroup typeStatus dataProviderUid institutionUid
collectionUid dataHubUid sensitive spatiallyValid multimedia establishmentMeans sex lifeStage biome geodeticDatum datePrecision continent
speciesListUid stateConservation countryConservation hasUserAssertions taxonRankID rank georeferenceVerificationStatus waterBody
recordType islandGroup island identificationVerificationStatus degreeOfEstablishment pathway vitality""".split()


def moved(a: dict[str, int], b: dict[str, int]) -> tuple[dict[str, tuple[int, int]], int]:
    """The values that have another count in each, and about how many records that is: a
    record with another value takes one from a count and adds one to another."""
    off = {key: (a.get(key, 0), b.get(key, 0)) for key in a.keys() | b.keys() if a.get(key, 0) != b.get(key, 0)}
    return off, sum(abs(x - y) for x, y in off.values()) // 2 or (1 if off else 0)


def main(argv: list[str]) -> int:
    work = common.work()
    trial_url = f"{common.solr_nodes()[0]}/{common.trial_collection()}"
    live_url = common.setting("LIVE").rstrip("/")
    counts = json.load(open(work / "logs" / "counts.json"))
    same = sorted(dr for dr, n in counts["trial"].items() if counts["live"].get(dr) == n and not counts["new_ids"].get(dr))
    print("data resources compared:", len(same), "records", sum(counts["trial"][dr] for dr in same))
    fq = "dataResourceUid:(" + " OR ".join(same) + ")"
    equal, out = [], {}
    for field in argv or FIELDS:
        try:
            _, a = common.facet(trial_url, field, fq, limit=2000, missing=True)
            t0 = time.time()
            n_live, b = common.facet(live_url, field, fq, limit=2000, missing=True)
        except urllib.error.HTTPError as error:
            print(f"{field}: not asked ({error.code})")
            continue
        off, records = moved(a, b)
        out[field] = {"values": len(a.keys() | b.keys()), "different": len(off), "moved": records}
        if not off:
            equal.append(field)
            continue
        worst = sorted(off.items(), key=lambda item: -abs(item[1][0] - item[1][1]))[:4]
        print(f"{field}: {len(off)} of {out[field]['values']} values differ, ~{records} records ({records / max(n_live, 1):.4%}); "
              f"live took {time.time() - t0:.1f}s; e.g. {worst}")  # fmt: skip
    print("equal in every value:", len(equal), equal)
    with open(work / "logs" / "facets.json", "w") as result:
        json.dump(out, result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
