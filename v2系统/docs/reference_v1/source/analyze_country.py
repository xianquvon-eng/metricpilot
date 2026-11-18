"""W2 核心脚本：多实体 × 多指标的并发监控（策略监控视角）。

与 W1 的区别（面试讲点）：
    W1：单序列（英国站营收）+ 全期基线 -> 静态 demo
    W2：6 个监控实体 × 7 个指标 = 42 条序列并发监控；滚动基线（只看历史）；
        逐日截面 BH-FDR；P0/P1/P2 告警分级；产出"策略监控日报"样例。

产出：
    reports/02_alerts.csv            全部告警明细（可导入 Excel / BI）
    reports/02_monitoring_summary.md 监控覆盖 + 误报控制效果 + Top 告警
    reports/02_daily_digest.md       单日"策略监控日报"样例（含每条告警的排查方向）

用法：
    uv run analyze_country.py          # 用默认日期自动挑选日报日期
    uv run analyze_country.py --date 2011-11-10
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import duckdb
import polars as pl
import yaml

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT / "src"))

from metricpilot import core  # noqa: E402

DB_PATH = ROOT / "data" / "metricpilot.duckdb"
REPORT_DIR = ROOT / "reports"
WEEKDAY_NAMES = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"]


def fmt(x: float, metric: str) -> str:
    """按指标性质格式化数值（比率 vs 金额 vs 计数）。"""
    if x is None:
        return "—"
    if metric == "return_rate":
        return f"{x:.2%}"
    if metric in ("revenue", "revenue_gross", "avg_order_value"):
        return f"{x:,.0f}"
    return f"{x:,.0f}"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", help="指定日报日期（默认自动挑选 P0 最多的那天）")
    args = parser.parse_args()

    REPORT_DIR.mkdir(exist_ok=True)
    cfg = yaml.safe_load((ROOT / "metrics.yml").read_text(encoding="utf-8"))

    con = duckdb.connect(str(DB_PATH), read_only=True)
    mart = core.load_mart(con)
    con.close()

    # ---------- 1. 实体分层 ----------
    assignments, coverage = core.resolve_entities(mart, cfg)
    print("监控实体覆盖：")
    print("-" * 68)
    for row in coverage.iter_rows(named=True):
        print(f"  {row['entity']:<16} 国家数 {row['n_countries']:>2}  "
              f"营收占比 {row['revenue_share_pct']:>5.1f}%  "
              f"活跃日占比中位 {row['median_active_share_pct']:>4.1f}%")

    # ---------- 2. 聚合 + 长表 ----------
    daily = core.build_entity_daily(mart, assignments, cfg)
    long = core.to_long(daily)
    n_series = long["entity"].n_unique() * long["metric"].n_unique()
    print(f"\n监控序列：{long['entity'].n_unique()} 实体 × {long['metric'].n_unique()} 指标 "
          f"= {n_series} 条（{long['date_key'].n_unique()} 个交易日）")

    # ---------- 3. 滚动基线 + 稳健打分 + 截面 FDR ----------
    scored = core.add_rolling_baseline(long, cfg)
    scored = core.assign_alerts(scored, cfg)
    # 漂移检测（附加层，不改变既有分级；文献：BARO / 多实体 CPD 的 CUSUM 用法）
    scored = core.add_cusum(scored, cfg)
    drift = (scored.filter(pl.col("drift_flag"))
                   .select("date_key", "entity", "metric",
                           pl.col("z_robust").round(2).alias("z_robust"),
                           pl.col("cusum_pos").round(2).alias("cusum_pos"),
                           pl.col("cusum_neg").round(2).alias("cusum_neg"))
                   .sort(["date_key", "entity", "metric"]))
    drift.write_csv(REPORT_DIR / "02_drift_alerts.csv")

    scored_days = scored.filter(pl.col("z_robust").is_not_nan()).height
    eligible = scored.filter(pl.col("z_robust").is_not_nan())
    print(f"可打分序列日：{scored_days:,} / {scored.height:,}"
          f"（其余为预热期或无有效基线，如基线为 0）")

    # ---------- 4. 告警统计 ----------
    alerts = (
        scored.filter(pl.col("tier") != "")
              .select("date_key", "tier", "entity", "metric",
                      "direction", "is_bad_event", "value", "baseline",
                      "rel_delta", "z_robust", "p_value",
                      "raw_significant", "fdr_significant")
              .with_columns(pl.col("metric")
                              .replace({m.name: m.cn_name for m in core.METRIC_SPECS})
                              .alias("metric_cn"))
              .sort(["date_key", "tier", "z_robust"], descending=[False, False, True])
    )

    # 慢性告警标注（附加列；文献：Dynamic-X-Y 的告警抑制思路）
    ch = cfg["monitoring"].get("chronic", {}) or {}
    if ch.get("enabled", False):
        win = int(ch.get("window_days", 30))
        lim = int(ch.get("max_alerts", 6))
        import datetime as _dt
        flags, hist = [], {}
        for row in alerts.iter_rows(named=True):
            key = (row["entity"], row["metric"])
            d = row["date_key"]
            lst = hist.setdefault(key, [])
            cnt = sum(1 for x in lst if d - _dt.timedelta(days=win) <= x <= d)
            flags.append(cnt >= lim)
            lst.append(d)
        alerts = alerts.with_columns(pl.Series("chronic", flags))
    else:
        alerts = alerts.with_columns(pl.lit(False).alias("chronic"))

    counts = {t: alerts.filter(pl.col("tier") == t).height for t in ("P0", "P1", "P2")}
    n_days = alerts["date_key"].n_unique()

    # FDR 抑制效果：按日聚合原始显著数 vs FDR 后显著数
    per_date = (
        scored.filter(pl.col("p_value").is_not_nan())
              .group_by("date_key")
              .agg(
                  pl.col("raw_significant").sum().alias("raw"),
                  pl.col("fdr_significant").sum().alias("fdr"),
              )
    )
    raw_total, fdr_total = int(per_date["raw"].sum()), int(per_date["fdr"].sum())
    avg_raw = raw_total / per_date.height
    avg_fdr = fdr_total / per_date.height

    # 事件聚合（incident dedup）：同一日多条告警往往源于同一业务事件（一大单打穿 5 个指标），
    # 日报按"事件"呈现而不是按"指标告警"呈现 —— 与风控告警聚合的做法一致。
    incidents = (
        alerts.filter(pl.col("tier").is_in(["P0", "P1"]))
              .group_by("date_key")
              .agg(
                  pl.len().alias("n_alerts"),
                  pl.col("tier").min().alias("top_tier"),   # "P0" < "P1" 可按字符串比较
                  pl.col("metric_cn").unique().alias("metrics"),
                  pl.col("z_robust").abs().max().alias("max_abs_z"),
                  pl.col("rel_delta").abs().max().alias("max_rel"),
              )
              .sort("date_key")
    )
    n_incidents = incidents.height
    n_weeks = per_date.height / 7

    chronic_n = alerts.filter(pl.col("chronic")).height
    print(f"\n告警分级：P0 {counts['P0']} 条 · P1 {counts['P1']} 条 · P2 观察 {counts['P2']} 条")
    print(f"慢性告警（30 天内第 {ch.get('max_alerts', 6)} 次起）：{chronic_n} 条（附加标注，不改级别）")
    print(f"漂移告警（CUSUM 界 {cfg['monitoring'].get('drift', {}).get('h', 5)}）：{drift.height} 条"
          f"（附加检测 → reports/02_drift_alerts.csv）")
    print(f"事件聚合：{n_incidents} 个事件（平均每周 {n_incidents / n_weeks:.1f} 个待排查）")
    print(f"\n截面 FDR 效果（{per_date.height} 个监控日）：")
    print(f"  不校正原始显著：{raw_total} 条（平均 {avg_raw:.1f} 条/日）")
    print(f"  BH-FDR 校正后： {fdr_total} 条（平均 {avg_fdr:.1f} 条/日）")
    print(f"  → 每日期望抑制 {avg_raw - avg_fdr:.1f} 条假警报")

    # ---------- 5. 落盘：告警明细 ----------
    alerts.write_csv(REPORT_DIR / "02_alerts.csv")

    # ---------- 6. 监控摘要 ----------
    top = (
        alerts.filter(pl.col("tier").is_in(["P0", "P1"]))
              .sort(pl.col("z_robust").abs(), descending=True)
              .head(15)
    )
    lines = [
        "# W2 · 并发监控摘要（策略监控视角）", "",
        f"- 监控实体：{long['entity'].n_unique()} 个（大盘 / 核心市场 / 长尾并层）",
        f"- 监控指标：{long['metric'].n_unique()} 个；序列数 {n_series} 条",
        f"- 监控区间：{long['date_key'].min()} ~ {long['date_key'].max()}（排除 2011-12-09 截断日）",
        "- 基线：滚动日历匹配中位数（56 天回看 × 同星期 × ≥8 样本，无前视偏差）",
        "- 打分：稳健 Z = (实际 - 基线) / (1.4826 × MAD)",
        "", "## 实体覆盖", "",
        "| 实体 | 国家数 | 营收占比 | 活跃日占比中位 |",
        "|---|---|---|---|",
    ]
    for row in coverage.iter_rows(named=True):
        lines.append(f"| {row['entity']} | {row['n_countries']} | "
                     f"{row['revenue_share_pct']:.1f}% | {row['median_active_share_pct']:.1f}% |")
    lines += [
        "", "## 误报控制效果", "",
        "| 口径 | 合计 | 平均每日 |",
        "|---|---|---|",
        f"| 原始显著（α=0.05，不校正） | {raw_total} | {avg_raw:.1f} |",
        f"| BH-FDR 校正后 | {fdr_total} | {avg_fdr:.1f} |",
        f"| 分级后 P0（当日必查） | {counts['P0']} | {counts['P0']/max(n_days,1):.2f} |",
        f"| 分级后 P1（当日确认） | {counts['P1']} | {counts['P1']/max(n_days,1):.2f} |",
        f"| P2 观察名单（只记录） | {counts['P2']} | {counts['P2']/max(n_days,1):.2f} |",
        f"| 事件聚合后（同日 P0+P1 归并为一个事件） | {n_incidents} | {n_incidents/n_weeks:.2f}/周 |",
        "", "## Top 10 事件（按事件内最大 |Z| 排序）", "",
        "| 日期 | 最高级别 | 告警数 | 涉及指标 | 最大偏差 |",
        "|---|---|---|---|---|",
    ]
    for row in incidents.sort("max_abs_z", descending=True).head(10).iter_rows(named=True):
        mets = "、".join(row["metrics"][:3]) + ("…" if len(row["metrics"]) > 3 else "")
        lines.append(f"| {row['date_key']} | {row['top_tier']} | {row['n_alerts']} | "
                     f"{mets} | {row['max_rel']:+.1%} |")
    lines += [
        "", "## Top 15 告警（按 |Z| 排序）", "",
        "| 日期 | 级别 | 实体 | 指标 | 实际 | 基线 | 偏差 | 稳健Z |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in top.iter_rows(named=True):
        lines.append(
            f"| {row['date_key']} | {row['tier']} | {row['entity']} | {row['metric']} | "
            f"{fmt(row['value'], row['metric'])} | {fmt(row['baseline'], row['metric'])} | "
            f"{row['rel_delta']:+.1%} | {row['z_robust']:+.1f} |"
        )
    lines += [
        "", "> 注：P2 是“|Z|>3 但未通过 FDR”的观察名单——记录不等于告警，",
        "> 这正是把“统计显著”翻译成“业务上值得花时间”的那一层。",
    ]
    (REPORT_DIR / "02_monitoring_summary.md").write_text("\n".join(lines), encoding="utf-8")

    # ---------- 7. 策略监控日报样例 ----------
    if args.date:
        d = args.date
    else:
        p0_days = (
            alerts.filter(pl.col("tier") == "P0")
                  .group_by("date_key")
                  .agg(pl.len().alias("n"),
                       pl.col("rel_delta").abs().sum().alias("impact"))
                  .sort(["n", "impact"], descending=[True, True])
        )
        if p0_days.height:
            d = str(p0_days["date_key"][0])
        elif alerts.height:
            d = str(alerts["date_key"].max())
        else:
            print("（无任何告警，不生成日报样例）")
            return 0

    day = alerts.filter(pl.col("date_key").cast(pl.Utf8) == str(d))
    wd = daily.filter(pl.col("date_key").cast(pl.Utf8) == str(d))["day_of_week"][0]
    n_day_inc = incidents.filter(pl.col("date_key").cast(pl.Utf8) == str(d)).height
    digest = [
        "# 策略监控日报（样例）", "",
        f"**日期**：{d}（{WEEKDAY_NAMES[wd]}） ｜ **监控范围**：{long['entity'].n_unique()} 实体 × "
        f"{long['metric'].n_unique()} 指标 = {n_series} 条序列",
        f"**今日告警**：P0 {day.filter(pl.col('tier')=='P0').height} 条 · "
        f"P1 {day.filter(pl.col('tier')=='P1').height} 条 · "
        f"观察 {day.filter(pl.col('tier')=='P2').height} 条",
        f"**事件**：{n_day_inc} 个（同日多指标同源告警已按事件归并，按事件处理）", "",
        "> 数据完整性：2011-12-09 采集截断日已剔除（T+1 跑批未完成同款陷阱）；",
        "> 周六非营业日与公共假日不参与检测。", "",
    ]
    if day.height == 0:
        digest.append("**结论**：今日无告警，监控健康。")
    else:
        digest += [
            "| 级别 | 实体 | 指标 | 实际 | 基线 | 偏差 | 稳健Z | 性质 | 排查方向 |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for row in day.sort(["tier", "z_robust"], descending=[False, True]).iter_rows(named=True):
            nature = "偏坏" if row["is_bad_event"] else "偏好"
            digest.append(
                f"| {row['tier']} | {row['entity']} | {row['metric_cn']} | "
                f"{fmt(row['value'], row['metric'])} | {fmt(row['baseline'], row['metric'])} | "
                f"{row['rel_delta']:+.1%} | {row['z_robust']:+.1f} | {nature} | "
                f"{core.PLAYBOOK.get(row['metric'], '——')} |"
            )
        digest += [
            "", "## 处理建议", "",
            "- P0：当日人工核查，核查结论回填；若确认为业务事件，转入归因流程（W3 自动归因）",
            "- P1：当日确认，可顺延至下一工作日",
            "- 观察：只进入观察名单，无特殊事件不处理（防止告警疲劳）",
        ]
    (REPORT_DIR / "02_daily_digest.md").write_text("\n".join(digest), encoding="utf-8")

    print(f"\n✅ 产出：")
    print(f"   {REPORT_DIR/'02_alerts.csv'}（{alerts.height} 条告警）")
    print(f"   {REPORT_DIR/'02_monitoring_summary.md'}")
    print(f"   {REPORT_DIR/'02_daily_digest.md'}（日报日期 {d}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
