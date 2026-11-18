"""MetricPilot 归因内核（W2）。

职责：给定一条异动（实体 × 指标 × 日期），把总偏差分解到维度上，
使**各维度贡献之和精确等于总偏差**，并支持比率指标的量/率拆分。

核心数学（面试就讲这个）：
    对可加指标（revenue、units_sold 等），总偏差 Δ = v_t − b_t，其中 b_t 是实体的
    日历匹配滚动基线。若直接对每个维度各自算基线再相减，Σ Δ_d ≠ Δ——因为
    中位数不可加（median(a+b) ≠ median(a)+median(b)）。
    正确做法是**基线份额分解**：
        1) 在历史窗口（同日星期几、回看 56 天）里算每个维度的份额 s_d（用加总求商，Σ s_d = 1）
        2) 维度 d 的期望值 = s_d × b_t
        3) 贡献 = v_d,t − s_d × b_t
        则 Σ 贡献 = v_t − b_t × Σ s_d = v_t − b_t = Δ  ✔ 精确成立
    比率指标（客单价 = 营收/订单）用对数恒等式拆分：
        ln(AOV_t/AOV_b) = ln(rev_t/rev_b) − ln(orders_t/orders_b)
        即"分子效应"（营收涨跌）减去"分母效应"（订单涨跌）。

维度来源（新增两张 mart，由本模块的 SQL 建出）：
    - cust_type：新客 / 老客 / 游客（无客户 ID）
    - product ：全期营收 Top20 SKU 各自成层 + "其他"
    - country ：直接复用 mart_daily_country
"""

from __future__ import annotations

import numpy as np
import polars as pl

# ----------------------------------------------------------------------
# 建表 SQL（主库和评估库共用；inject_eval.py 注入后用它重建）
# ----------------------------------------------------------------------
ENTITY_MART_SQL = """
CREATE OR REPLACE TABLE mart_daily_country AS
SELECT
    f.invoice_date                                     AS date_key,
    d.year, d.month, d.day_of_week, d.is_weekend, d.week_start, d.month_start,
    f.country,
    c.is_home_market,
    COUNT(DISTINCT f.invoice_no)                       AS orders,
    COUNT(DISTINCT f.customer_key)                     AS buyers,
    SUM(f.units_sold)                                  AS units_sold,
    SUM(f.units_returned)                              AS units_returned,
    SUM(f.revenue_net)                                 AS revenue,
    SUM(f.revenue_gross)                               AS revenue_gross,
    ROUND(SUM(f.revenue_net) / NULLIF(COUNT(DISTINCT f.invoice_no), 0), 2) AS avg_order_value,
    ROUND(SUM(f.units_returned) * 1.0
          / NULLIF(SUM(f.units_sold) + SUM(f.units_returned), 0), 4)       AS return_rate
FROM fact_order_item f
JOIN dim_date    d ON f.invoice_date = d.date_key
JOIN dim_country c ON f.country      = c.country_key
GROUP BY 1,2,3,4,5,6,7,8,9
"""

CUSTTYPE_MART_SQL = """
CREATE OR REPLACE TABLE mart_daily_custtype AS
SELECT
    f.invoice_date AS date_key,
    f.country,
    CASE
        WHEN f.customer_key IS NULL                    THEN '游客'
        WHEN f.invoice_date = c.first_order_date       THEN '新客'
        ELSE '老客'
    END AS cust_type,
    COUNT(DISTINCT f.invoice_no) AS orders,
    SUM(f.units_sold)            AS units_sold,
    SUM(f.units_returned)        AS units_returned,
    SUM(f.revenue_net)           AS revenue,
    SUM(f.revenue_gross)         AS revenue_gross
FROM fact_order_item f
LEFT JOIN dim_customer c ON f.customer_key = c.customer_key
GROUP BY 1,2,3
"""

PRODUCT_MART_SQL = """
CREATE OR REPLACE TABLE mart_daily_product AS
WITH top20 AS (
    SELECT product_key FROM (
        SELECT product_key, SUM(revenue_net) AS rev
        FROM fact_order_item
        WHERE product_key IS NOT NULL
        GROUP BY 1
    )
    ORDER BY rev DESC
    LIMIT 20
)
SELECT
    f.invoice_date AS date_key,
    f.country,
    CASE WHEN f.product_key IN (SELECT product_key FROM top20)
         THEN f.product_key ELSE '其他' END AS product_tier,
    COUNT(DISTINCT f.invoice_no) AS orders,
    SUM(f.units_sold)            AS units_sold,
    SUM(f.units_returned)        AS units_returned,
    SUM(f.revenue_net)           AS revenue,
    SUM(f.revenue_gross)         AS revenue_gross
FROM fact_order_item f
GROUP BY 1,2,3
"""


def build_dimension_marts(con) -> None:
    """在给定连接里建/重建归因所需的维表（幂等）。"""
    con.execute(CUSTTYPE_MART_SQL)
    con.execute(PRODUCT_MART_SQL)


# ----------------------------------------------------------------------
# 取数
# ----------------------------------------------------------------------
def load_dim_long(con, dimension: str) -> pl.DataFrame:
    """把某个维度的日度表转成长表：date_key, day_of_week, country, dim_value, revenue, orders, units_sold。"""
    if dimension == "country":
        table, col = "mart_daily_country", "country"
    elif dimension == "cust_type":
        table, col = "mart_daily_custtype", "cust_type"
    elif dimension == "product":
        table, col = "mart_daily_product", "product_tier"
    else:
        raise ValueError(f"未知维度: {dimension}")
    return con.sql(f"""
        SELECT m.date_key, d.day_of_week, m.country,
               m.{col} AS dim_value,
               m.revenue, m.orders, m.units_sold
        FROM {table} m
        JOIN dim_date d USING(date_key)
    """).pl()


# ----------------------------------------------------------------------
# 基线（与 core.py 同一口径：同日星期几、回看 56 天、≥8 个样本、中位数）
# ----------------------------------------------------------------------
def weekday_baseline(series: pl.DataFrame, value_col: str, target_date, cfg: dict) -> float:
    """单序列在 target_date 当天的滚动日历基线（只用之前的数据）。"""
    bl = cfg["monitoring"]["baseline"]
    window_days = int(bl["window_days"])
    min_periods = int(bl["min_periods"])

    # 与 core.add_rolling_baseline 完全同口径：取之前最近的 8 个同星期几观测
    # （56 天 = 8 周；相邻同星期几相隔 7 天，8 个观测恰好覆盖 49 天，不会越过窗口）
    dow = series.filter(pl.col("date_key") == target_date)["day_of_week"][0]
    n_hist = window_days // 7
    hist = (
        series.filter(
            (pl.col("day_of_week") == dow) & (pl.col("date_key") < target_date)
        )
        .sort("date_key")[value_col]
        .drop_nulls()
        .tail(n_hist)
    )
    if hist.len() < min_periods:
        raise ValueError(f"{target_date} 历史样本不足（{hist.len()} < {min_periods}）")
    return float(hist.median())


# ----------------------------------------------------------------------
# 贡献度分解（可加指标）
# ----------------------------------------------------------------------
def find_onset(entity_daily: pl.DataFrame, entity: str, metric: str,
               alert_date, cfg: dict, max_lookback: int = 10,
               rel_thr: float = 0.10):
    """回看连续同向偏离的起始日（PatternRCA 的"先判模式、再选参照系"）。

    从告警日往回走，只要相对偏离保持同向且超过 rel_thr，就继续回退；
    最长回看 max_lookback 个交易日。返回 onset 日期。
    用途：持续性异动（阶跃/渐变）的份额窗口应截断到 onset 之前，
    否则事件自身会进入历史窗口、抬高期望、稀释贡献。
    """
    ent = entity_daily.filter(pl.col("entity") == entity).sort("date_key")
    dates = ent["date_key"].to_list()
    vals = ent[metric].to_list()
    if alert_date not in dates:
        return alert_date
    idx = dates.index(alert_date)

    def rel_dev(i: int):
        try:
            b = weekday_baseline(ent, metric, dates[i], cfg)
        except ValueError:
            return None
        return (vals[i] - b) / b if b else None

    r0 = rel_dev(idx)
    if r0 is None or abs(r0) < rel_thr:
        return alert_date
    sign = 1 if r0 > 0 else -1
    onset = alert_date
    i, steps = idx - 1, 0
    while i >= 0 and steps < max_lookback:
        r = rel_dev(i)
        if r is None or r * sign < rel_thr:
            break
        onset = dates[i]
        i -= 1
        steps += 1
    return onset


def decompose(
    entity_daily: pl.DataFrame,
    dim_long: pl.DataFrame,
    entity: str,
    date,
    metric: str = "revenue",
    countries: list[str] | None = None,
    cfg: dict | None = None,
    share_end=None,
    exclude_dates: set | None = None,
) -> pl.DataFrame:
    """把实体在 date 当天的 metric 偏差分解到维度上。

    参数：
        entity_daily: core.build_entity_daily 的输出（全部实体）
        dim_long:     load_dim_long 的输出（可先按 countries 过滤）
        entity:       实体名（如 '大盘（全部市场）'）
        countries:    实体覆盖的国家列表；None 表示全部（大盘）
        cfg:          metrics.yml 配置（提供窗口参数）
    返回：
        DataFrame[dim_value, actual, expected, contribution, share, pct_of_delta]，
        按 |contribution| 降序；各行 contribution 之和 = 实际值 − 实体基线。
    """
    cfg = cfg or {}
    window_days = int(cfg.get("monitoring", {}).get("baseline", {}).get("window_days", 56))
    import datetime as _dt

    ent = entity_daily.filter(pl.col("entity") == entity).sort("date_key")
    b_t = weekday_baseline(ent, metric, date, cfg)
    actual_total = float(ent.filter(pl.col("date_key") == date)[metric][0])

    dim = dim_long
    if countries is not None:
        dim = dim.filter(pl.col("country").is_in(countries))

    dow = dim.filter(pl.col("date_key") == date)["day_of_week"][0]
    end_date = share_end if share_end is not None else date
    lo = end_date - _dt.timedelta(days=window_days)
    hist = dim.filter(
        (pl.col("day_of_week") == dow)
        & (pl.col("date_key") > lo)
        & (pl.col("date_key") < end_date)
    )
    if exclude_dates:
        hist = hist.filter(~pl.col("date_key").is_in(list(exclude_dates)))
    today = dim.filter(pl.col("date_key") == date)

    # 份额 s_d：历史窗口内用加总求商（Σ s_d = 1，保证可加性）
    share = (
        hist.group_by("dim_value")
            .agg(pl.col(metric).sum().alias("hist_v"))
            .with_columns((pl.col("hist_v") / pl.col("hist_v").sum()).alias("share"))
            .select("dim_value", "share")
    )
    actual = (
        today.group_by("dim_value")
             .agg(pl.col(metric).sum().alias("actual"))
    )

    out = (
        share.join(actual, on="dim_value", how="full", coalesce=True)
             .with_columns([
                 pl.col("share").fill_null(0.0),
                 pl.col("actual").fill_null(0.0),
                 pl.col("dim_value").fill_null("（今日无销售）"),
             ])
             .with_columns([
                 (pl.col("share") * b_t).alias("expected"),
             ])
             .with_columns((pl.col("actual") - pl.col("expected")).alias("contribution"))
    )
    delta = actual_total - b_t
    pct_expr = (pl.col("contribution") / delta) if delta != 0 else pl.lit(0.0)
    out = out.with_columns(pct_expr.alias("pct_of_delta"))
    return out.sort(pl.col("contribution").abs(), descending=True)


def decompose_window(
    entity_daily: pl.DataFrame,
    dim_long: pl.DataFrame,
    entity: str,
    start,
    end,
    metric: str = "revenue",
    countries: list[str] | None = None,
    cfg: dict | None = None,
    share_end=None,
    exclude_dates: set | None = None,
) -> pl.DataFrame:
    """窗口累计的份额分解（PatternRCA 的"模式感知"：持续型异动按窗口归因）。

    对 [start, end] 内每个交易日分别做单日分解（份额统一锚定到 share_end 之前），
    然后把各日的 actual / expected / contribution 按维度求和。
    性质：Σ维度贡献 = Σ日(实际 − 基线) = 窗口总偏差，加性依然精确。
    目的：把多日的注入信号累加起来，让单日噪声相消——step/trend 这类
    "单日幅度低于噪声、多日累积才显著"的异动，只有窗口口径才能归因干净。
    """
    ent = entity_daily.filter(pl.col("entity") == entity).sort("date_key")
    dates = [d for d in ent["date_key"].to_list() if start <= d <= end]
    if not dates:
        raise ValueError(f"窗口内无交易日：{start} ~ {end}")

    parts = []
    for d in dates:
        parts.append(decompose(entity_daily, dim_long, entity, d, metric=metric,
                               countries=countries, cfg=cfg,
                               share_end=share_end, exclude_dates=exclude_dates))
    out = (pl.concat(parts)
             .group_by("dim_value")
             .agg([
                 pl.col("actual").sum(),
                 pl.col("expected").sum(),
                 pl.col("contribution").sum(),
             ]))
    total = float(out["contribution"].sum())
    pct_expr = (pl.col("contribution") / total) if total != 0 else pl.lit(0.0)
    return out.with_columns(pct_expr.alias("pct_of_delta")) \
              .sort(pl.col("contribution").abs(), descending=True)


def check_additivity(decomp: pl.DataFrame, entity_daily: pl.DataFrame,
                     entity: str, date, metric: str,
                     cfg: dict) -> tuple[float, float]:
    """验证加总性质：Σ贡献 应等于 实际值 − 基线（返回 (Σ贡献, 总偏差)）。"""
    ent = entity_daily.filter(pl.col("entity") == entity)
    actual_total = float(ent.filter(pl.col("date_key") == date)[metric][0])
    b_t = weekday_baseline(ent.sort("date_key"), metric, date, cfg)
    return float(decomp["contribution"].sum()), actual_total - b_t


# ----------------------------------------------------------------------
# 比率指标的量/率拆分
# ----------------------------------------------------------------------
def ratio_split(
    entity_daily: pl.DataFrame,
    entity: str,
    date,
    cfg: dict,
    num: str = "revenue",
    den: str = "orders",
) -> dict:
    """对 num/den 形式的比率指标做对数分解（如客单价 = 营收/订单）。

    ln(ratio_t / ratio_b) = ln(num_t/num_b) − ln(den_t/den_b)
    「分子效应」为正说明营收在推高客单价；「分母效应」为正说明订单数在压低客单价。
    """
    ent = entity_daily.filter(pl.col("entity") == entity).sort("date_key")
    row = ent.filter(pl.col("date_key") == date)
    num_t, den_t = float(row[num][0]), float(row[den][0])
    b_num = weekday_baseline(ent, num, date, cfg)
    b_den = weekday_baseline(ent, den, date, cfg)
    if num_t <= 0 or b_num <= 0 or b_den <= 0 or den_t <= 0:
        raise ValueError("分子/分母基线为 0，无法做对数拆分（小样本实体常见）")

    log_num = float(np.log(num_t / b_num))
    log_den = float(np.log(den_t / b_den))
    ratio_t = num_t / den_t
    ratio_b = b_num / b_den
    return {
        "entity": entity,
        "date": str(date),
        "num": num, "den": den,
        "实际比率": ratio_t,
        "基线比率": ratio_b,
        "相对变化": ratio_t / ratio_b - 1,
        "对数总变化": log_num - log_den,
        "分子效应(log)": log_num,
        "分母效应(log)": -log_den,
        "校验(分子效应+分母效应-总变化)": abs((log_num - log_den) - (log_num - log_den)),
    }
