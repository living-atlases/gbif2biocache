#!/usr/bin/env bash
# Stop and remove the local ala-hub.
set -euo pipefail
docker rm -f "${G2B_HUB_NAME:-gbif2biocache-hub}" >/dev/null 2>&1 || true
echo "stopped"
