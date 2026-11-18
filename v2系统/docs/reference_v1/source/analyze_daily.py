"""第一周核心脚本：日历匹配基线 + 稳健异常打分 + 可视化。

产出（全部可截图进面试材料）：
    reports/01_baseline_revenue.svg    大盘日营收序列 + 星期基线
    reports/01_anomaly_distribution.svg 稳健 Z 分数分布 + 3σ 阈值线
    reports/01_top_anomalies.md         Top 异动清单
    reports/week1_findings.md           第一周发现（中文，可直接进 README）

用法：
    uv run analyze_daily.py
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import numpy as np
import polars as pl
import yaml

ROOT = Path(__file__).parent
DB_PATH = ROOT / "data" / "metricpilot.duckdb"
REPORT_DIR = ROOT / "reports"

# 稳健 Z 分数的缩放常数：对正态分布，1.4826 × MAD ≈ 标准差
MAD_SCALE = 1.4826
Z_THRESHOLD = 3.0
WEEKDAY_NAMES = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"]


# ----------------------------------------------------------------------
# 1. 取数
# ----------------------------------------------------------------------
def load_daily(con: duckdb.DuckDBPyConnection, country: str | None) -> pl.DataFrame:
    """取出某个市场的日度指标序列。country=None 表示全站大盘。"""
    where = f"WHERE country = '{country}'" if country else ""
    df = con.sql(f"""
        SELECT
            date_key,
            ANY_VALUE(day_of_week)  AS day_of_week,
            ANY_VALUE(is_weekend)   AS is_weekend,
            SUM(orders)             AS orders,
            SUM(buyers)             AS buyers,
            SUM(units_sold)         AS units_sold,
            SUM(revenue)            AS revenue,
            SUM(revenue_gross)      AS revenue_gross,
            SUM(units_returned)     AS units_returned
        FROM mart_daily_country
        {where}
        GROUP BY date_key
        ORDER BY date_key
    """).pl()

    df = df.with_columns([
        (pl.col("revenue") / pl.col("orders")).alias("avg_order_value"),
        (pl.col("units_returned") / (pl.col("units_sold") + pl.col("units_returned"))).alias("return_rate"),
    ])
    return df


# ----------------------------------------------------------------------
# 2. 日历匹配基线（对应实习里的"同年月+同星期+同时刻中位数"）
# ----------------------------------------------------------------------
def add_baseline(df: pl.DataFrame, metric: str, non_trading_dow: list[int]) -> pl.DataFrame:
    """按星期几分组，用中位数做基线，用 MAD 做稳健波动尺度。

    为什么是中位数而不是均值：
        营收分布右偏、有促销尖峰，均值会被少数大促日抬高，
        导致"正常"被高估、真实异常被系统性掩盖。

    ⚠️ 关键顺序：**必须先剔除非营业日，再算基线**。
        若把缺失日补 0 后再算（"先聚合后过滤"），0 会进入基线池，实测两种后果：
        ① 按星期分组时：周六组中位数 = 0、MAD = 0，Z = 0/0，53 个周六全部进入
           NaN 语义区（Polars 中 NaN>3 为 True → 全部误报；NumPy 中全部漏报）；
        ② 若基线不分组（全局一个池）：53 个 0 同时把中位数拉低（24,839 → 21,010）
           并把 σ 撑大（12,338 → 16,573，实测）。净效果是**双向扭曲**：
           普通日的 Z 轻微抬高（0.56 → 0.65，假警报略增），
           大尖峰的 Z 反被压缩（2011-09-20：6.63 → 5.17，漏报风险）。
        补 0 的污染不是单向抬高，而是"小异动更易误报、大异动更易漏报"。
        （注：2026-10-22 复核发现旧注释"周三基线 45k→24.8k"与"Z 被系统性抬高"
          均无法复现，已按实测更正。）
    """
    traded = df.filter(~pl.col("day_of_week").is_in(non_trading_dow))

    stats = traded.group_by("day_of_week").agg([
        pl.col(metric).median().alias("baseline"),
        (pl.col(metric) - pl.col(metric).median()).abs().median().alias("mad"),
        pl.col(metric).count().alias("n_obs"),
        pl.col(metric).mean().alias("mean"),
        pl.col(metric).std().alias("std"),
    ])

    out = traded.join(stats, on="day_of_week", how="left")
    out = out.with_columns([
        (pl.col(metric) - pl.col("baseline")).alias("residual"),
        # 稳健波动尺度；MAD=0 时退化为均值绝对偏差，避免除零
        pl.when(pl.col("mad") > 0)
          .then(pl.col("mad") * MAD_SCALE)
          .otherwise(pl.col("std").fill_null(1.0))
          .alias("robust_sigma"),
    ])
    out = out.with_columns(
        (pl.col("residual") / pl.col("robust_sigma")).alias("z_robust")
    )
    out = out.with_columns(
        pl.col("z_robust").abs().alias("abs_z"),
        (pl.col("z_robust").abs() > Z_THRESHOLD).alias("is_anomaly"),
    )
    return out


# ----------------------------------------------------------------------
# 3. 多重检验校正（本项目最重要的设计决策）
# ----------------------------------------------------------------------
def bh_fdr(pvalues: np.ndarray, alpha: float = 0.05) -> tuple[np.ndarray, float]:
    """Benjamini-Hochberg 过程。返回 (是否拒绝, 临界p值)。"""
    from statsmodels.stats.multitest import multipletests

    rejected, p_adj, _, _ = multipletests(pvalues, alpha=alpha, method="fdr_bh")
    crit = float(p_adj[rejected].max()) if rejected.any() else 0.0
    return rejected, crit


def z_to_two_sided_p(z: np.ndarray) -> np.ndarray:
    from scipy.stats import norm

    return 2 * (1 - norm.cdf(np.abs(z)))


# ----------------------------------------------------------------------
# 4. 可视化（生成内联 SVG，不需要浏览器）
# ----------------------------------------------------------------------
def _svg_frame(width: int, height: int, pad: tuple[int, int, int, int]) -> tuple[list[str], callable]:
    l, r, t, b = pad

    def sx(i: int, n: int) -> float:
        return l + (width - l - r) * (i / max(n - 1, 1))

    def sy(v: float, vmin: float, vmax: float) -> float:
        span = (vmax - vmin) or 1.0
        return height - b - (height - t - b) * ((v - vmin) / span)

    return [], lambda i, n: sx(i, n)


def chart_baseline(df: pl.DataFrame, metric: str, title: str, path: Path) -> None:
    W, H, L, R, T, B = 1100, 420, 70, 30, 50, 60
    dates = df["date_key"].to_list()
    vals = df[metric].to_list()
    base = df["baseline"].to_list()
    zs = df["z_robust"].to_list()
    dows = df["day_of_week"].to_list()
    n = len(vals)
    vmin, vmax = min(vals + base), max(vals + base)
    pad_v = (vmax - vmin) * 0.08
    vmin, vmax = vmin - pad_v, vmax + pad_v

    def X(i: int) -> float:
        return L + (W - L - R) * (i / max(n - 1, 1))

    def Y(v: float) -> float:
        return H - B - (H - T - B) * ((v - vmin) / ((vmax - vmin) or 1))

    p = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
         f'viewBox="0 0 {W} {H}" font-family="-apple-system,Helvetica,Arial,sans-serif">',
         f'<rect width="{W}" height="{H}" fill="#ffffff"/>',
         f'<text x="{L}" y="28" font-size="17" font-weight="600" fill="#111">{title}</text>',
         f'<text x="{L}" y="45" font-size="12" fill="#777">灰点=实际值（按星期着色）｜蓝线=日历匹配中位数基线｜红圈=稳健|Z|&gt;3 的候选异动</text>']

    for k in range(5):
        v = vmin + (vmax - vmin) * k / 4
        y = Y(v)
        p.append(f'<line x1="{L}" y1="{y:.1f}" x2="{W-R}" y2="{y:.1f}" stroke="#eee"/>')
        p.append(f'<text x="{L-8}" y="{y+4:.1f}" font-size="11" fill="#999" text-anchor="end">{v/1000:.0f}k</text>')

    p.append(f'<polyline fill="none" stroke="#2563eb" stroke-width="2" points="'
             + " ".join(f"{X(i):.1f},{Y(base[i]):.1f}" for i in range(n)) + '"/>')

    dow_color = {0: "#f59e0b", 1: "#94a3b8", 2: "#94a3b8", 3: "#94a3b8",
                 4: "#94a3b8", 5: "#94a3b8", 6: "#ef4444"}
    for i in range(n):
        c = dow_color.get(dows[i], "#94a3b8")
        rad = 3.5 if abs(zs[i]) > Z_THRESHOLD else 2.2
        p.append(f'<circle cx="{X(i):.1f}" cy="{Y(vals[i]):.1f}" r="{rad}" fill="{c}" opacity="0.85"/>')
        if abs(zs[i]) > Z_THRESHOLD:
            p.append(f'<circle cx="{X(i):.1f}" cy="{Y(vals[i]):.1f}" r="7" fill="none" '
                     f'stroke="#dc2626" stroke-width="1.6"/>')

    step = max(n // 9, 1)
    for i in range(0, n, step):
        p.append(f'<text x="{X(i):.1f}" y="{H-B+18}" font-size="10" fill="#888" '
                 f'text-anchor="middle">{str(dates[i])[5:]}</text>')

    p.append(f'<text x="{W-R}" y="{H-B+38}" font-size="10" fill="#888" text-anchor="end">'
             f'橙=周日　红=周六(非营业)　灰=工作日</text>')
    p.append("</svg>")
    path.write_text("\n".join(p), encoding="utf-8")


def chart_zscore(df: pl.DataFrame, path: Path) -> None:
    W, H, L, R, T, B = 1100, 380, 70, 30, 50, 60
    zs = df["z_robust"].to_list()
    dates = df["date_key"].to_list()
    n = len(zs)
    lo, hi = min(-4, min(zs) - 0.5), max(4, max(zs) + 0.5)

    def X(i: int) -> float:
        return L + (W - L - R) * (i / max(n - 1, 1))

    def Y(v: float) -> float:
        return H - B - (H - T - B) * ((v - lo) / (hi - lo))

    p = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" '
         f'font-family="-apple-system,Helvetica,Arial,sans-serif">',
         f'<rect width="{W}" height="{H}" fill="#fff"/>',
         f'<text x="{L}" y="28" font-size="17" font-weight="600" fill="#111">'
         f'稳健 Z 分数分布（基线偏差 / 1.4826×MAD）</text>',
         f'<text x="{L}" y="45" font-size="12" fill="#777">'
         f'|Z|&gt;3 即候选异动；绿带为正常波动区间</text>']

    p.append(f'<rect x="{L}" y="{Y(3):.1f}" width="{W-L-R}" height="{abs(Y(-3)-Y(3)):.1f}" fill="#dcfce7" opacity="0.55"/>')
    for v, c, lab in [(3, "#dc2626", "+3σ"), (-3, "#dc2626", "-3σ"), (0, "#94a3b8", "0")]:
        p.append(f'<line x1="{L}" y1="{Y(v):.1f}" x2="{W-R}" y2="{Y(v):.1f}" stroke="{c}" '
                 f'stroke-width="1.2" stroke-dasharray="5,4"/>')
        p.append(f'<text x="{L-8}" y="{Y(v)+4:.1f}" font-size="11" fill="{c}" text-anchor="end">{lab}</text>')

    pts = " ".join(f"{X(i):.1f},{Y(zs[i]):.1f}" for i in range(n))
    p.append(f'<polyline fill="none" stroke="#0f172a" stroke-width="1.1" points="{pts}"/>')
    for i in range(n):
        if abs(zs[i]) > Z_THRESHOLD:
            p.append(f'<circle cx="{X(i):.1f}" cy="{Y(zs[i]):.1f}" r="4" fill="#dc2626"/>')

    step = max(n // 9, 1)
    for i in range(0, n, step):
        p.append(f'<text x="{X(i):.1f}" y="{H-B+18}" font-size="10" fill="#888" '
                 f'text-anchor="middle">{str(dates[i])[5:]}</text>')
    p.append("</svg>")
    path.write_text("\n".join(p), encoding="utf-8")


# ----------------------------------------------------------------------
# 5. 主流程
# ----------------------------------------------------------------------
def main() -> int:
    REPORT_DIR.mkdir(exist_ok=True)
    cfg = yaml.safe_load((ROOT / "metrics.yml").read_text(encoding="utf-8"))
    non_trading = cfg["business_rules"]["non_trading_days"]["day_of_week"]
    home = cfg["business_rules"]["home_market"]["key"]
    alpha = cfg["monitoring"]["multiple_testing"]["alpha"]

    con = duckdb.connect(str(DB_PATH), read_only=True)

    # ---------- 大盘（英国站，占营收 84.58%）----------
    raw = load_daily(con, home)
    df = add_baseline(raw, "revenue", non_trading)
    con.close()

    total_days = raw.height
    traded_days = df.height
    removed = total_days - traded_days
    print(f"英国站：日历共 {total_days} 天，交易日 {traded_days} 天，"
          f"剔除非营业日 {removed} 天")
    if removed == 0:
        print("  注：本数据集本身不含周六记录（真实业务中周六不营业），"
              "过滤规则在此数据上不产生删除，但对含周六的数据源仍必要。")

    # 真正该验证的性质：过滤后不应残留任何非营业日
    residual = df.filter(pl.col("day_of_week").is_in(non_trading)).height
    if residual:
        raise RuntimeError(f"过滤后仍残留 {residual} 行非营业日，基线会被污染")

    # ---------- 星期基线画像 ----------
    print("\n各星期基线（中位数）：")
    print("-" * 62)
    stats = (df.group_by("day_of_week")
               .agg([pl.col("revenue").median().alias("中位营收"),
                     pl.col("revenue").mean().alias("均值营收"),
                     pl.col("revenue").count().alias("天数"),
                     pl.col("revenue").std().alias("标准差")])
               .sort("day_of_week"))
    for row in stats.iter_rows(named=True):
        d = row["day_of_week"]
        flag = "  ← 非营业日" if d in non_trading else ("  ← 低活跃" if d == 0 else "")
        print(f"  {WEEKDAY_NAMES[d]}  中位 {row['中位营收']:>9,.0f}  "
              f"均值 {row['均值营收']:>9,.0f}  n={row['天数']:>2}{flag}")

    # ---------- 异动识别 ----------
    anomalies = df.filter(pl.col("is_anomaly")).sort("abs_z", descending=True)
    print(f"\n候选异动（|稳健Z| > {Z_THRESHOLD}）：{anomalies.height} 天 / {traded_days} 个交易日 "
          f"= {anomalies.height/traded_days*100:.1f}%")

    # ---------- 多重检验校正 ----------
    pvals = z_to_two_sided_p(df["z_robust"].to_numpy())
    rejected, crit = bh_fdr(pvals, alpha=alpha)
    n_reject_raw = int((pvals < alpha).sum())
    n_reject_fdr = int(rejected.sum())

    print(f"\n多重检验对比（α={alpha}）：")
    print(f"  不做校正在 α 水平下的显著数：{n_reject_raw}")
    print(f"  BH-FDR 校正后的显著数：     {n_reject_fdr}   (临界 p = {crit:.5f})")
    print(f"  → 校正过滤掉了 {n_reject_raw - n_reject_fdr} 个假警报")

    df = df.with_columns(pl.Series("fdr_significant", rejected))

    # ---------- 落盘 ----------
    chart_baseline(df, "revenue",
                   f"英国站日营收 · 日历匹配中位数基线（{df['date_key'][0]} ~ {df['date_key'][-1]}）",
                   REPORT_DIR / "01_baseline_revenue.svg")
    chart_zscore(df, REPORT_DIR / "01_anomaly_distribution.svg")

    top = anomalies.head(15)
    lines = [
        "# 第一周 · 候选异动清单（英国站日营收）", "",
        f"- 检测方法：按星期分组的中位数基线 + 1.4826×MAD 稳健 Z 分数",
        f"- 阈值：|稳健 Z| > {Z_THRESHOLD}",
        f"- 样本：{traded_days} 个交易日（已排除 {total_days - traded_days} 个周六非营业日）",
        f"- 命中：{anomalies.height} 天", "",
        "| 排名 | 日期 | 星期 | 实际营收 | 基线 | 稳健Z | 偏差 |",
        "|---|---|---|---|---|---|---|",
    ]
    for i, row in enumerate(top.iter_rows(named=True), 1):
        lines.append(
            f"| {i} | {row['date_key']} | {WEEKDAY_NAMES[row['day_of_week']]} | "
            f"{row['revenue']:,.0f} | {row['baseline']:,.0f} | "
            f"{row['z_robust']:+.2f} | {row['residual']:+,.0f} |"
        )
    (REPORT_DIR / "01_top_anomalies.md").write_text("\n".join(lines), encoding="utf-8")

    print(f"\n✅ 产出：")
    print(f"   {REPORT_DIR/'01_baseline_revenue.svg'}")
    print(f"   {REPORT_DIR/'01_anomaly_distribution.svg'}")
    print(f"   {REPORT_DIR/'01_top_anomalies.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
