"""看板的数据读取；文件版本参与缓存键，重跑分析后自动失效。"""
from __future__ import annotations

import datetime as dt
from pathlib import Path

import duckdb
import polars as pl
import streamlit as st
import yaml

from metricpilot import attribution, core

ROOT = Path(__file__).resolve().parents[2]
DB_PATH = ROOT / "data" / "metricpilot.duckdb"
REPORT_DIR = ROOT / "reports"


def source_version() -> tuple:
    paths = [ROOT / "metrics.yml", DB_PATH, Path(str(DB_PATH) + ".wal"),
             REPORT_DIR / "02_alerts.csv", REPORT_DIR / "03_injection_eval.md"]
    return tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) if p.exists()
                 else (str(p), None, None) for p in paths)


@st.cache_data(show_spinner=False, ttl=300, max_entries=4)
def load_snapshot(version: tuple):
    cfg = yaml.safe_load((ROOT / "metrics.yml").read_text(encoding="utf-8"))
    if not DB_PATH.exists():
        raise FileNotFoundError(2, "未找到数据仓库", str(DB_PATH))
    with duckdb.connect(str(DB_PATH), read_only=True) as con:
        mart = core.load_mart(con)
    assignments, coverage = core.resolve_entities(mart, cfg)
    daily = core.build_entity_daily(mart, assignments, cfg)
    return cfg, daily, coverage, assignments


@st.cache_data(show_spinner=False, ttl=300, max_entries=4)
def load_alerts(version: tuple) -> pl.DataFrame:
    return pl.read_csv(REPORT_DIR / "02_alerts.csv", try_parse_dates=True).sort(
        ["date_key", "tier", "entity", "metric"], descending=[True, False, False, False])


@st.cache_data(show_spinner=False, ttl=300, max_entries=64)
def load_series(version: tuple, entity: str, metric: str) -> pl.DataFrame:
    cfg, daily, _, _ = load_snapshot(version)
    series = core.to_long(daily).filter((pl.col("entity") == entity) & (pl.col("metric") == metric))
    return core.add_rolling_baseline(series, cfg).sort("date_key")


@st.cache_data(show_spinner=False, ttl=300, max_entries=64)
def load_decomposition(version: tuple, entity: str, date: dt.date, metric: str, dimension: str):
    cfg, daily, _, assignments = load_snapshot(version)
    with duckdb.connect(str(DB_PATH), read_only=True) as con:
        dim = attribution.load_dim_long(con, dimension)
    return attribution.decompose(daily, dim, entity, date, metric=metric,
                                 countries=assignments[entity], cfg=cfg)


@st.cache_data(show_spinner=False, ttl=300, max_entries=64)
def load_drilldown(version: tuple, entity: str, date: dt.date, metric: str):
    """下钻沿用所选实体、日期与指标，SQL 值使用参数绑定。"""
    _, _, _, assignments = load_snapshot(version)
    countries = assignments[entity]
    value_sql = {"revenue": "f.revenue_net", "orders": "f.invoice_no", "units_sold": "f.units_sold"}
    if metric not in value_sql:
        raise ValueError(f"不支持的下钻指标：{metric}")
    aggregate = f"COUNT(DISTINCT {value_sql[metric]})" if metric == "orders" else f"SUM({value_sql[metric]})"
    scope = "f.invoice_date = ?"
    params = [date]
    if countries is not None:
        scope += " AND f.country IN (SELECT unnest(?))"
        params.append(countries)
    with duckdb.connect(str(DB_PATH), read_only=True) as con:
        customers = con.execute(f"""
            SELECT COALESCE(CAST(f.customer_key AS VARCHAR), '游客（未识别客户）') AS 客户,
                   CASE WHEN f.customer_key IS NULL THEN '游客'
                        WHEN c.first_order_date = f.invoice_date THEN '新客' ELSE '老客' END AS 类型,
                   {aggregate} AS 指标值
            FROM fact_order_item f LEFT JOIN dim_customer c USING(customer_key)
            WHERE {scope} GROUP BY 1, 2 ORDER BY 指标值 DESC, 客户 LIMIT 10
        """, params).pl()
        products = con.execute(f"""
            SELECT f.product_key AS SKU, ANY_VALUE(p.product_desc) AS 商品,
                   {aggregate} AS 指标值
            FROM fact_order_item f LEFT JOIN dim_product p USING(product_key)
            WHERE {scope} GROUP BY 1 ORDER BY 指标值 DESC, SKU LIMIT 10
        """, params).pl()
    return customers, products


EVAL_SCHEMA = {"id": pl.Int64, "type": pl.String, "mag": pl.Float64, "start": pl.Date,
               "detected": pl.Boolean, "drift": pl.Boolean, "cust_ok": pl.Boolean, "prod_ok": pl.Boolean}


def parse_eval_table(markdown: str) -> pl.DataFrame:
    """按表头解析，兼容旧报告以及增加 CUSUM 列后的报告。"""
    headers, rows = [], []
    for line in markdown.splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if cells[0] == "#":
            headers = cells
            continue
        if not cells[0].isdigit() or len(cells) != len(headers):
            continue
        fields = dict(zip(headers, cells))
        if not all(k in fields for k in ("类型", "幅度", "起始日", "检测(P0/P1)", "归因·客户", "归因·商品")):
            continue
        rows.append({"id": int(fields["#"]), "type": fields["类型"], "mag": float(fields["幅度"]),
                     "start": dt.date.fromisoformat(fields["起始日"]),
                     "detected": "✅" in fields["检测(P0/P1)"],
                     "drift": "✅" in fields.get("漂移(CUSUM)", ""),
                     "cust_ok": "✅" in fields["归因·客户"], "prod_ok": "✅" in fields["归因·商品"]})
    return pl.DataFrame(rows, schema=EVAL_SCHEMA)


@st.cache_data(show_spinner=False, ttl=300, max_entries=4)
def load_evaluation(version: tuple):
    markdown = (REPORT_DIR / "03_injection_eval.md").read_text(encoding="utf-8")
    return parse_eval_table(markdown), markdown


def clear_dashboard_cache():
    for loader in (load_snapshot, load_alerts, load_series, load_decomposition, load_drilldown, load_evaluation):
        loader.clear()
