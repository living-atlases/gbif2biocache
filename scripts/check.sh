#!/usr/bin/env bash
# The project's check: every test, in the project's own environment (it has duckdb; the
# system Python does not). The tests against Solr and biocache-service run when
# scripts/e2e-up.sh has them up, and are skipped, saying so, when not.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -x .venv/bin/pytest ] || { uv venv -q && uv pip install -q -e ".[dev]"; }
exec .venv/bin/pytest -q -rs "$@"
