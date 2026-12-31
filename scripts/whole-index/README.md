# A run of a whole index

The scripts that built a trial collection with every data resource of a portal that has an export in GBIF's bucket, and compared it with the collection the portal reads. What that run gave is in [docs/DESIGN.md](../../docs/DESIGN.md#a-run-of-the-whole-index).

They are the scripts of one run on one portal, not a finished tool: they need a machine with the portal's HDFS (for the ids la-pipelines keeps) and a SolrCloud to write a trial collection to. Linux only (they read `/proc/meminfo` and use `/usr/bin/time`).

## What you need

- The tool installed with the extra that reads Avro: `uv pip install -e ".[whole-index]"`.
- A folder for the run with room for the exports and the documents (the Spanish node: 13 GB of exports, 31 GB in all for 38.6 million records). It holds the exact coordinates of sensitive records, so close it to other users.
- A collection made for the trial, with the portal's configset, whose name starts with `g2b-test-`. The scripts refuse to write to any other.
- The settings: copy `env.example.sh` to `env.sh`, change it and run `. env.sh`.

## The steps

```bash
python list-resources.py --collectory https://collections.example.org/ws --biocache https://biocache-ws.example.org --out $G2B_WORK/conf/resources.json
python watch-solr.py >> $G2B_WORK/logs/watch.log &
python convert-all.py $G2B_WORK/conf/resources.json > $G2B_WORK/logs/convert-all.log &
python send-all.py --until-done > $G2B_WORK/logs/send-all.log
curl "http://solr-1.example.org:8983/solr/$COLLECTION/update?commit=true"
python count-resources.py $G2B_WORK/conf/resources.json
python compare-facets.py
```

- `list-resources.py` writes the list of data resources with an export: uid, dataset key, attempt, records, bytes. It only reads the collectory, biocache-service and the bucket.
- `list-resources.py --status-out $G2B_WORK/conf/status.json` writes, next to that list, the status of every data resource the portal has records of, also those with no dataset key (`noKey`) or no finished export (`missing`): its name, key, records, latest attempt, when GBIF wrote that attempt's `_SUCCESS` (`successAt`) and bytes, and the totals of resources and records per status. The list for `convert-all.py` stays the same. The top of the file says which collection it was compared with (`collection`), whether that collection exists (`collectionExists`: `true` or `false`, `null` without `--collection`) and how (`comparedBy`). Without `--collection`, or with one that does not exist (`comparedBy` is then `null`), every resource with an export is `available`.
- `list-resources.py --collection http://solr-1:8983/solr/g2b-test-… --status-out …` compares that status with what a collection or alias has, in one facet query: per data resource, the attempts and `_SUCCESS` times its documents say and its last load. When the documents say their attempt (gbif2biocache wrote them), a resource is `outdated` if the collection has an older attempt (`attempt`), or the same one that GBIF wrote again since (`reprocessed`); with several attempts the lowest counts. When they do not (la-pipelines wrote them, `comparedBy` is `date`), it is `outdated` if GBIF finished the export after the resource's last load (`newer`); so is a resource whose documents say no attempt in a collection where others do. Otherwise it is `loaded`, or `available` when the collection has none of its records.
- `convert-all.py` downloads each export, reads its ids from HDFS and converts it, several at a time, a big resource in parts. It starts a conversion only when the machine has memory free for it (`MIN_FREE_GB`). Give it uids after the list to convert only those. It exits with 1 when a resource could not be downloaded, read or converted, after converting the others, and says which in its last line.
- `send-all.py` sends each file of documents as it gets ready, with `--replace none --no-commit`. Before the first file of a data resource, it deletes once what the collection has of that resource (by a query, without a commit), so the records the publisher removed do not stay; the other files of the resource wait for that delete. A second run that goes on does not delete again what it already sent of the same attempt. It refuses at once, exiting with 1, a collection that does not exist, and exits with 1 too when a file could not be sent after six tries. With `CLUSTERS` set to the file `cluster` wrote, it sends the duplicates too, and deletes nothing: that pass writes the same ids again. The commit at the end is yours to send, to any of the nodes.
- `watch-solr.py` writes a file `STOP` in the folder of the run when a Solr node has little disk left or the portal's own collection answers slowly; the other two start nothing else once it is there. Remove the file to go on.
- `count-resources.py` and `compare-facets.py` compare the trial with the portal's collection by counts: records per data resource, then the records of each value of some 50 fields. Give `compare-facets.py` field names to ask only those, the portal's layer fields among them.

`send-all.py --until-done` stops once nothing is left to send and `convert-all.py` is no longer running, which it knows by the pid file `converting.pid` in the folder of the run. A second run of `convert-all.py` or `send-all.py` goes on where the first stopped: what is done is noted in `prep/` and `state/`, and what is sent in `sent/<collection>/`, each with the attempt of the export it comes from. A load of the same resources into another collection sends them again, and so does one after GBIF wrote a newer attempt: when the list has another attempt than the one in `prep/`, `convert-all.py` drops what was done of that resource (its note, states, documents, parts, ids and marks of having been sent, to any collection), then downloads, converts and sends it again; it does that before it starts anything, so start it before `send-all.py`. The old download stays in `exports/`. Only the number of the attempt counts: an attempt GBIF wrote again under the same number (`reprocessed` in the status) is not converted again: for that, remove its files by hand, as below. Files written before the attempt was noted are read so: a note in `prep/` is of the attempt its folders are named after, a state of the attempt of its note, and the flat `sent/` of before is not read, so everything converted is sent again once. To convert a resource again by hand, remove its files in `prep/`, `state/` and `sent/`.

## What was run and what was not

The run of 2026-12-28 used these scripts with the names of its machines written in them. They were then changed to take their settings from the environment, and run again on the same machine: `list-resources.py` gave the same 437 resources, `convert-all.py` converted two (one of them in three parts) to the same number of documents, `count-resources.py` gave the counts of that night, `compare-facets.py` the same result in the two fields it was asked, and `watch-solr.py` ran for one round. `send-all.py` was not run again against a SolrCloud after the change: its loop and its refusal of a collection that is not a trial were, and the sending is covered by a unit test. Nor were, after them, the load of a newer attempt or into another collection, the delete before the first file of a resource and the refusal of a collection that does not exist: unit tests cover them, with Solr and the commands faked.
