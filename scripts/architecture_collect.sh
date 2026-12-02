#!/usr/bin/env bash
# Collect the architecture checks' findings from one checkout, as the JSON files
# scripts/architecture_report.py compares (spec/architecture.md).
#
#   scripts/architecture_collect.sh <checkout> <out dir> [--tests]
#
#   tach.json      Tach: imports
#   ruff.json      ruff with app/ruff-architecture.toml: raw SQL
#   models.json    manage.py check_architecture: relations and storage
#   runtime.json   with --tests: the test suite's own report (tests/architecture_guard.py). Needs
#                  DATABASE_URL. CI's `test` job writes this one itself, so it passes no --tests.
#
# Each check runs with <checkout>'s own tooling. A checkout from before the checks existed has
# none, and its files come out empty, which the report shows as "n/a". A finding makes a check exit
# non-zero; whether that matters is the report's call, so this script never fails on one.
set -u

checkout=$(cd "$1" && pwd)
out=$(mkdir -p "$2" && cd "$2" && pwd)
tests=${3:-}

cd "$checkout"
uv run tach check --output json > "$out/tach.json" || true
cd app
uv run ruff check --config ruff-architecture.toml --output-format json --exit-zero . \
    > "$out/ruff.json" || true
uv run python manage.py check_architecture --json > "$out/models.json" || true
if [ "$tests" = "--tests" ]; then
    ARCHITECTURE_REPORT="$out/runtime.json" uv run python -m pytest -q -p no:cacheprovider || true
fi
