#!/usr/bin/env bash
# A local Solr with the biocache configset, to try a load and to run the Solr tests.
# Same Solr version la-docker-compose deploys (8.9.0). Listens on localhost only.
set -euo pipefail
cd "$(dirname "$0")/.."
NAME="${G2B_SOLR_NAME:-gbif2biocache-solr}"
PORT="${G2B_SOLR_PORT:-8984}"
if docker ps --format '{{.Names}}' | grep -qx "$NAME"; then
  echo "$NAME is already running on port $PORT"
  exit 0
fi
docker rm -f "$NAME" >/dev/null 2>&1 || true

# The biocache schema has spatial field types that need the JTS jars (not shipped with Solr).
JTS_VERSION=1.18.1
mkdir -p solr/lib
fetch_jar() { # name, Maven group path, sha256
  local jar="solr/lib/$1-${JTS_VERSION}.jar"
  [ -f "$jar" ] || curl -fsSL -o "$jar" "https://repo1.maven.org/maven2/$2/$1/${JTS_VERSION}/$1-${JTS_VERSION}.jar"
  echo "$3  $jar" | sha256sum -c --quiet
}
fetch_jar jts-core org/locationtech/jts 722ac3abeaea84a9496b632a227d09c612cf20069d31f8ebf25ff5810379d235
fetch_jar jts-io-common org/locationtech/jts/io 88fb08991ca6180dd2c84ae957c36bd00bbeb0932046722dc5344d18beb0b648
docker run -d --name "$NAME" -p "127.0.0.1:${PORT}:8983" \
  -v "$PWD/solr/biocache:/configsets/biocache:ro" \
  -v "$PWD/solr/lib/jts-core-${JTS_VERSION}.jar:/opt/solr/server/lib/ext/jts-core-${JTS_VERSION}.jar:ro" \
  -v "$PWD/solr/lib/jts-io-common-${JTS_VERSION}.jar:/opt/solr/server/lib/ext/jts-io-common-${JTS_VERSION}.jar:ro" \
  solr:8.9.0 solr-precreate biocache /configsets/biocache >/dev/null
for _ in $(seq 1 60); do
  if curl -fsS "http://localhost:${PORT}/solr/biocache/admin/ping" >/dev/null 2>&1; then
    echo "Solr is up: http://localhost:${PORT}/solr/biocache"
    exit 0
  fi
  sleep 2
done
echo "Solr did not answer in 2 minutes; last lines of its log:" >&2
docker logs --tail 30 "$NAME" >&2
exit 1
