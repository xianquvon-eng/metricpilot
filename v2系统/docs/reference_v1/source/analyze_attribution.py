"""W2 归因演示：把真实异动拆到国家 / 客户类型 / 商品层，并做客户与商品下钻。

案例：
    1. 2011-09-20 大盘营收 +304%——按国家、客户类型、商品层分解
       （已知真相：客户 17450/14866 两笔老客大单）
    2. 2011-09-20 英国站（单市场实体）——客户类型 + 商品层
    3. 2011-09-20 英国站客单价——量/率拆分（营收效应 vs 订单效应）
    4. 一个自动挑选的平静日作对照（分解应无单一主导维度）

产出：
    reports/03_attribution_demo.md

用法：
    uv run analyze_attribution.py
    uv run analyze_attribution.py --date 2011-09-20 --db data/metricpilot.duckdb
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

DB_PATH = ROOT / "data" / "metricpilot.duckdb"
REPORT_DIR = ROOT / "reports"


def money(x: float) -> str:
    return f"{x:,.0f}"


def decomp_table(decomp: pl.DataFrame, top: int = 6) -> list[str]:
    lines = [
        "| 维度值 | 实际 | 期望(份额×基线) | 贡献 | 占总偏差 |",
        "|---|---|---|---|---|",
    ]
    total = float(decomp["contribution"].sum())
    for row in decomp.head(top).iter_rows(named=True):
        lines.append(
            f"| {row['dim_value']} | {money(row['actual'])} | {money(row['expected'])} | "
            f"{money(row['contribution'])} | {row['contribution'] / total:+.0%} |"
        )
    if decomp.height > top:
        rest = float(decomp.tail(decomp.height - top)["contribution"].sum())
        lines.append(f"| （其余 {decomp.height - top} 项合计） | — | — | {money(rest)} | "
                     f"{rest / total:+.0%} |")
    return lines


def run_case(entity_daily, dims, cfg, entity: str, countries, date,
             metric: str = "revenue") -> tuple[list[str], dict]:
    lines, summary = [], {"entity": entity, "date": str(date), "metric": metric}
    ent = entity_daily.filter(pl.col("entity") == entity).sort("date_key")
    actual = float(ent.filter(pl.col("date_key") == date)[metric][0])
    b = attribution.weekday_baseline(ent, metric, date, cfg)
    summary.update(actual=actual, baseline=b, delta=actual - b, rel=actual / b - 1)
    lines.append(f"### {entity} · {date} · {metric}")
    lines.append("")
    lines.append(f"实际 **{money(actual)}**，基线 **{money(b)}**，"
                 f"偏差 **{money(actual - b)}（{actual / b - 1:+.0%}）**")
    lines.append("")

    # 文献增强（PatternRCA）：先判模式——持续型异动的份额窗口截断到 onset 之前
    onset = attribution.find_onset(entity_daily, entity, metric, date, cfg)
    if onset != date:
        lines.append(f"（持续性检测：偏离起始于 **{onset}**，份额窗口已截断至此前）")
        lines.append("")

    for dim_name, label in (("country", "国家维度"), ("cust_type", "客户类型维度"),
                            ("product", "商品层维度")):
        if dim_name == "country" and countries is not None:
            continue  # 单市场实体没有国家维度
        dec = attribution.decompose(entity_daily, dims[dim_name], entity, date,
                                    metric=metric, countries=countries, cfg=cfg,
                                    share_end=onset)
        s, d = attribution.check_additivity(dec, entity_daily, entity, date, metric, cfg)
        summary[f"additive_{dim_name}"] = abs(s - d)
        lines.append(f"**{label}**（Σ贡献 {money(s)} vs 总偏差 {money(d)}，"
                     f"误差 {abs(s - d):.2e}）")
        lines.append("")
        lines.extend(decomp_table(dec))
        lines.append("")
    return lines, summary


def customer_drilldown(con, date, country: str = "United Kingdom", top: int = 3) -> pl.DataFrame:
    """客户级下钻：当日营收 Top 客户（含首单日，可判断新老客）。"""
    return con.sql(f"""
        SELECT f.customer_key,
               c.first_order_date,
               SUM(f.revenue_net) AS rev
        FROM fact_order_item f
        LEFT JOIN dim_customer c USING(customer_key)
        WHERE f.invoice_date = DATE '{date}' AND f.country = '{country}'
        GROUP BY 1, 2
        ORDER BY rev DESC
        LIMIT {top}
    """).pl()


def sku_drilldown(con, date, country: str = "United Kingdom", top: int = 3) -> pl.DataFrame:
    """商品级下钻：当日营收 Top SKU（用于解释商品层归因里的"其他"）。"""
    return con.sql(f"""
        SELECT f.product_key,
               ANY_VALUE(p.product_desc) AS descr,
               SUM(f.revenue_net) AS rev
        FROM fact_order_item f
        LEFT JOIN dim_product p USING(product_key)
        WHERE f.invoice_date = DATE '{date}' AND f.country = '{country}'
        GROUP BY 1
        ORDER BY rev DESC
        LIMIT {top}
    """).pl()


def find_calm_date(entity_daily, cfg, start: dt.date, end: dt.date,
                   exclude: set[dt.date]) -> tuple[dt.date, float]:
    """在区间内自动找大盘营收 |相对偏差| 最小的交易日（对照案例用）。"""
    ent = entity_daily.filter(pl.col("entity") == "大盘（全部市场）").sort("date_key")
    best: tuple[dt.date, float] | None = None
    for d in ent["date_key"].to_list():
        if not (start <= d <= end) or d in exclude:
            continue
        try:
            b = attribution.weekday_baseline(ent, "revenue", d, cfg)
        except ValueError:
            continue
        rel = abs(float(ent.filter(pl.col("date_key") == d)["revenue"][0]) / b - 1)
        if best is None or rel < best[1]:
            best = (d, rel)
    if best is None:
        raise RuntimeError("找不到平静日")
    return best


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", default="2011-09-20", help="案例日期")
    parser.add_argument("--db", default=str(DB_PATH), help="数据库路径")
    args = parser.parse_args()
    date = dt.date.fromisoformat(args.date)

    REPORT_DIR.mkdir(exist_ok=True)
    cfg = yaml.safe_load((ROOT / "metrics.yml").read_text(encoding="utf-8"))

    con = duckdb.connect(args.db)               # 需要写权限：建两张归因维表
    attribution.build_dimension_marts(con)

    mart = core.load_mart(con)
    assignments, _ = core.resolve_entities(mart, cfg)
    entity_daily = core.build_entity_daily(mart, assignments, cfg)
    dims = {d: attribution.load_dim_long(con, d) for d in ("country", "cust_type", "product")}

    lines = [
        "# W2 · 维度归因演示", "",
        "- 方法：基线份额分解（期望 = 历史份额 × 实体滚动基线），保证 Σ贡献 = 总偏差",
        "- 份额窗口：同日星期几、回看 56 天；基线口径与监控内核一致",
        "", f"## 案例 1：{date} 大盘（已知真相：老客两笔大单）", "",
    ]
    case_lines, s1 = run_case(entity_daily, dims, cfg, "大盘（全部市场）", None, date)
    lines += case_lines

    # 客户级下钻：把"老客"落到具体客户
    cust = customer_drilldown(con, date)
    sku = sku_drilldown(con, date)
    lines += [
        "**客户下钻（英国站当日 Top 3 客户）**", "",
        "| 客户 ID | 首单日 | 当日营收 | 类型 |",
        "|---|---|---|---|",
    ]
    for row in cust.iter_rows(named=True):
        cid = row["customer_key"] if row["customer_key"] is not None else "（游客，无 ID）"
        fst = row["first_order_date"] if row["customer_key"] is not None else "—"
        typ = ("—" if row["customer_key"] is None else
               ("新客" if fst == date else "老客"))
        lines.append(f"| {cid} | {fst} | {money(row['rev'])} | {typ} |")
    lines += [
        "",
        "**商品下钻（英国站当日 Top 3 SKU，用于解释商品层的“其他”）**", "",
        "| SKU | 描述 | 当日营收 |",
        "|---|---|---|",
    ]
    for row in sku.iter_rows(named=True):
        lines.append(f"| {row['product_key']} | {row['descr']} | {money(row['rev'])} |")
    lines += [
        "",
        "> 商品层归因落在“其他”并不失败：它告诉你去哪一层继续下钻。"
        "大单商品往往不在高频 Top20 里，所以商品层之后必须跟一步 SKU 下钻。", "",
    ]

    lines += ["## 案例 2：英国站（单市场实体的两个维度）", ""]
    case_lines, s2 = run_case(entity_daily, dims, cfg, "英国站",
                              ["United Kingdom"], date)
    lines += case_lines

    # 案例 3：客单价量/率拆分
    split = attribution.ratio_split(entity_daily, "英国站", date, cfg)
    lines += [
        "## 案例 3：英国站客单价量/率拆分（比率指标）", "",
        f"客单价：实际 **{split['实际比率']:,.0f}**，基线 **{split['基线比率']:,.0f}**，"
        f"相对变化 **{split['相对变化']:+.0%}**",
        "",
        "| 分解项 | 对数效应 | 含义 |",
        "|---|---|---|",
        f"| 分子效应（营收） | {split['分子效应(log)']:+.3f} | 营收变化对客单价的推拉 |",
        f"| 分母效应（订单） | {split['分母效应(log)']:+.3f} | 订单变化对客单价的推拉（反向） |",
        f"| 合计 | {split['分子效应(log)'] + split['分母效应(log)']:+.3f} | "
        f"= ln(实际/基线) = {split['对数总变化']:+.3f} |",
        "",
        "> 读法：分子效应为正、分母效应为负 → 客单价上涨主要来自单笔更大（大单），"
        "而非订单减少。两者对应的运营动作完全相反。", "",
    ]

    # 案例 4：自动挑选的平静日
    calm, calm_rel = find_calm_date(entity_daily, cfg,
                                    dt.date(2011, 2, 1), dt.date(2011, 7, 31), {date})
    lines += [f"## 案例 4：对照日 {calm}（自动挑选，大盘 |偏差|={calm_rel:.1%}）", ""]
    case_lines, s4 = run_case(entity_daily, dims, cfg, "大盘（全部市场）", None, calm)
    lines += case_lines

    lines += [
        "## 加总性质校验汇总", "",
        "| 案例 | 维度 | |Σ贡献 − 总偏差| |",
        "|---|---|---|",
    ]
    for label, s in (("案例1", s1), ("案例2", s2), ("案例4", s4)):
        for k, v in s.items():
            if k.startswith("additive_"):
                lines.append(f"| {label} | {k.replace('additive_', '')} | {v:.2e} |")
    lines += [
        "",
        "> 误差在浮点精度内（<1e-9）即证明分解满足可加性——这是份额法相对"
        "「各维度各算基线再相减」的关键优势（中位数不可加，那样做 Σ贡献 ≠ 总偏差）。",
    ]

    con.close()
    (REPORT_DIR / "03_attribution_demo.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"✅ 产出：{REPORT_DIR / '03_attribution_demo.md'}")

    for s in (s1, s2, s4):
        print(f"  {s['entity']} {s['date']}: 实际 {money(s['actual'])} vs 基线 "
              f"{money(s['baseline'])}（{s['rel']:+.0%}）")
    print(f"  客单价拆分：相对变化 {split['相对变化']:+.0%}，"
          f"分子效应 {split['分子效应(log)']:+.3f} / 分母效应 {split['分母效应(log)']:+.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
