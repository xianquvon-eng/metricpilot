"""W2 评估脚本：事实层注入异动 → 检测召回率 + 归因 top-1 命中率。

这是简历上唯一敢写"准确率"的来源：不是拿真实数据自我表扬，而是在保留真值的前提下
注入已知异动，测量系统到底抓没抓到、归因拆没拆对。

注入设计（全部注入英国站、单一 SKU、游客订单——便于归因校验）：
    pulse  脉冲：某一天营收增加 mag × 当天基线（mag ∈ {1.0, 2.0, 4.0}，即 ×2/×3/×5 峰值）
    step   阶跃：连续 7 天每天增加 mag × 起始日基线（mag ∈ {0.5, 1.0}）
    trend  渐变：连续 7 天按 (1+g)^k − 1 复利增长（g ∈ {5%, 10%}/天）
每个（类型 × 幅度）重复 2 次，共 14 个事件，起始日互不重叠。

判定：
    召回：事件窗口内该序列出现 P0/P1 告警 → 命中（脉冲看当天，阶跃/渐变看窗口）
    归因：对命中的事件，取窗口内第一条告警日做分解，
          cust_type 维度 top-1 应为"游客"、product 维度 top-1 应为注入 SKU

用法：
    uv run inject_eval.py
    uv run inject_eval.py --db data/metricpilot.duckdb --eval-db data/metricpilot_eval.duckdb
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

import duckdb
import polars as pl
import yaml

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT / "src"))

from metricpilot import attribution, core  # noqa: E402

REPORT_DIR = ROOT / "reports"
INJECT_COUNTRY = "United Kingdom"
INJECT_SKU = "21908"          # 不在全期 Top20 的商品（便于验证商品层归因）
HOLIDAYS = {dt.date(2011, 5, 2), dt.date(2011, 5, 30), dt.date(2011, 8, 29),
            dt.date(2011, 4, 25)}  # 英格兰公共假日（周一）


def build_events(entity_daily, cfg) -> list[dict]:
    """生成注入事件表：类型 × 幅度 × 2 次，起始日为每两周一个的周一。"""
    mondays = [d for d in _daterange(dt.date(2011, 2, 14), dt.date(2011, 10, 3))
               if d.weekday() == 0 and d not in HOLIDAYS]
    slots = mondays[::2][:14]
    assert len(slots) == 14, f"日期槽不足：{len(slots)}"

    configs = [("pulse", 1.0), ("pulse", 2.0), ("pulse", 4.0),
               ("step", 0.5), ("step", 1.0),
               ("trend", 0.05), ("trend", 0.10)]

    ent = entity_daily.filter(pl.col("entity") == "英国站").sort("date_key")
    events = []
    for rep in range(2):
        for i, (etype, mag) in enumerate(configs):
            start = slots[rep * 7 + i]
            b0 = attribution.weekday_baseline(ent, "revenue", start, cfg)
            events.append({"id": len(events) + 1, "type": etype, "mag": mag,
                           "start": start, "baseline": b0})
    return events


def _daterange(a: dt.date, b: dt.date):
    d = a
    while d <= b:
        yield d
        d += dt.timedelta(days=1)


def event_window(ev: dict) -> tuple[dt.date, dt.date]:
    if ev["type"] == "pulse":
        return ev["start"], ev["start"]
    return ev["start"], ev["start"] + dt.timedelta(days=6)


def daily_delta(ev: dict, k: int) -> float:
    """事件窗口第 k 天（0 起）注入的营收增量。"""
    b0 = ev["baseline"]
    if ev["type"] == "pulse":
        return ev["mag"] * b0 if k == 0 else 0.0
    if ev["type"] == "step":
        return ev["mag"] * b0
    return b0 * ((1 + ev["mag"]) ** (k + 1) - 1 - ((1 + ev["mag"]) ** k - 1))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(ROOT / "data" / "metricpilot.duckdb"))
    parser.add_argument("--eval-db", default=str(ROOT / "data" / "metricpilot_eval.duckdb"))
    args = parser.parse_args()

    REPORT_DIR.mkdir(exist_ok=True)
    cfg = yaml.safe_load((ROOT / "metrics.yml").read_text(encoding="utf-8"))

    # ---------- 1. 用主库算事件与基线 ----------
    con = duckdb.connect(args.db, read_only=True)
    mart = core.load_mart(con)
    assignments, _ = core.resolve_entities(mart, cfg)
    entity_daily = core.build_entity_daily(mart, assignments, cfg)
    price = float(con.sql(f"""
        SELECT MEDIAN(unit_price) FROM fact_order_item
        WHERE product_key = '{INJECT_SKU}' AND quantity > 0
    """).fetchall()[0][0])
    con.close()
    events = build_events(entity_daily, cfg)

    total_delta = sum(daily_delta(ev, k) for ev in events
                      for k in range(1 if ev["type"] == "pulse" else 7))
    print(f"注入事件 {len(events)} 个，合计注入营收 {total_delta:,.0f}"
          f"（单价取 SKU {INJECT_SKU} 中位价 {price:.2f}）")

    # ---------- 2. 复制主库到评估库并注入 ----------
    Path(args.eval_db).unlink(missing_ok=True)
    con = duckdb.connect(args.eval_db)
    con.execute(f"ATTACH '{args.db}' AS src (READ_ONLY)")
    for t in ("dim_date", "dim_country", "dim_product", "dim_customer",
              "fact_order_item"):
        con.execute(f"CREATE OR REPLACE TABLE {t} AS SELECT * FROM src.{t}")
    con.execute("DETACH src")

    rows = []
    for ev in events:
        span = 1 if ev["type"] == "pulse" else 7
        for k in range(span):
            delta = daily_delta(ev, k)
            if delta < 1:
                continue
            day = ev["start"] + dt.timedelta(days=k)
            qty = max(1, int(round(delta / price)))
            rows.append((f"INJ{ev['id']:02d}_{k}", ev["id"], INJECT_SKU, qty,
                         day, price))
    inj_dates = {r[4] for r in rows}   # 评估用真值：全部注入日（归因份额窗口须排除）
    if rows:
        con.executemany(
            """INSERT INTO fact_order_item
               (invoice_no, product_key, customer_key, country, invoice_ts,
                invoice_date, hour_of_day, quantity, unit_price, revenue_gross,
                revenue_net, units_sold, units_returned, is_return, is_guest,
                is_nonpositive_price)
               VALUES (?, ?, NULL, ?, ?, ?, 10, ?, ?, ?, ?, ?, 0, false, true, false)""",
            [(r[0], r[2], INJECT_COUNTRY,
              dt.datetime.combine(r[4], dt.time(10, 0)), r[4],
              r[3], r[5], r[3] * r[5], r[3] * r[5], r[3]) for r in rows],
        )
    con.execute(attribution.ENTITY_MART_SQL)
    attribution.build_dimension_marts(con)
    print(f"评估库已生成：{args.eval_db}（注入 {len(rows)} 行）")

    # ---------- 3. 在评估库上跑监控（与生产完全同一套代码） ----------
    emart = core.load_mart(con)
    eassign, _ = core.resolve_entities(emart, cfg)
    edaily = core.build_entity_daily(emart, eassign, cfg)
    scored = core.add_rolling_baseline(core.to_long(edaily), cfg)
    scored = core.assign_alerts(scored, cfg)
    scored = core.add_cusum(scored, cfg)   # 文献增强：漂移通道
    alerts = scored.filter(
        (pl.col("tier").is_in(["P0", "P1"]))
        & (pl.col("entity") == "英国站")
        & (pl.col("metric") == "revenue")
    )
    drift_alerts = scored.filter(
        pl.col("drift_flag")
        & (pl.col("entity") == "英国站")
        & (pl.col("metric") == "revenue")
    )

    # 对照：主库同样的筛选（未注入）
    alerts_main = pl.DataFrame()  # 上次运行主库告警数（若有），这里直接从主库重跑一次
    con_main = duckdb.connect(args.db, read_only=True)
    mmart = core.load_mart(con_main)
    massign, _ = core.resolve_entities(mmart, cfg)
    mdaily = core.build_entity_daily(mmart, massign, cfg)
    mscored = core.assign_alerts(core.add_rolling_baseline(core.to_long(mdaily), cfg), cfg)
    alerts_main = mscored.filter(
        (pl.col("tier").is_in(["P0", "P1"]))
        & (pl.col("entity") == "英国站")
        & (pl.col("metric") == "revenue")
    )
    con_main.close()

    # ---------- 4. 召回与归因命中 ----------
    dims_eval = {d: attribution.load_dim_long(con, d) for d in ("cust_type", "product")}
    results = []
    for ev in events:
        lo, hi = event_window(ev)
        win = (pl.col("date_key") >= lo) & (pl.col("date_key") <= hi)
        hit = alerts.filter(win)
        dh = drift_alerts.filter(win)
        rec = {
            "id": ev["id"], "type": ev["type"], "mag": ev["mag"],
            "start": ev["start"], "hit": hit.height > 0, "drift": dh.height > 0,
            "cust_ok": None, "prod_ok": None,
        }
        if rec["hit"] or rec["drift"]:
            dates = hit["date_key"].to_list() + dh["date_key"].to_list()
            first = min(dates)
            # 文献增强（PatternRCA）：持续性异动 → 按事件窗口累计归因，锚定 onset 前份额
            onset = attribution.find_onset(edaily, "英国站", "revenue", first, cfg)
            w_end = ev["start"] + dt.timedelta(days=6) if ev["type"] != "pulse" else ev["start"]
            dec_c = attribution.decompose_window(
                edaily, dims_eval["cust_type"], "英国站", onset, w_end,
                countries=[INJECT_COUNTRY], cfg=cfg,
                share_end=onset, exclude_dates=inj_dates)
            dec_p = attribution.decompose_window(
                edaily, dims_eval["product"], "英国站", onset, w_end,
                countries=[INJECT_COUNTRY], cfg=cfg,
                share_end=onset, exclude_dates=inj_dates)
            rec["cust_ok"] = dec_c["dim_value"][0] == "游客"
            rec["prod_ok"] = dec_p["dim_value"][0] == INJECT_SKU
        results.append(rec)
    con.close()

    # ---------- 5. 报告 ----------
    n_hit = sum(r["hit"] for r in results)
    n_drift = sum(r["hit"] or r["drift"] for r in results)
    rows_md = []
    for r in results:
        rows_md.append(
            f"| {r['id']} | {r['type']} | {r['mag']:.2f} | {r['start']} | "
            f"{'✅' if r['hit'] else '—'} | "
            f"{('✅' if r['drift'] else '—') if not r['hit'] else '·'} | "
            f"{('✅' if r['cust_ok'] else ('—' if r['cust_ok'] is None else '❌'))} | "
            f"{('✅' if r['prod_ok'] else ('—' if r['prod_ok'] is None else '❌'))} |"
        )

    lines = [
        "# W2 · 注入异动评估（检测召回率与归因命中率）", "",
        f"- 注入位置：事实层（{INJECT_COUNTRY}，游客订单，SKU {INJECT_SKU}，"
        f"单价取中位价 {price:.2f}）",
        f"- 事件数：{len(events)}（3 类 × 多幅度 × 2 次重复），合计注入营收 {total_delta:,.0f}",
        "- 检测：与生产同一套 core.py（滚动基线 + 截面 FDR + 分级），P0/P1 记为检出",
        "- 归因：pulse 看当天、step/trend 看 7 天窗口；取首条告警日做维度分解",
        "", "## 逐事件结果", "",
        "| # | 类型 | 幅度 | 起始日 | 检测(P0/P1) | 漂移(CUSUM) | 归因·客户 | 归因·商品 |",
        "|---|---|---|---|---|---|---|---|",
        *rows_md,
        "",
        "## 汇总", "",
        f"- 检测召回率（P0/P1）：**{n_hit}/{len(results)} = {n_hit / len(results):.0%}**",
        f"- 含漂移通道（CUSUM）：**{n_drift}/{len(results)} = {n_drift / len(results):.0%}**",
    ]
    cust_n = sum(1 for r in results if r["cust_ok"])
    prod_n = sum(1 for r in results if r["prod_ok"])
    n_eval = sum(1 for r in results if r["cust_ok"] is not None)
    lines += [
        f"- 归因 top-1（客户类型=游客）：**{cust_n}/{n_eval}**（分母=检出事件数，含漂移通道）",
        f"- 归因 top-1（商品=注入 SKU）：**{prod_n}/{n_eval}**",
        f"- 对照组：未注入时英国站营收的 P0+P1 告警 {alerts_main.height} 条，"
        f"注入库运行后 {alerts.height} 条（含命中注入事件的告警）",
        "",
        "## 局限（面试要主动说）", "",
        "- 注入集中在单市场单 SKU 的游客订单；真实异动更分散，召回率不代表生产环境的全部情形",
        "- 注入会污染后续基线（阶跃/渐变尤其明显）——这正是现实中缓慢漂移难检测的原因",
        "- 归因准确率按 top-1 严格判定；top-3 口径会更宽松，报告中不采用",
    ]
    (REPORT_DIR / "03_injection_eval.md").write_text("\n".join(lines), encoding="utf-8")

    print(f"\n检测召回率（P0/P1） {n_hit}/{len(results)}；含漂移通道 {n_drift}/{len(results)}；"
          f"归因 top-1：客户 {cust_n}/{n_eval}、商品 {prod_n}/{n_eval}")
    print(f"✅ 产出：{REPORT_DIR / '03_injection_eval.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
