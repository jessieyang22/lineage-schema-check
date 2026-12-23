#!/usr/bin/env bash
# Reproduce results/ from scratch. Needs python3.12 and git.
set -euo pipefail
cd "$(dirname "$0")"
COMMIT=2b03e940bf7a707a7e1c389998ecbe525a54eee9
if [ ! -d vendor/bigquery-etl ]; then
  git clone --filter=blob:none --sparse https://github.com/mozilla/bigquery-etl.git vendor/bigquery-etl
  git -C vendor/bigquery-etl sparse-checkout set sql
fi
git -C vendor/bigquery-etl checkout -q "$COMMIT"
[ -d .venv ] || python3.12 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
.venv/bin/python lineage_check.py vendor/bigquery-etl
.venv/bin/python -m pytest -q tests
