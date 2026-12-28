#!/usr/bin/env bash
# Stop and remove the local Solr that scripts/solr-up.sh started, with its index.
set -euo pipefail
docker rm -f "${G2B_SOLR_NAME:-gbif2biocache-solr}" >/dev/null 2>&1 || true
echo "stopped"
