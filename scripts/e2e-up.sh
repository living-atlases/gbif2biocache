#!/usr/bin/env bash
# The local end-to-end stack: Solr with the biocache configset, and biocache-service 3.8.1
# (with the Cassandra it will not start without) reading that Solr. Everything listens on
# localhost only, and biocache-service is configured to reach nothing outside this machine.
#   Solr:             http://localhost:8984/solr/biocache
#   biocache-service: http://localhost:8985
# With NAMES_INDEX and NAMES_JAR set (see scripts/names-up.sh) it also starts a names server
# on the address of the Docker network and gives it to biocache-service, which needs one to
# turn `lsid:<taxon>` into the taxon's lft-rgt range.
set -euo pipefail
cd "$(dirname "$0")/.."
NET=g2b
WS="${G2B_WS_NAME:-gbif2biocache-ws}"
CASSANDRA="${G2B_CASSANDRA_NAME:-gbif2biocache-cassandra}"
SOLR="${G2B_SOLR_NAME:-gbif2biocache-solr}"
WS_PORT="${G2B_WS_PORT:-8985}"

scripts/solr-up.sh
docker network create "$NET" >/dev/null 2>&1 || true
docker network connect "$NET" "$SOLR" 2>/dev/null || true

if ! docker ps --format '{{.Names}}' | grep -qx "$CASSANDRA"; then
  docker rm -f "$CASSANDRA" >/dev/null 2>&1 || true
  docker run -d --name "$CASSANDRA" --network "$NET" -e MAX_HEAP_SIZE=512M -e HEAP_NEWSIZE=128M \
    cassandra:3.11 >/dev/null
fi
echo "waiting for Cassandra..."
for _ in $(seq 1 60); do
  docker exec "$CASSANDRA" cqlsh -e 'describe keyspaces' >/dev/null 2>&1 && break
  sleep 3
done
docker exec "$CASSANDRA" cqlsh -e "CREATE KEYSPACE IF NOT EXISTS biocache WITH replication = {'class': 'SimpleStrategy', 'replication_factor': '1'}"

# biocache-service reads its configuration from a copy, so the names server can be put in it.
CONF="$PWD/.run/biocache"
rm -rf "$CONF" && mkdir -p "$CONF/config" && cp e2e/biocache/config/* "$CONF/config/"
if [[ -n "${NAMES_INDEX:-}" && -n "${NAMES_JAR:-}" ]]; then
  GATEWAY="$(docker network inspect "$NET" --format '{{(index .IPAM.Config 0).Gateway}}')"
  scripts/names-down.sh
  NAMES_BIND="$GATEWAY" scripts/names-up.sh
  sed -i "s|^namesearch.url = .*|namesearch.url = http://$GATEWAY:9179|" "$CONF/config/biocache-config.properties"
fi

docker rm -f "$WS" >/dev/null 2>&1 || true
docker run -d --name "$WS" --network "$NET" -p "127.0.0.1:${WS_PORT}:8080" \
  -v "$CONF:/data/biocache" -v "$CONF:/data/biocache-service" \
  livingatlases/biocache-service:3.8.1 >/dev/null
echo "waiting for biocache-service..."
for _ in $(seq 1 60); do
  if [ "$(curl -s -m 5 -o /dev/null -w '%{http_code}' "http://localhost:${WS_PORT}/index/fields")" = 200 ]; then
    echo "biocache-service is up: http://localhost:${WS_PORT}"
    exit 0
  fi
  sleep 5
done
echo "biocache-service did not answer in 5 minutes; its last errors:" >&2
docker logs "$WS" 2>&1 | grep -E '^Caused by' | tail -5 >&2
exit 1
