#!/usr/bin/env bash
# Stop and remove the local end-to-end stack, with its index and its Cassandra data, and the
# names server if scripts/e2e-up.sh started one, and the ala-hub of scripts/hub-up.sh.
set -euo pipefail
docker rm -f "${G2B_WS_NAME:-gbif2biocache-ws}" "${G2B_CASSANDRA_NAME:-gbif2biocache-cassandra}" \
  "${G2B_SOLR_NAME:-gbif2biocache-solr}" >/dev/null 2>&1 || true
docker network rm g2b >/dev/null 2>&1 || true
"$(dirname "$0")/hub-down.sh" >/dev/null
"$(dirname "$0")/names-down.sh"
echo "stopped"
