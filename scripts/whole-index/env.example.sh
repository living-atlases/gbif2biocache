# Settings of a run of a whole index. Copy to env.sh, change, and `. env.sh` before the scripts.

# The folder of the run: downloads, ids, documents, state and logs. It holds the exact
# coordinates of sensitive records: keep it closed to other users (chmod 700).
export G2B_WORK=/data/g2b

# The options every `convert` gets (see the README of the tool).
export OPTS="--collectory https://collections.example.org/ws --namematching https://namematching.example.org --match-by verbatim --time-zone Europe/Madrid --geocode $G2B_WORK/conf/geocode.json --lists https://lists.example.org --no-outlier-layers --sensitive https://sensitive.example.org --images https://images.example.org"

# la-pipelines' identifier files of a data resource, {dr} being its uid, and the hdfs command,
# so every record keeps the id it has in the portal, the removed ones too. Leave IDS_SOURCE out
# and the ids are read from LIVE, by the unique key the collectory names: a record found there
# keeps its id, any other gets the id derived from its gbifID, the same in every run.
export IDS_SOURCE='hdfs://namenode.example.org:9000/pipelines-data/{dr}/1/identifiers/ala_uuid/*.avro'
export HDFS=hdfs

# The nodes of the SolrCloud, and the collection of the trial. The scripts write only to a
# collection whose name starts with g2b-test-.
export SOLR_NODES=http://solr-1.example.org:8983/solr,http://solr-2.example.org:8983/solr
export COLLECTION=g2b-test-2026-12-28

# The collection, or the alias, the portal reads. It is only read: counts, the query
# watch-solr.py times and, without IDS_SOURCE, the ids of its records.
export LIVE=http://solr-1.example.org:8983/solr/biocache

# Start nothing after this time (HH:MM, local), for a run that has to be over by the morning.
# convert-all.py and send-all.py exit then with 3 when work is left. Leave it out for a load by day.
export STOP_AT=07:45
