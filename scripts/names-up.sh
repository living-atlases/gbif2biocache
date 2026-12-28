#!/usr/bin/env bash
# Starts a local ala-namematching-server (127.0.0.1:9179) on a name index built by
# gbif-taxonomy-for-la, for `gbif2biocache convert --namematching http://127.0.0.1:9179`.
#
#   NAMES_INDEX  directory with cb/ id/ irmng/ vernacular/ (the index the portal uses)
#   NAMES_JAR    ala-namematching-server jar
#   NAMES_BIND   one more address to listen on (scripts/e2e-up.sh gives the address of its
#                Docker network, so biocache-service can reach the server)
#   NAMES_GROUPS, NAMES_SUBGROUPS  species group files of the portal (optional; the
#                server's own default is /data/ala-namematching-service/config/*.json)
#
# The index is only read. Stop it with scripts/names-down.sh.
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
: "${NAMES_INDEX:?set NAMES_INDEX to the name index directory}"
: "${NAMES_JAR:?set NAMES_JAR to the ala-namematching-server jar}"
[[ -d "$NAMES_INDEX/cb" ]] || { echo "No cb/ in $NAMES_INDEX: not a name index" >&2; exit 1; }
run="$here/.run/names"
bind="${NAMES_BIND:-127.0.0.1}"
mkdir -p "$run"
if [[ -f "$run/pid" ]] && kill -0 "$(cat "$run/pid")" 2>/dev/null; then
  echo "Already running (pid $(cat "$run/pid")): scripts/names-down.sh stops it"; exit 0
fi
# The server always listens on 127.0.0.1, and on NAMES_BIND too when that is another address.
connector() { printf '    - type: http\n      port: 9179\n      bindHost: %s\n' "$1"; }
{
  printf 'logging:\n  level: INFO\n  loggers:\n    au.org.ala: WARN\n    org.reflections: ERROR\n'
  printf 'server:\n  applicationConnectors:\n'
  connector 127.0.0.1
  [[ "$bind" == 127.0.0.1 ]] || connector "$bind"
  printf '  adminConnectors:\n    - type: http\n      port: 9180\n      bindHost: 127.0.0.1\n'
  printf 'search:\n  index: %s\n' "$NAMES_INDEX"
  # Species groups are resolved by name against the index, so they must be the portal's files.
  [[ -z "${NAMES_GROUPS:-}" ]] || printf '  groups: file://%s\n' "$(realpath "$NAMES_GROUPS")"
  [[ -z "${NAMES_SUBGROUPS:-}" ]] || printf '  subgroups: file://%s\n' "$(realpath "$NAMES_SUBGROUPS")"
} > "$run/config.yml"
(cd "$run" && exec java -Xmx"${NAMES_XMX:-4g}" -jar "$NAMES_JAR" server "$run/config.yml") > "$run/server.log" 2>&1 &
echo $! > "$run/pid"
for _ in $(seq 1 90); do
  if curl -fsS -o /dev/null "http://127.0.0.1:9179/api/search?q=Animalia" 2>/dev/null; then
    echo "Names server ready on http://127.0.0.1:9179 (pid $(cat "$run/pid"))"; exit 0
  fi
  kill -0 "$(cat "$run/pid")" 2>/dev/null || { echo "Names server exited:" >&2; tail -30 "$run/server.log" >&2; exit 1; }
  sleep 2
done
echo "Names server did not answer in 180 s:" >&2; tail -30 "$run/server.log" >&2; exit 1
