#!/usr/bin/env bash
# Stops the names server started by scripts/names-up.sh.
set -euo pipefail
run="$(cd "$(dirname "$0")/.." && pwd)/.run/names"
if [[ -f "$run/pid" ]]; then
  kill "$(cat "$run/pid")" 2>/dev/null || true
  rm -f "$run/pid"
fi
