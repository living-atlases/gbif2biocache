#!/usr/bin/env bash
# ala-hub (the records search of a Living Atlas) on the local index: the same pages a portal
# shows, reading the local biocache-service that scripts/e2e-up.sh starts.
#   ala-hub: http://localhost:8986
# It listens on localhost only, has no login and only reads. HUB_COLLECTORY is the collectory
# the names of collections and data resources come from (read only); without it those show
# as their uids.
set -euo pipefail
cd "$(dirname "$0")/.."
HUB="${G2B_HUB_NAME:-gbif2biocache-hub}"
HUB_PORT="${G2B_HUB_PORT:-8986}"
WS_PORT="${G2B_WS_PORT:-8985}"
VERSION="${HUB_VERSION:-8.3.0}"
COLLECTORY="${HUB_COLLECTORY:-http://127.0.0.1:9}"

if [ "$(curl -s -m 5 -o /dev/null -w '%{http_code}' "http://localhost:${WS_PORT}/index/fields")" != 200 ]; then
  echo "biocache-service is not up on port ${WS_PORT}: run scripts/e2e-up.sh first" >&2
  exit 1
fi
CONF="$PWD/.run/ala-hub"
rm -rf "$CONF" && mkdir -p "$CONF/config"
sed -e "s|HUB_URL|http://localhost:${HUB_PORT}|g" -e "s|HUB_PORT|${HUB_PORT}|g" \
  -e "s|WS_URL|http://localhost:${WS_PORT}|g" -e "s|COLLECTORY_URL|${COLLECTORY}|g" -e "s|OIDC_DISCOVERY|${HUB_OIDC_DISCOVERY:-http://127.0.0.1:9/.well-known/openid-configuration}|g" \
  e2e/hub/config/ala-hub-config.properties > "$CONF/config/ala-hub-config.properties"
cp e2e/hub/config/logback.xml e2e/hub/config/charts.json e2e/hub/config/grouped_facets_ala.json "$CONF/config/"

docker rm -f "$HUB" >/dev/null 2>&1 || true
# On the host's network: the hub and the browser must reach biocache-service at one address.
docker run -d --name "$HUB" --network host -v "$CONF:/data/ala-hub" \
  -e JAVA_OPTS="-Xmx1g -Xss512k -Djava.awt.headless=true -Dlogging.config=/data/ala-hub/config/logback.xml -Dspring.config.additional-location=/data/ala-hub/config/ -Dspring.config.name=application,application-local-config -Dserver.port=${HUB_PORT} -Dserver.address=127.0.0.1" \
  "livingatlases/ala-hub:${VERSION}" >/dev/null
echo "waiting for ala-hub..."
for _ in $(seq 1 60); do
  code="$(curl -s -m 20 -o /dev/null -w '%{http_code}' "http://localhost:${HUB_PORT}/occurrences/search?q=*:*&pageSize=1" || true)"
  if [ "$code" = 200 ]; then
    echo "ala-hub is up: http://localhost:${HUB_PORT}/occurrences/search?q=*:*"
    exit 0
  fi
  docker ps --format '{{.Names}}' | grep -qx "$HUB" || break  # it stopped: no use waiting
  sleep 5
done
echo "ala-hub did not come up (last status: ${code}); its last errors:" >&2
docker logs "$HUB" 2>&1 | grep -E ' ERROR |^Caused by' | tail -8 >&2
exit 1
