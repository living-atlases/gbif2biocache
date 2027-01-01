"""Convert every data resource of a list, several at a time. Per resource: download its export
from GBIF's bucket, read the ids its records already have (from la-pipelines' identifier files
in HDFS with IDS_SOURCE set, else from the collection the portal reads, LIVE; both only read: a
record found there keeps its id, any other gets the id derived from its gbifID) and convert it to
a file of documents. A resource of many records
is converted in parts, some of its Parquet files each: one process converts some 650 records
a second.

Nothing is sent to Solr here; send-all.py does that. What is done is noted per part in the
folder of the run (`state/`), with the attempt of the export it comes from, so a second run goes
on where the first stopped. When the list has a newer attempt of a resource than the one done,
or the same attempt that GBIF wrote again since (a later `successAt`), what was done of it is
dropped and it is downloaded and converted again.

It exits with
- 0 when every resource of the list (or of the uids given) is converted;
- 1 when a resource could not be prepared or converted, after converting the others, and at once
  when another convert-all.py runs in the same folder of the run (its `converting.pid` names a
  live process);
- 3 when it was stopped (a file STOP in the folder of the run, or STOP_AT) with resources left to
  convert: run it again to go on. Its last line says which. A failure wins: 1 when both.

    python convert-all.py resources.json [dr123 …]
"""

from __future__ import annotations

import glob
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import common
from gbif2biocache import fetch

BUCKET = os.environ.get("BUCKET", "https://gbif-pipelines-experimental.s3.eu-north-1.amazonaws.com/")
WORKERS = int(os.environ.get("WORKERS", "5"))  # conversions at a time
PREPARERS = int(os.environ.get("PREPARERS", "3"))  # resources downloaded at a time
SPLIT = int(os.environ.get("SPLIT", "300000"))  # records: a bigger resource goes in parts
PART = int(os.environ.get("PART", "200000"))  # records of a part, about
MIN_FREE_GB = float(os.environ.get("MIN_FREE_GB", "7"))  # memory free to start a conversion
SETTLE = int(os.environ.get("SETTLE", "45"))  # seconds a conversion takes to reach its memory
G = common.work()
starting = threading.Lock()
failed: set[str] = set()  # the resources of this run that failed: for the exit code
stopped = threading.Event()  # something was not started because of STOP or STOP_AT


def free_gb() -> float:
    with open("/proc/meminfo") as lines:
        for line in lines:
            if line.startswith("MemAvailable"):
                return int(line.split()[1]) / 2**20
    return 0.0


def download(key: str, attempt: int) -> tuple[Path, int]:
    out = G / "exports" / key / str(attempt) / "Occurrence"
    out.mkdir(parents=True, exist_ok=True)
    files, token, success = [], None, None
    while True:
        query = {"list-type": "2", "prefix": f"{key}/{attempt}/Occurrence/", "max-keys": "1000"}
        if token:
            query["continuation-token"] = token
        text = urllib.request.urlopen(BUCKET + "?" + urllib.parse.urlencode(query), timeout=120).read().decode()
        files += re.findall(r"<Key>([^<]+)</Key>.*?<Size>(\d+)</Size>", text)
        done = re.search(r"<Key>" + re.escape(query["prefix"]) + r"_SUCCESS</Key>\s*<LastModified>([^<]+)</LastModified>", text)
        success = done.group(1) if done else success
        more = re.search(r"<NextContinuationToken>([^<]+)<", text)
        if not more:
            break
        token = more.group(1)
    for name, size in files:
        target = out / os.path.basename(name)
        if target.exists() and target.stat().st_size == int(size):
            continue
        for tried in range(4):
            try:
                urllib.request.urlretrieve(BUCKET + urllib.parse.quote(name), str(target) + ".part")
                os.replace(str(target) + ".part", target)
                break
            except OSError:
                if tried == 3:
                    raise
                time.sleep(5 * (tried + 1))
    # the attempt and when GBIF wrote its _SUCCESS, for the conversion to put in every document
    fetch.write_note(out.parent, key, attempt, success)
    return out.parent, sum(int(size) for _, size in files)


def ids_source() -> str:
    """Where la-pipelines' identifier files of a resource are, {dr} its uid; empty when the
    ids are read from the collection the portal reads instead, or not at all."""
    return os.environ.get("IDS_SOURCE", "").strip()


def ids_from() -> str:
    """Where the records' ids are kept from: "hdfs" (IDS_SOURCE), "solr" (LIVE, the collection
    the portal reads) or "" (none: every record gets the id derived from its gbifID)."""
    if ids_source():
        return "hdfs"
    return "solr" if os.environ.get("LIVE", "").strip() else ""


def ids_at() -> str:
    """Which identifier files or which collection the ids are kept from: IDS_SOURCE, or the
    url of LIVE without a trailing slash; empty when they are kept from none."""
    return {"hdfs": ids_source(), "solr": os.environ.get("LIVE", "").strip().rstrip("/")}.get(ids_from(), "")


def noted_ids_from(noted: dict) -> str:
    """Where what a prep note says was done kept its ids from. A note of before this was noted
    kept la-pipelines' ids when its tasks name an ids file."""
    if "idsFrom" in noted:
        return noted["idsFrom"]
    return "hdfs" if any(len(task) > 2 and task[2] for task in noted.get("tasks", [])) else ""


def option(name: str) -> str | None:
    """The value of an option of OPTS, e.g. --collectory."""
    words = os.environ.get("OPTS", "").split()
    return words[words.index(name) + 1] if name in words[:-1] else None


def read_ids(dr: str):
    """key -> id of the records the resource already has, one pair at a time: from
    la-pipelines' identifier files or from the collection the portal reads (ids_from)."""
    if ids_from() == "solr":
        return read_live_ids(dr)
    return read_hdfs_ids(dr)


def read_live_ids(dr: str):
    """From the collection the portal reads, by a cursor, by the unique key the collectory
    names for the resource, as the conversion builds it. A record removed from the portal is
    not there, so if it comes back it gets the id derived from its gbifID. A short read fails
    the resource: its records would get new ids."""
    from gbif2biocache import collectory, ids as ids_module, solr

    url = option("--collectory")
    if not url:
        raise RuntimeError(f"{dr}: OPTS has no --collectory, to know the unique key of its records")
    source = collectory.Collectory(url).data_resource(dr)
    terms = source.get("uniqueKeyTerms") or ["occurrenceID"]
    reading = ids_module.Reading()
    counts = {"ids_removed": 0}

    def pairs():
        yield from ids_module.read_solr(solr.Solr(os.environ["LIVE"].strip()).select, dr, terms, bool(source.get("uniqueKeyStrip")), reading)
        counts.update(ids_live=reading.seen, ids_without_key=reading.without_key)

    return pairs(), counts


def read_hdfs_ids(dr: str):
    """From la-pipelines' own identifier files: every record the resource has had, the removed
    ones too, so a record that comes back keeps its id."""
    import fastavro

    tmp = G / "tmp" / f"idavro-{dr}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    source = ids_source().format(dr=dr)
    got = subprocess.run([os.environ.get("HDFS", "hdfs"), "dfs", "-get", "-f", source, str(tmp)], capture_output=True, text=True)
    if got.returncode:
        raise RuntimeError(f"{dr}: identifier files not read: {got.stderr[-300:]}")
    counts = {"ids_removed": 0}

    def pairs():  # one at a time: the ids of a big resource take gigabytes as a dict
        for name in sorted(glob.glob(str(tmp / "*.avro"))):
            with open(name, "rb") as handle:
                for record in fastavro.reader(handle):
                    counts["ids_removed"] += str(record.get("id") or "").startswith("REMOVED_")
                    yield record["uniqueKey"], record["uuid"]
        shutil.rmtree(tmp, ignore_errors=True)

    return pairs(), counts


def groups(files: list[tuple[str, int]], records: int, split: int = SPLIT, part: int = PART) -> list[list[str]]:
    """The files of an export (name, bytes) in the groups that are converted apart: one group
    for a resource of fewer than `split` records, else one per `part` records, about. The
    biggest file first, each to the lightest group, so the groups weigh much the same."""
    count = min(len(files), math.ceil(records / part)) if records >= split else 1
    weighed = [[0, []] for _ in range(max(count, 1))]
    for name, size in sorted(files, key=lambda f: -f[1]):
        lightest = min(weighed, key=lambda group: group[0])
        lightest[0] += size
        lightest[1].append(name)
    return [names for _, names in weighed]


def mine(dr: str, folder: Path, suffix: str = "") -> list[Path]:
    """The files of a resource in a folder: `dr1.json` and its parts `dr1.p001.json`, never
    those of `dr10`."""
    return [*folder.glob(f"{dr}{suffix}"), *folder.glob(f"{dr}.p[0-9]*{suffix}")]


def forget(dr: str) -> None:
    """Drop what was done of a resource: its states, documents, parts, ids, the marks of having
    sent it, to any collection, and last its note: a forget cut half way is done again."""
    for path in mine(dr, G / "state", ".json"):
        path.unlink(missing_ok=True)
    for path in [*mine(dr, G / "docs", ".jsonl.gz"), *mine(f".tmp-{dr}", G / "docs", ".jsonl.gz")]:
        path.unlink(missing_ok=True)
    for path in mine(dr, G / "parts"):
        shutil.rmtree(path, ignore_errors=True)
    for path in (G / "ids" / f"{dr}.tsv", G / "ids" / f"{dr}.sqlite"):
        path.unlink(missing_ok=True)
    for top in (G / "sent", G / "sent-clusters"):  # sent/<collection>/, and the flat one of before
        for sent in [top, *(top.iterdir() if top.is_dir() else ())]:
            if sent.is_dir():
                for path in mine(dr, sent, ".json"):
                    path.unlink(missing_ok=True)
    (G / "prep" / f"{dr}.json").unlink(missing_ok=True)


def forget_outdated(row: dict) -> bool:
    """When what was done of a resource is of another export than the list's, forget it: of
    another attempt, or of the same attempt that GBIF wrote again since (the list's `successAt`
    is later than the note's; without either, the attempt alone counts). The download of another
    attempt goes too, and so does that of an attempt written again. True when it did."""
    note = G / "prep" / f"{row['dr']}.json"
    try:
        noted = json.loads(note.read_text())
        attempt, success = common.noted_attempt(noted), noted.get("successAt")
    except FileNotFoundError:
        return False
    except ValueError:  # a note half written: done again
        attempt, success, noted = None, None, {}
    if attempt == int(row["attempt"]) and noted_ids_from(noted) == ids_from() and noted.get("idsAt", ids_at()) != ids_at():
        # a note of before this was noted says nothing of where: its place is not compared
        print(time.strftime("%T"), row["dr"], f"was done with the ids of {noted['idsAt']}, this run takes them from "
              f"{ids_at()}: done again", flush=True)  # fmt: skip
        forget(row["dr"])
        return True
    if attempt == int(row["attempt"]) and noted_ids_from(noted) != ids_from():
        said = {"hdfs": "la-pipelines' identifier files", "solr": "the collection the portal reads"}.get
        print(time.strftime("%T"), row["dr"], f"was done with the ids of {said(noted_ids_from(noted), 'nowhere')}, this run takes them "
              f"from {said(ids_from(), 'nowhere')}: done again", flush=True)  # fmt: skip
        forget(row["dr"])
        return True
    if attempt == int(row["attempt"]):
        if not common.newer_success(row.get("successAt"), success):
            return False
        print(time.strftime("%T"), row["dr"], f"attempt {attempt} was written again by GBIF at {row['successAt']}, it was done from "
              f"the one of {success}: done again", flush=True)  # fmt: skip
        forget(row["dr"])
        # the same folder of the export: its files may have changed, or gone
        shutil.rmtree(G / "exports" / row["key"] / str(attempt), ignore_errors=True)
        return True
    print(time.strftime("%T"), row["dr"], f"was done from attempt {attempt}, the list has {row['attempt']}: done again", flush=True)
    forget(row["dr"])
    drop_other_exports(row)
    return True


def drop_other_exports(row: dict) -> None:
    """Remove the downloads of the other attempts of a resource's dataset, exports/<key>/<attempt>:
    never read again once the list has another. The list's own attempt is kept."""
    key = str(row.get("key") or "")
    folder = G / "exports" / key
    if not key or "/" in key or key.startswith(".") or not folder.is_dir():
        return
    for other in folder.iterdir():
        if other.is_dir() and other.name.isdigit() and other.name != str(int(row["attempt"])):
            shutil.rmtree(other, ignore_errors=True)
            print(time.strftime("%T"), row["dr"], f"the download of attempt {other.name} removed", flush=True)


def prepare(row: dict) -> list[tuple[str, str, str]]:
    """Download, ids and parts of one resource. Returns its conversions: (name, folder, ids file).
    What was done of an attempt that is not the list's is dropped first."""
    from gbif2biocache import ids as ids_module

    dr = row["dr"]
    note = G / "prep" / f"{dr}.json"
    forget_outdated(row)
    if note.exists():
        return [tuple(task) for task in json.loads(note.read_text())["tasks"]]
    t0 = time.time()
    folder, size = download(row["key"], row["attempt"])
    files = [(str(f), f.stat().st_size) for f in (folder / "Occurrence").glob("*.parquet")]
    parts = groups(files, row["records"])
    t1 = time.time()
    ids_file, kept, counts = "", 0, {"ids_removed": 0}
    if ids_from():
        pairs, counts = read_ids(dr)
        if len(parts) > 1:  # on disk, shared by the processes of its parts
            ids_file = G / "ids" / f"{dr}.sqlite"
            kept = ids_module.store(ids_file, pairs)
        else:
            ids_file = G / "ids" / f"{dr}.tsv"
            kept = ids_module.write(ids_file, pairs)
    tasks = [(dr, str(folder), str(ids_file))]
    if len(parts) > 1:
        tasks = []
        for number, names in enumerate(parts, 1):
            name = f"{dr}.p{number:03d}"
            # the same <datasetKey>/<attempt>/Occurrence/ as the export: the key is read from the path
            root = G / "parts" / name / row["key"] / str(row["attempt"])
            shutil.rmtree(G / "parts" / name, ignore_errors=True)
            (root / "Occurrence").mkdir(parents=True)
            for f in names:
                os.symlink(f, root / "Occurrence" / os.path.basename(f))
            shutil.copy(folder / fetch.NOTE, root / fetch.NOTE)
            tasks.append((name, str(root), str(ids_file)))
    stray = G / "state" / f"{dr}.json"  # a failure of an earlier prepare: in parts, never written again
    if len(parts) > 1 and stray.exists():
        stray.unlink()
    note.write_text(json.dumps({
        "dr": dr, "attempt": int(row["attempt"]), "successAt": row.get("successAt"), "idsFrom": ids_from(), "idsAt": ids_at(), "records_live": row["records"], "bytes": size, "files": len(files), "parts": len(parts), "ids": kept, **counts,
        "download_s": round(t1 - t0, 1), "ids_s": round(time.time() - t1, 1), "tasks": tasks,
    }))  # fmt: skip
    return tasks


def convert(
    name: str, folder: str, ids_file: str, options: list[str], attempt: int | None = None, success_at: str | None = None,
) -> None:  # fmt: skip
    dr = name.split(".")[0]
    attempt = int(Path(folder).name) if attempt is None else int(attempt)  # the folder is named after it
    state_file = G / "state" / f"{name}.json"
    if state_file.exists():
        done = json.loads(state_file.read_text())
        # a state written before it said its attempt is of its note's, which prepare() checked
        if done.get("ok") and done.get("attempt", attempt) == attempt and common.same_success(done.get("successAt"), success_at):
            return
    state = {"name": name, "dr": dr, "attempt": attempt, "successAt": success_at}
    try:
        log = G / "logs" / f"convert-{name}.log"
        unfinished = G / "docs" / f".tmp-{name}.jsonl.gz"
        command = ["/usr/bin/time", "-f", "TIME %e s %M KB", "gbif2biocache", "convert", folder, "--data-resource", dr,
                   *(["--ids", ids_file] if ids_file else []), *options, "--names-cache", str(G / "cache" / "names.sqlite"), "--out", str(unfinished),
                   "--report", str(G / "logs" / f"report-{name}.json")]  # fmt: skip
        with starting:  # one at a time, and the next only once this one has taken its memory
            while free_gb() < MIN_FREE_GB:
                if common.stopping():
                    stopped.set()
                    return
                time.sleep(15)
            if common.stopping():
                stopped.set()
                return
            state["started"] = time.strftime("%F %T")
            t0 = time.time()
            out = open(log, "w")
            process = subprocess.Popen(command, stdout=out, stderr=subprocess.STDOUT)
            time.sleep(SETTLE)
        code = process.wait()
        out.close()
        text = log.read_text()
        state["convert_s"] = round(time.time() - t0, 1)
        state["exit"] = code
        found = re.search(r"TIME ([\d.]+) s (\d+) KB", text)
        state["rss_gb"] = round(int(found.group(2)) / 2**20, 2) if found else None
        found = re.search(r"(\d+) documents", text)
        state["documents"] = int(found.group(1)) if found else None
        found = re.search(r"(\d+) records were not in the ids given", text)
        state["new_ids"] = int(found.group(1)) if found else 0
        state["ok"] = code == 0 and state["documents"] is not None
        if state["ok"]:
            os.replace(unfinished, G / "docs" / f"{name}.jsonl.gz")
        else:
            state["tail"] = text[-600:]
    except Exception as error:  # noqa: BLE001 - one resource must not stop the others
        state.update(ok=False, error=f"{type(error).__name__}: {error}"[:600])
    if not state.get("ok"):
        failed.add(dr)
    whole = state_file.with_suffix(".tmp")
    whole.write_text(json.dumps(state))
    os.replace(whole, state_file)  # never seen half written
    print(time.strftime("%T"), json.dumps(state)[:400], flush=True)


def converted_all(row: dict) -> bool:
    """Whether every conversion of a resource is done, of the list's export: as convert() would
    skip them all."""
    try:
        tasks = json.loads((G / "prep" / f"{row['dr']}.json").read_text())["tasks"]
    except (OSError, ValueError, KeyError):
        return False
    for name, *_ in tasks:
        try:
            done = json.loads((G / "state" / f"{name}.json").read_text())
        except (OSError, ValueError):
            return False
        attempt = int(row["attempt"])
        if not (done.get("ok") and done.get("attempt", attempt) == attempt and common.same_success(done.get("successAt"), row.get("successAt"))):
            return False
    return True


def main(argv: list[str]) -> int:
    options = common.setting("OPTS").split() + os.environ.get("EXTRA", "").split()
    for name in ("state", "ids", "parts", "prep", "docs", "logs", "tmp", "cache"):
        (G / name).mkdir(parents=True, exist_ok=True)
    rows = json.load(open(argv[0]))
    if len(argv) > 1:
        unknown = sorted(set(argv[1:]) - {row["dr"] for row in rows})
        if unknown:
            print("not in the list, so not converted:", *unknown, flush=True)
        rows = [row for row in rows if row["dr"] in argv[1:]]
    rows.sort(key=lambda row: -row["records"])
    converters = ThreadPoolExecutor(WORKERS)

    def one(row: dict) -> None:
        if common.stopping():
            stopped.set()
            return
        try:
            tasks = prepare(row)
        except Exception as error:  # noqa: BLE001
            failed.add(row["dr"])
            state = {"name": row["dr"], "dr": row["dr"], "attempt": int(row["attempt"]), "successAt": row.get("successAt"), "ok": False,
                     "error": f"prepare: {type(error).__name__}: {error}"[:600]}  # fmt: skip
            (G / "state" / f"{row['dr']}.json").write_text(json.dumps(state))
            print(time.strftime("%T"), row["dr"], "not prepared:", str(error)[:300], flush=True)
            return
        for task in tasks:
            converters.submit(convert, *task, options, row["attempt"], row.get("successAt"))

    pid_file = common.converting_file()
    other = common.claim(pid_file)
    if other is not None:
        print(time.strftime("%T"), f"refusing: another convert-all.py (pid {other}) runs in {G}; let it finish or stop it first", file=sys.stderr, flush=True)
        return 1
    try:
        for row in rows:  # before anything starts, so send-all.py sees no file of an older attempt
            forget_outdated(row)
        with ThreadPoolExecutor(PREPARERS) as preparers:
            list(preparers.map(one, rows))
        converters.shutdown(wait=True)
    finally:
        common.release(pid_file)
    left = sorted(row["dr"] for row in rows if row["dr"] not in failed and not converted_all(row)) if stopped.is_set() else []
    print(time.strftime("%T"), "convert-all stopped" if left else "convert-all finished", flush=True)
    if left:
        print(time.strftime("%T"), f"stopped by {common.stopped_by()}; {len(left)} resources left to convert:", *left, flush=True)
    if failed:
        print(time.strftime("%T"), f"{len(failed)} resources failed:", *sorted(failed), flush=True)
        return 1
    return 3 if left else 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    raise SystemExit(main(sys.argv[1:]))
