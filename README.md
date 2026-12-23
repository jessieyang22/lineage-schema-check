# lineage-schema-check

How far does static, column-level lineage get on a real production warehouse, and what decides whether it works? I ran it on every query in Mozilla's public BigQuery ETL repo that ships a declared schema, and checked the answers against those schemas.

## Why this exists

[Alkera](https://alkera.ai) (YC Fall 2026, San Francisco) builds governed AI agents for data engineering, analytics, and data science teams. Their site lists column-level lineage as a core feature and says agents "check downstream impact before making any change" ([alkera.ai](https://alkera.ai), [YC profile](https://www.ycombinator.com/companies/alkera-ai)). An agent can only check impact on columns it can trace. So I wanted to know how much of a real warehouse a parser can trace from SQL alone, how much it needs a catalog, and where the catalog comes from.

This repo does not use or test Alkera's product. It tests open-source static lineage (sqlglot) on public SQL.

## Data

- [mozilla/bigquery-etl](https://github.com/mozilla/bigquery-etl) at commit `2b03e940bf7a707a7e1c389998ecbe525a54eee9` (December 22, 2026), MPL-2.0. Only the `sql/` folder is used. The repo is cloned by `run.sh` and is not redistributed here.
- Ground truth for each query is the `schema.yaml` next to its `query.sql` (top-level field names).
- The catalog is built from every `schema.yaml` in the repo. A second catalog adds schemas derived from the repo's `view.sql` files (and the few queries without a schema file), resolved against the first catalog in repeated passes so views of views resolve too.

## What it does

`lineage_check.py`, for each `query.sql` with a `schema.yaml`:

1. Strips Jinja, skips `CREATE TEMP FUNCTION` statements, and parses the final query with sqlglot's BigQuery dialect.
2. Lists output columns from the SQL alone and compares them with the declared schema. A top-level `SELECT *` cannot be listed without a catalog.
3. Qualifies the query against the catalog (expands stars, attaches every column to a source) and compares again.
4. Runs sqlglot lineage on every declared output column and classifies it as `traced` (ends on a named column of a real table), `table_only` (ends on `SELECT *` of a table with no known schema), `constant` (a literal, `@submission_date`, `CURRENT_DATE()`), or `unresolved` (usually a struct field or a column of a table the catalog does not know).
5. Does all of this twice, once with the `schema.yaml` catalog and once with view-derived schemas added.

## Results

Headline numbers below are written by the code to `results/summary.json`. A test fails if this README disagrees with that file.

- Of 806 queries with a declared schema, the SQL alone lists the declared columns for 66.5%. Another 131 use a top-level `SELECT *` and cannot be listed without a catalog. The repo's own schema files fix 84 of those.
- Only 48.1% of upstream table references have a `schema.yaml` in the repo. The rest are mostly views (defined in `view.sql` with no schema file) and generated ping tables that live outside this folder.
- That gap breaks queries outright. 184 queries could not be qualified at all because a join has an unqualified column and at least one source has no known schema, so the parser cannot tell which table the column comes from.
- Catalog coverage decides column tracing. Columns whose upstream tables all have schemas trace to a source column 96.1% of the time. Columns with any uncataloged upstream trace only 74.2% of the time.
- Deriving schemas from SQL already in the repo helps. It added 614 view schemas, raised upstream coverage from 48.1% to 58.6%, let 577 queries qualify instead of 555, and raised traced columns from 6,312 to 6,895.

The catalog arm's exact-match rate (59.1%) is lower than SQL alone because queries that fail to qualify count as misses there. The SQL-only arm can still list their column names, but it cannot say where those columns come from.

<!-- headline:start -->
| Key | Value |
|---|---|
| `queries_with_schema` | 806 |
| `nocatalog_exact_match_pct` | 66.5 |
| `top_level_star_queries` | 131 |
| `star_queries_fixed_by_catalog` | 84 |
| `catalog_exact_match_pct` | 59.1 |
| `upstream_refs_in_catalog_pct` | 48.1 |
| `columns_checked` | 7790 |
| `columns_traced_pct` | 81.0 |
| `traced_pct_upstream_fully_cataloged` | 96.1 |
| `traced_pct_upstream_partly_cataloged` | 74.2 |
| `view_schemas_added` | 614 |
| `views_upstream_refs_in_catalog_pct` | 58.6 |
| `views_parse_ok` | 577 |
| `views_columns_traced` | 6895 |
<!-- headline:end -->

Per-query and per-column results are in `results/schema_yaml_only/` and `results/with_view_schemas/`.

## What this means for a data agent

Lineage quality is mostly a catalog problem, not a parser problem. When every upstream table has a schema, a free parser traces almost every column. When it does not, a quarter of the columns go dark and some queries cannot be resolved at all. A cheap first step is to derive schemas for views and intermediate models from the SQL that defines them before asking the warehouse. The next step is to pull the rest (generated and raw tables) from the warehouse's information schema, which this repo does not have access to.

## How to run

```bash
./run.sh            # clones mozilla/bigquery-etl at the pinned commit, runs both arms, runs tests
```

Or step by step:

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python lineage_check.py vendor/bigquery-etl   # about 10 CPU minutes per arm
.venv/bin/python -m pytest -q tests
```

## Limits

- Ground truth is top-level field names only. Nested struct fields are not compared.
- Jinja is stripped, not rendered. 55 queries do not parse after stripping, mostly templated ones.
- `traced` means sqlglot reached a named column of a table. It does not check that the transformation in between is right.
- Tables outside the repo (generated stable and live ping tables, other projects) have no schema here. A warehouse connection would close most of that gap.
- Results depend on sqlglot's version (pinned in `requirements.txt`).
