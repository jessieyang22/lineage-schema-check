"""Static column-lineage check against declared schemas.

For every query.sql in Mozilla's public bigquery-etl repo that ships a schema.yaml,
parse the SQL with sqlglot and ask two questions:

1. Output columns. Does the column list we get from the SQL alone match the
   columns the schema.yaml declares? Then again, with the other schema.yaml files
   in the repo used as a catalog so SELECT * can be expanded.
2. Lineage. For each output column, can we trace it back to at least one column
   of a real upstream table (not a CTE, not a literal)?

Writes results/summary.json, results/per_query.csv, results/per_column.csv.
"""
from __future__ import annotations

import csv
import json
import re
import signal
import sys
from collections import Counter
from pathlib import Path

import sqlglot
import yaml
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.lineage import lineage
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import build_scope

DEFAULT_PROJECT = "moz-fx-data-shared-prod"
ROOT = Path(__file__).resolve().parent


class _AnyTagLoader(yaml.SafeLoader):
    """SafeLoader that ignores custom tags like !include-field-description."""


def _ignore_tag(loader, tag_suffix, node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_scalar(node)


_AnyTagLoader.add_multi_constructor("!", _ignore_tag)


def load_schema_fields(path: Path) -> list[str]:
    data = yaml.load(path.read_text(), Loader=_AnyTagLoader) or {}
    fields = data.get("fields") or []
    return [str(f["name"]).lower() for f in fields if isinstance(f, dict) and "name" in f]


def table_id(path: Path, sql_root: Path) -> str:
    rel = path.parent.relative_to(sql_root).parts
    return ".".join(rel[:3])


def build_catalog(sql_root: Path) -> dict:
    """project -> dataset -> table -> {column: type}, from every schema.yaml."""
    catalog: dict = {}
    for sp in sorted(sql_root.rglob("schema.yaml")):
        rel = sp.parent.relative_to(sql_root).parts
        if len(rel) != 3:
            continue
        try:
            cols = load_schema_fields(sp)
        except yaml.YAMLError:
            continue
        if not cols:
            continue
        p, d, t = (x.lower() for x in rel)
        catalog.setdefault(p, {}).setdefault(d, {})[t] = {c: "STRING" for c in dict.fromkeys(cols)}
    return catalog


JINJA_BLOCK = re.compile(r"{%.*?%}", re.S)
JINJA_EXPR = re.compile(r"{{.*?}}", re.S)
JINJA_COMMENT = re.compile(r"{#.*?#}", re.S)


def strip_jinja(sql: str) -> tuple[str, bool]:
    templated = bool(JINJA_BLOCK.search(sql) or JINJA_EXPR.search(sql))
    sql = JINJA_COMMENT.sub("", sql)
    sql = JINJA_BLOCK.sub("", sql)
    sql = JINJA_EXPR.sub("NULL", sql)
    return sql, templated


def main_select(sql: str):
    """Return the last statement that is a query (skips CREATE TEMP FUNCTION etc.)."""
    stmts = [s for s in sqlglot.parse(sql, read="bigquery") if s is not None]
    for s in reversed(stmts):
        if isinstance(s, exp.Query):
            return s
        if isinstance(s, exp.Create) and isinstance(s.expression, exp.Query):
            return s.expression  # CREATE VIEW ... AS SELECT
    return None


def default_project(tree: exp.Expression) -> exp.Expression:
    """dataset.table references get the default project so the catalog depth is uniform."""
    cte_names = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    for t in tree.find_all(exp.Table):
        if t.args.get("db") and not t.args.get("catalog"):
            t.set("catalog", exp.to_identifier(DEFAULT_PROJECT))
        elif not t.args.get("db") and t.name.lower() not in cte_names and "." in t.name:
            parts = t.name.split(".")
            if len(parts) == 3:
                t.set("catalog", exp.to_identifier(parts[0]))
                t.set("db", exp.to_identifier(parts[1]))
                t.set("this", exp.to_identifier(parts[2]))
            elif len(parts) == 2:
                t.set("catalog", exp.to_identifier(DEFAULT_PROJECT))
                t.set("db", exp.to_identifier(parts[0]))
                t.set("this", exp.to_identifier(parts[1]))
    return tree


def physical_tables(tree: exp.Expression) -> list[str]:
    cte_names = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    out = []
    for t in tree.find_all(exp.Table):
        if t.name.lower() in cte_names and not t.args.get("db"):
            continue
        if not t.name or isinstance(t.this, exp.Func) or t.find(exp.Unnest):
            continue
        out.append(".".join(p for p in (t.catalog, t.db, t.name) if p).lower())
    return sorted(set(out))


def has_top_star(q: exp.Query) -> bool:
    sel = q if isinstance(q, exp.Select) else q.find(exp.Select)
    if sel is None:
        return False
    return any(isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star))
               for e in sel.expressions)


def output_columns(q: exp.Query) -> list[str]:
    return [c.lower() for c in q.named_selects if c and c != "*"]


class _Timeout(Exception):
    pass


def _alarm(signum, frame):
    raise _Timeout()


def classify_leaf(leaf) -> str:
    """table: ends on a real table column. constant: no column reference at all
    (a literal, a query parameter, CURRENT_DATE()). unresolved: anything else, usually a
    struct field or a column of a table the catalog does not know."""
    if isinstance(leaf.source, exp.Table) or isinstance(leaf.expression, exp.Table):
        return "table"
    e = leaf.expression
    if isinstance(e, exp.Placeholder):
        return "unresolved"
    target = e.this if isinstance(e, exp.Alias) else e
    if target is not None and not list(target.find_all(exp.Column)) and not target.find(exp.Placeholder):
        return "constant"
    return "unresolved"


def trace_columns(qualified: exp.Query, cols: list[str], catalog: dict, per_col_seconds: int = 5):
    """For each output column, return (status, source_columns)."""
    results = {}
    try:
        scope = build_scope(qualified)
    except Exception:  # noqa: BLE001
        scope = None
    for col in cols:
        signal.signal(signal.SIGALRM, _alarm)
        signal.alarm(per_col_seconds)
        try:
            node = lineage(col, qualified, schema=catalog, dialect="bigquery", scope=scope, trim_selects=False)
            leaves = [n for n in node.walk() if not n.downstream]
            srcs, kinds = set(), set()
            for leaf in leaves:
                kind = classify_leaf(leaf)
                kinds.add(kind)
                if kind == "table":
                    src = leaf.source if isinstance(leaf.source, exp.Table) else leaf.expression
                    tname = ".".join(p for p in (src.catalog, src.db, src.name) if p).lower()
                    srcs.add(f"{tname}:{leaf.name.split('.')[-1].lower()}")
            if srcs and all(x.endswith(":*") for x in srcs):
                status = "table_only"  # reached a table, but only as SELECT * of an unknown schema
            elif srcs:
                status = "traced"
            elif kinds == {"constant"}:
                status = "constant"
            else:
                status = "unresolved"
            results[col] = (status, sorted(srcs))
        except _Timeout:
            results[col] = ("timeout", [])
        except Exception as e:  # noqa: BLE001
            results[col] = ("lineage_error", [type(e).__name__])
        finally:
            signal.alarm(0)
    return results


def add_view_schemas(sql_root: Path, catalog: dict, passes: int = 6) -> tuple[dict, int]:
    """Fill catalog gaps from SQL that lives in the repo but has no schema.yaml.

    Views (view.sql) and the few queries without a schema file are resolved against the
    catalog, and their output columns become that table's schema. Repeats so views of
    views resolve too. Returns (new catalog, number of tables added)."""
    import copy
    cat = copy.deepcopy(catalog)
    added = 0
    files = sorted(list(sql_root.rglob("view.sql")) + [q for q in sql_root.rglob("query.sql")
                                                        if not (q.parent / "schema.yaml").exists()])
    for _ in range(passes):
        new = 0
        for f in files:
            rel = f.parent.relative_to(sql_root).parts
            if len(rel) != 3:
                continue
            p, d, t = (x.lower() for x in rel)
            if t in cat.get(p, {}).get(d, {}):
                continue
            try:
                q = main_select(strip_jinja(f.read_text())[0])
                if q is None:
                    continue
                qq = qualify(default_project(q), schema=cat, dialect="bigquery",
                             validate_qualify_columns=False, identify=False)
            except Exception:  # noqa: BLE001
                continue
            cols = output_columns(qq)
            if not cols or has_top_star(qq):
                continue
            cat.setdefault(p, {}).setdefault(d, {})[t] = {c: "STRING" for c in dict.fromkeys(cols)}
            new += 1
        added += new
        if new == 0:
            break
    return cat, added


def qualify_error_kind(e: Exception) -> str:
    msg = str(e)
    if "missing source schemas" in msg:
        return "unqualified_column_unknown_source"
    if "Unknown column" in msg or "Unknown table" in msg:
        return "unknown_column_or_table"
    if "Cannot automatically join" in msg:
        return "ambiguous_using_join"
    return type(e).__name__


def analyze(sql_root: Path, limit: int | None = None, catalog: dict | None = None):
    catalog = catalog if catalog is not None else build_catalog(sql_root)
    known_tables = {f"{p}.{d}.{t}" for p in catalog for d in catalog[p] for t in catalog[p][d]}
    queries = sorted(p for p in sql_root.rglob("query.sql") if (p.parent / "schema.yaml").exists())
    if limit:
        queries = queries[:limit]
    per_query, per_column = [], []
    for qp in queries:
        tid = table_id(qp, sql_root)
        row = {"table": tid, "templated": False, "parse": "ok", "declared_cols": 0,
               "top_star": False, "nocat_match": False, "cat_match": False,
               "upstream_tables": 0, "upstream_in_catalog": 0, "cols_traced": 0, "cols_total": 0,
               "missing_cat": "", "extra_cat": ""}
        declared = list(dict.fromkeys(load_schema_fields(qp.parent / "schema.yaml")))
        row["declared_cols"] = len(declared)
        sql, row["templated"] = strip_jinja(qp.read_text())
        try:
            q = main_select(sql)
        except SqlglotError:
            q = None
            row["parse"] = "parse_error"
        if q is None:
            if row["parse"] == "ok":
                row["parse"] = "no_select"
            per_query.append(row)
            continue
        q = default_project(q)
        ups = physical_tables(q)
        row["upstream_tables"] = len(ups)
        row["upstream_in_catalog"] = sum(u in known_tables for u in ups)
        row["top_star"] = has_top_star(q)
        nocat = output_columns(q)
        row["nocat_match"] = (not row["top_star"]) and set(nocat) == set(declared)
        try:
            qq = qualify(q.copy(), schema=catalog, dialect="bigquery", validate_qualify_columns=False,
                         identify=False)
            catcols = output_columns(qq)
            row["cat_match"] = set(catcols) == set(declared) and not has_top_star(qq)
            row["missing_cat"] = ";".join(sorted(set(declared) - set(catcols)))[:300]
            row["extra_cat"] = ";".join(sorted(set(catcols) - set(declared)))[:300]
        except Exception as e:  # noqa: BLE001
            row["parse"] = f"qualify_error:{qualify_error_kind(e)}"
            per_query.append(row)
            continue
        traced = trace_columns(qq, [c for c in catcols if c in set(declared)], catalog)
        row["cols_total"] = len(traced)
        row["cols_traced"] = sum(1 for s, _ in traced.values() if s == "traced")
        for col, (status, srcs) in traced.items():
            per_column.append({"table": tid, "column": col, "status": status,
                               "all_upstream_in_catalog": row["upstream_in_catalog"] == row["upstream_tables"],
                               "n_sources": len(srcs) if status == "traced" else 0,
                               "sources": ";".join(srcs)[:300]})
        per_query.append(row)
    return catalog, per_query, per_column


def summarize(per_query, per_column, commit: str = "") -> dict:
    n = len(per_query)
    parsed = [r for r in per_query if r["parse"] == "ok"]
    star = sum(r["top_star"] for r in parsed)
    nocat = sum(r["nocat_match"] for r in per_query)
    cat = sum(r["cat_match"] for r in per_query)
    cols_total = sum(r["cols_total"] for r in per_query)
    cols_traced = sum(r["cols_traced"] for r in per_query)
    star_rows = [r for r in parsed if r["top_star"]]
    star_fixed = sum(r["cat_match"] for r in star_rows)
    ups = sum(r["upstream_tables"] for r in parsed)
    ups_in = sum(r["upstream_in_catalog"] for r in parsed)
    status = Counter(c["status"] for c in per_column)
    fanin = Counter(min(c["n_sources"], 5) for c in per_column if c["status"] == "traced")
    templated = [r for r in per_query if r["templated"]]
    nonconst = [c for c in per_column if c["status"] != "constant"]

    def traced_pct(cols):
        return round(100 * sum(c["status"] == "traced" for c in cols) / len(cols), 1) if cols else 0.0

    full = [c for c in nonconst if c["all_upstream_in_catalog"]]
    part = [c for c in nonconst if not c["all_upstream_in_catalog"]]
    return {
        "source_repo": "https://github.com/mozilla/bigquery-etl",
        "source_commit": commit,
        "sqlglot_version": sqlglot.__version__,
        "queries_with_schema": n,
        "parse_ok": len(parsed),
        "parse_failures": dict(Counter(r["parse"] for r in per_query if r["parse"] != "ok")),
        "templated_queries": len(templated),
        "templated_cat_match": sum(r["cat_match"] for r in templated),
        "top_level_star_queries": star,
        "nocatalog_exact_match": nocat,
        "nocatalog_exact_match_pct": round(100 * nocat / n, 1),
        "catalog_exact_match": cat,
        "catalog_exact_match_pct": round(100 * cat / n, 1),
        "star_queries_fixed_by_catalog": star_fixed,
        "upstream_table_refs": ups,
        "upstream_refs_in_catalog": ups_in,
        "upstream_refs_in_catalog_pct": round(100 * ups_in / ups, 1) if ups else 0.0,
        "columns_checked": cols_total,
        "columns_traced": cols_traced,
        "columns_traced_pct": round(100 * cols_traced / cols_total, 1) if cols_total else 0.0,
        "column_status": dict(status),
        "non_constant_columns": len(nonconst),
        "non_constant_traced_pct": traced_pct(nonconst),
        "cols_upstream_fully_cataloged": len(full),
        "traced_pct_upstream_fully_cataloged": traced_pct(full),
        "cols_upstream_partly_cataloged": len(part),
        "traced_pct_upstream_partly_cataloged": traced_pct(part),
        "traced_fan_in_capped_at_5": {str(k): v for k, v in sorted(fanin.items())},
    }


def _run_arm(args):
    sql_root, limit, use_views = args
    base = build_catalog(sql_root)
    cat, added = add_view_schemas(sql_root, base) if use_views else (base, 0)
    _, pq, pc = analyze(sql_root, limit, cat)
    return pq, pc, added


def _write(out: Path, per_query, per_column):
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "per_query.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(per_query[0].keys()))
        w.writeheader()
        w.writerows(per_query)
    with open(out / "per_column.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["table", "column", "status", "all_upstream_in_catalog",
                                          "n_sources", "sources"])
        w.writeheader()
        w.writerows(per_column)


def main(argv: list[str]) -> None:
    repo = Path(argv[1]) if len(argv) > 1 else ROOT / "vendor" / "bigquery-etl"
    limit = int(argv[2]) if len(argv) > 2 else None
    import subprocess
    from multiprocessing import Pool
    commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True,
                            text=True).stdout.strip()
    sql_root = repo / "sql"
    with Pool(2) as pool:
        (bq, bc, _), (vq, vc, added) = pool.map(_run_arm, [(sql_root, limit, False),
                                                           (sql_root, limit, True)])
    out = ROOT / "results"
    _write(out / "schema_yaml_only", bq, bc)
    _write(out / "with_view_schemas", vq, vc)
    base = summarize(bq, bc, commit)
    views = summarize(vq, vc, commit)
    summary = dict(base)
    summary["view_schemas_added"] = added
    for k, v in views.items():
        if k not in ("source_repo", "source_commit", "sqlglot_version"):
            summary[f"views_{k}"] = v
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main(sys.argv)
