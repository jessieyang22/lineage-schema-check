import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import lineage_check as L  # noqa: E402
from sqlglot.optimizer.qualify import qualify  # noqa: E402

P = "moz-fx-data-shared-prod"
CATALOG = {P: {"telemetry": {"clients_daily": {"client_id": "STRING", "country": "STRING",
                                               "submission_date": "STRING"}}}}


def _qualified(sql):
    q = L.default_project(L.main_select(L.strip_jinja(sql)[0]))
    return q, qualify(q.copy(), schema=CATALOG, dialect="bigquery", validate_qualify_columns=False,
                      identify=False)


def test_star_needs_catalog():
    q, qq = _qualified("SELECT * FROM telemetry.clients_daily")
    assert L.has_top_star(q)
    assert L.output_columns(q) == []
    assert sorted(L.output_columns(qq)) == ["client_id", "country", "submission_date"]


def test_cte_traced_to_table():
    _, qq = _qualified("WITH a AS (SELECT client_id AS cid FROM telemetry.clients_daily) "
                       "SELECT cid AS id FROM a")
    res = L.trace_columns(qq, ["id"], CATALOG)
    assert res["id"][0] == "traced"
    assert res["id"][1] == [f"{P}.telemetry.clients_daily:client_id"]


def test_constant_and_param():
    _, qq = _qualified("SELECT 'metrics' AS ping_type, @submission_date AS d, client_id "
                       "FROM telemetry.clients_daily")
    res = L.trace_columns(qq, ["ping_type", "d", "client_id"], CATALOG)
    assert res["ping_type"][0] == "constant"
    assert res["d"][0] == "constant"
    assert res["client_id"][0] == "traced"


def test_struct_field_of_uncataloged_table_is_unresolved():
    _, qq = _qualified("SELECT client_info.client_id AS client_id FROM other_stable.metrics_v1")
    res = L.trace_columns(qq, ["client_id"], CATALOG)
    assert res["client_id"][0] != "traced"


def test_temp_function_skipped_and_jinja_flagged():
    sql = "CREATE TEMP FUNCTION f(x INT64) AS (x + 1);\n{% if true %}SELECT f(1) AS y{% endif %}"
    stripped, templated = L.strip_jinja(sql)
    assert templated
    assert L.output_columns(L.main_select(stripped)) == ["y"]


SUMMARY = ROOT / "results" / "summary.json"


@pytest.mark.skipif(not SUMMARY.exists(), reason="run lineage_check.py first")
def test_readme_numbers_match_results():
    """Every row in the README's headline table must equal results/summary.json."""
    summary = json.loads(SUMMARY.read_text())
    readme = (ROOT / "README.md").read_text()
    block = readme.split("<!-- headline:start -->")[1].split("<!-- headline:end -->")[0]
    rows = re.findall(r"^\|\s*`(\w+)`\s*\|\s*([^|]+?)\s*\|", block, re.M)
    assert len(rows) >= 8
    for key, val in rows:
        assert str(summary[key]) == val, f"{key}: README {val} vs results {summary[key]}"
    # Prose numbers in the Results section must also appear in summary.json.
    results = readme.split("## Results")[1].split("## ")[0]
    allowed = set()
    for v in summary.values():
        vals = v.values() if isinstance(v, dict) else [v]
        allowed |= {str(x) for x in vals if isinstance(x, (int, float)) and not isinstance(x, bool)}
    for num in re.findall(r"(?<![\w.])(\d+(?:\.\d+)?)%?", results.replace(",", "")):
        assert num in allowed, f"README number {num} not found in summary.json"


def test_view_schema_derived_from_view_sql(tmp_path):
    d = tmp_path / P / "telemetry" / "clients_view"
    d.mkdir(parents=True)
    (d / "view.sql").write_text(f"CREATE OR REPLACE VIEW `{P}.telemetry.clients_view` AS "
                                "SELECT * EXCEPT (country) FROM telemetry.clients_daily")
    cat, added = L.add_view_schemas(tmp_path, CATALOG)
    assert added == 1
    assert sorted(cat[P]["telemetry"]["clients_view"]) == ["client_id", "submission_date"]
    assert "clients_view" not in CATALOG[P]["telemetry"]


def test_star_of_uncataloged_table_is_table_only():
    _, qq = _qualified("WITH a AS (SELECT * FROM other_stable.metrics_v1) SELECT a.x AS x FROM a")
    res = L.trace_columns(qq, ["x"], CATALOG)
    assert res["x"][0] in ("table_only", "unresolved")
