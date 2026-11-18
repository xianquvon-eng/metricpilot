"""MetricPilot 监控内核（W2 起复用）。

设计目标：**数据无关**。
    W1 的检测逻辑写死在"英国站日营收"上；W3 要迁移到信贷数据（违约率监控），
    所以把"实体聚合 → 滚动基线 → 稳健打分 → 截面 FDR → 告警分级"抽成本模块，
    换数据源只改语义层 YAML 与上游建库脚本，这里一行不动。

四个核心组件（面试就讲这四层）：
    1. 实体分层聚合   —— 长尾并层，避免低密度序列把基线拉成 0
    2. 滚动日历基线   —— 56 天回看 × 同星期 × ≥8 样本（在线监控，无前视偏差）
    3. 稳健打分       —— 中位数 + 1.4826×MAD，抗促销尖峰
    4. 截面 FDR 分级  —— 同一日所有序列并发校正，P0/P1/P2 对应策略告警分级

比率指标的聚合口径（风控面试高频考点）：
    avg_order_value、return_rate 这类比率**不能把各国家算好的比率再平均**，
    必须先把分子、分母分别加总，再做除法（否则会出现辛普森悖论式的口径错误）。
    对应风控：逾期率 = 逾期余额 / 在贷余额，先加总再相除，不能对分客群逾期率取平均。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import polars as pl

MAD_SCALE = 1.4826  # 使 MAD 成为正态分布下标准差的一致估计


# ----------------------------------------------------------------------
# 指标定义：分子 / 分母（分母为 None 表示可加总指标）
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class MetricSpec:
    name: str
    cn_name: str
    direction: str            # "up"=越大越好；"down"=越大越坏（如退货率/逾期率）
    guardrail: bool           # 护栏指标：不能被冲量的动作牺牲
    numerator: tuple[str, ...]        # 分子：来自 mart 的列，聚合时求和
    denominator: tuple[str, ...] | None  # 分母：None 表示直接加总


# 与 metrics.yml 的 metrics 一一对应（YAML 面向人，这里面向代码的聚合实现）
METRIC_SPECS: list[MetricSpec] = [
    MetricSpec("revenue",       "净营收",     "up",   False, ("revenue",),       None),
    MetricSpec("revenue_gross", "含退货营收", "up",   False, ("revenue_gross",), None),
    MetricSpec("orders",        "订单数",     "up",   False, ("orders",),        None),
    MetricSpec("buyers",        "购买客户数", "up",   False, ("buyers",),        None),
    MetricSpec("units_sold",    "销售件数",   "up",   False, ("units_sold",),    None),
    MetricSpec("avg_order_value", "客单价",   "up",   False, ("revenue",),       ("orders",)),
    MetricSpec("return_rate",   "退货率",     "down", True,  ("units_returned",), ("units_sold", "units_returned")),
]

METRIC_BY_NAME = {m.name: m for m in METRIC_SPECS}

# 每条告警的"下一步排查方向"——对应风控策略监控日报里的 action 建议
PLAYBOOK: dict[str, str] = {
    "revenue": "拆订单数 × 客单价，定位量降还是价降；再看国家/品类贡献（W3 接自动归因）",
    "revenue_gross": "对比净营收差额，判断是否退货集中；再查大单/促销",
    "orders": "拆购买客户数与人均单量；核对进店流量与活动节奏",
    "buyers": "警惕客户标识缺失导致的口径性下降（本数据集 24.93% 订单无客户 ID）",
    "units_sold": "拆订单数 × 件均件数；查爆品库存与下架情况",
    "avg_order_value": "比率指标：先拆分子（营收）与分母（订单数）效应，二者对应的运营动作相反",
    "return_rate": "护栏指标：查退款集中的国家/品类/SKU，若持续恶化需触发策略回滚流程",
}


# ----------------------------------------------------------------------
# 1. 实体分层
# ----------------------------------------------------------------------
def load_mart(con) -> pl.DataFrame:
    """从 DuckDB 读出日 × 国家指标层（唯一依赖 mart 的入口，换数据源时重写这里）。"""
    return con.sql("""
        SELECT date_key, day_of_week, country,
               orders, buyers, units_sold, units_returned,
               revenue, revenue_gross
        FROM mart_daily_country
    """).pl()


def resolve_entities(mart: pl.DataFrame, cfg: dict) -> tuple[dict[str, list[str] | None], pl.DataFrame]:
    """按语义层规则决定监控实体。

    规则（metrics.yml -> monitoring.entities）：
        - 候选单独监控国：standalone_countries（活跃日占比 ≥ min_active_day_share 才保留）
        - 其余国家并入长尾层：低密度序列中位数/MAD 退化为 0，单独监控全是噪声
        - 大盘永远监控（全部市场合计）

    返回：
        assignments: {实体名: 国家列表（None 表示全部）}
        coverage:    每个实体的覆盖画像（国家数、活跃日占比、营收占比），用于日报
    """
    mon = cfg["monitoring"]
    rules = mon["entities"]
    non_trading = cfg["business_rules"]["non_trading_days"]["day_of_week"]
    exclude_dates = {str(d["date"]) for d in mon.get("exclude_dates", [])}

    spine = (
        mart.filter(~pl.col("day_of_week").is_in(non_trading))
            .filter(~pl.col("date_key").cast(pl.Utf8).is_in(exclude_dates))
            .select("date_key")
            .unique()
    )
    n_days = spine.height

    # 活跃日占比 & 营收占比（画像 + 并层判定）；只在监控区间内统计，口径与基线一致
    prof = (
        mart.join(spine, on="date_key", how="semi")
            .group_by("country")
            .agg(
                pl.col("date_key").n_unique().alias("active_days"),
                pl.col("revenue").sum().alias("rev"),
            )
            .with_columns((pl.col("active_days") / pl.lit(n_days)).alias("active_share"))
            .sort("rev", descending=True)
    )
    total_rev = prof["rev"].sum()

    standalone: list[tuple[str, str]] = []
    for item in rules["standalone"]:
        c, label = item["country"], item["label"]
        row = prof.filter(pl.col("country") == c)
        if row.height and row["active_share"][0] >= rules["min_active_day_share"]:
            standalone.append((c, label))

    kept = {c for c, _ in standalone}
    tail_countries = [c for c in prof["country"].to_list() if c not in kept]

    assignments: dict[str, list[str] | None] = {"大盘（全部市场）": None}
    for c, label in standalone:
        assignments[label] = [c]
    assignments[rules["tail_name"]] = tail_countries

    coverage_rows = []
    for ent, countries in assignments.items():
        sub = prof if countries is None else prof.filter(pl.col("country").is_in(countries))
        coverage_rows.append({
            "entity": ent,
            "n_countries": sub.height,
            "revenue_share_pct": round(float(sub["rev"].sum()) / float(total_rev) * 100, 2),
            "median_active_share_pct": round(float(sub["active_share"].median()) * 100, 1),
        })
    coverage = pl.DataFrame(coverage_rows)
    return assignments, coverage


# ----------------------------------------------------------------------
# 2. 实体日度台账 + 长表
# ----------------------------------------------------------------------
def build_entity_daily(mart: pl.DataFrame, assignments: dict[str, list[str] | None], cfg: dict) -> pl.DataFrame:
    """按实体聚合到日粒度。缺失日补 0（事件级数据里"无记录 = 零交易"），再算比率指标。"""
    non_trading = cfg["business_rules"]["non_trading_days"]["day_of_week"]
    exclude_dates = {str(d["date"]) for d in cfg["monitoring"].get("exclude_dates", [])}

    spine = (
        mart.filter(~pl.col("day_of_week").is_in(non_trading))
            .filter(~pl.col("date_key").cast(pl.Utf8).is_in(exclude_dates))
            .group_by("date_key")
            .agg(pl.col("day_of_week").first())
            .sort("date_key")
    )

    sum_cols = ["orders", "buyers", "units_sold", "units_returned", "revenue", "revenue_gross"]
    parts = []
    for ent, countries in assignments.items():
        sub = mart if countries is None else mart.filter(pl.col("country").is_in(countries))
        agg = (
            sub.group_by("date_key")
               .agg([pl.col(c).cast(pl.Float64).sum().alias(c) for c in sum_cols])
        )
        d = (
            spine.join(agg, on="date_key", how="left")
                 # 只对数值列补 0（缺失日 = 真实无交易），避免把 day_of_week 强转成浮点
                 .with_columns([pl.col(c).fill_null(0.0) for c in sum_cols])
                 .with_columns(pl.lit(ent).alias("entity"))
        )
        parts.append(d)

    daily = pl.concat(parts)

    # 比率指标：分子、分母分别加总后再相除（禁止直接平均分国家的比率）
    daily = daily.with_columns([
        pl.when(pl.col("orders") > 0)
          .then(pl.col("revenue") / pl.col("orders"))
          .otherwise(None)
          .alias("avg_order_value"),
        pl.when(pl.col("units_sold") + pl.col("units_returned") > 0)
          .then(pl.col("units_returned") / (pl.col("units_sold") + pl.col("units_returned")))
          .otherwise(None)
          .alias("return_rate"),
    ])
    return daily


def to_long(daily: pl.DataFrame) -> pl.DataFrame:
    """宽表 -> 长表 (entity, date_key, metric, value, denom_value)。

    denom_value 是分母量级（比率指标）或指标本身（可加总指标），
    用于业务量级门槛：小分母的比率（1 单退货 = 100% 退货率）不参与告警。
    """
    parts = []
    for spec in METRIC_SPECS:
        if spec.denominator is None:
            denom = pl.col(spec.name)
        else:
            denom = pl.sum_horizontal([pl.col(c) for c in spec.denominator])
        parts.append(
            daily.select(
                pl.col("entity"), pl.col("date_key"), pl.col("day_of_week"),
                pl.col(spec.name).alias("value"),
                denom.alias("denom_value"),
            ).with_columns(pl.lit(spec.name).alias("metric"))
        )
    return pl.concat(parts).with_row_index("_i")


# ----------------------------------------------------------------------
# 3. 滚动日历基线 + 稳健打分
# ----------------------------------------------------------------------
def add_rolling_baseline(long: pl.DataFrame, cfg: dict) -> pl.DataFrame:
    """对每条序列（实体 × 指标 × 星期几）做滚动基线。

    基线 = 当日之前 56 天内同星期几的中位数（最多 8 个历史观测，至少 min_periods 个）。
    波动尺度 = 1.4826 × MAD（同窗口）；MAD=0 时回退到样本标准差；仍为 0 则不告警。
    基线中位数 ≤ 0 的序列日不打分（如长尾市场的零活跃日），避免无穷大 Z。

    为什么不用全期中位数（W1 的做法）：全期基线包含"未来"信息，今天的异常会污染
    自己的基线；上线后每天只有昨天以前的数据，必须按在线口径回看。
    """
    bl = cfg["monitoring"]["baseline"]
    window_days = int(bl["window_days"])
    min_periods = int(bl["min_periods"])

    # 行号 _i 必须与当前帧对齐：调用方可能先过滤（如看板只取单实体），
    # 直接沿用 to_long() 时的原始行号会越界。这里显式重建，保证索引安全。
    if "_i" in long.columns:
        long = long.drop("_i")
    long = long.with_row_index("_i")
    # 最小相对波动下限（最小可检测效应）：sigma 至少为基线的 5%。
    # 为什么需要：小样本市场 ±1 个客户就能让 MAD≈0、Z=5+，统计显著但业务上毫无意义。
    # 风控同构：客群样本 < N 时，比率指标的置信区间宽到任何波动都"显著"，必须设下限。
    min_rel_sigma = float(bl.get("min_rel_sigma", 0.05))
    n_hist = window_days // 7  # 56 天 = 每个星期几恰 8 个历史观测

    # 业务量级门槛（语义层 -> metrics[].alert_floor）
    # 动机：France 平时每天卖 0–2 件，一单 1046 件能打出 Z=1410 —— 统计显著但不可行动。
    floors = {m["name"]: (m.get("alert_floor") or {}) for m in cfg.get("metrics", [])}

    n = long.height
    baseline = np.full(n, np.nan)
    sigma = np.full(n, np.nan)
    z = np.full(n, np.nan)

    # 按实体 × 指标 × 星期几分组：组内时间间隔都是整周，取"前 n_hist 个"即回看 8 周
    # partition_by 保留行序（已按日期排序），保证"窗口 = 当时可见的历史"
    for part in long.sort("date_key").partition_by(
        ["entity", "metric", "day_of_week"], maintain_order=True
    ):
        idx = part["_i"].to_numpy()
        vals = part["value"].to_numpy().astype(float)
        denoms = part["denom_value"].to_numpy().astype(float)
        fl = floors.get(part["metric"][0], {})
        min_base = fl.get("min_baseline")
        min_den = fl.get("min_denominator")
        for j in range(part.height):
            if j < min_periods:
                continue
            # 业务量级门槛：低于门槛的序列日不参与打分（记入"未监控序列日"）
            if min_den is not None and denoms[j] < float(min_den):
                continue
            lo = max(0, j - n_hist)
            w = vals[lo:j]
            w = w[~np.isnan(w)]
            if len(w) < min_periods:
                continue
            med = float(np.median(w))
            if med <= 0:
                continue  # 基线为 0 的序列日不打分（如停业市场）
            if min_base is not None and med < float(min_base):
                continue
            mad = float(np.median(np.abs(w - med)))
            s = mad * MAD_SCALE
            if s <= 0:
                s = float(np.std(w, ddof=1)) if len(w) > 1 else 0.0
            # 波动下限：低于基线 5% 的波动视为业务噪声，不再放大成 Z 分数
            s = max(s, min_rel_sigma * med)
            if s <= 0:
                continue
            i = idx[j]
            baseline[i] = med
            sigma[i] = s
            z[i] = (vals[j] - med) / s

    # 双侧 p 值（稳健 Z 的正态近似，监控场景的标准做法）
    from scipy.stats import norm
    with np.errstate(invalid="ignore"):
        p = 2 * (1 - norm.cdf(np.abs(z)))

    return long.with_columns([
        pl.Series("baseline", baseline),
        pl.Series("sigma", sigma),
        pl.Series("z_robust", z),
        pl.Series("p_value", p),
    ])


# ----------------------------------------------------------------------
# 4. 截面 FDR 校正 + 告警分级
# ----------------------------------------------------------------------
def assign_alerts(scored: pl.DataFrame, cfg: dict) -> pl.DataFrame:
    """同一日期下所有实体 × 指标的截面一起做 BH 校正，然后按 P0/P1/P2 分级。

    分级规则（metrics.yml -> monitoring.alert_tiers）：
        P0 = FDR 通过 ∧ |Z|≥5 ∧ 相对偏差≥20%（当日必查）
        P1 = FDR 通过（当日确认）
        P2 = |Z|>3 且原始显著但 FDR 未通过（观察名单，只记录不升级）
    """
    mon = cfg["monitoring"]
    alpha = float(mon["multiple_testing"]["alpha"])
    z_thr = float(mon["zscore_threshold"])
    from statsmodels.stats.multitest import multipletests

    scored = scored.with_columns([
        # 相对偏差：|实际 - 基线| / 基线（基线>0 才有 Z，无需再防除零）
        ((pl.col("value") - pl.col("baseline")) / pl.col("baseline")).alias("rel_delta"),
        (pl.col("p_value") < alpha).fill_null(False).alias("raw_significant"),
        (pl.col("z_robust").abs() > z_thr).fill_null(False).alias("candidate"),
    ])

    # 逐日 BH：把当日所有可打分序列的 p 值放一起校正（真实并发场景）
    fdr_flags = np.zeros(scored.height, dtype=bool)
    for date, part in scored.group_by("date_key", maintain_order=True):
        pv = part["p_value"].to_numpy().astype(float)
        mask = ~np.isnan(pv)
        if mask.sum() == 0:
            continue
        rejected, *_ = multipletests(pv[mask], alpha=alpha, method="fdr_bh")
        idx = part["_i"].to_numpy()[mask]
        fdr_flags[idx[rejected]] = True

    scored = scored.with_columns(pl.Series("fdr_significant", fdr_flags))

    # 分级（配置驱动，见 metrics.yml -> monitoring.alert_tiers）
    tiering = mon["alert_tiers"]
    rel_floor = float(tiering["rel_floor"])
    p0r = tiering["tiers"]["P0"]
    p1r = tiering["tiers"]["P1"]
    p2r = tiering["tiers"]["P2"]
    abs_z = pl.col("z_robust").abs()
    rel_abs = pl.col("rel_delta").abs()

    tier = (
        pl.when(pl.col("fdr_significant")
                & (abs_z >= float(p0r["min_abs_z"])) & (rel_abs >= float(p0r["min_rel_delta"])))
          .then(pl.lit("P0"))
          .when(pl.col("fdr_significant")
                & (abs_z >= float(p1r["min_abs_z"])) & (rel_abs >= rel_floor))
          .then(pl.lit("P1"))
          .when(pl.col("candidate") & pl.col("raw_significant")
                & (abs_z >= float(p2r["min_abs_z"])) & (rel_abs >= rel_floor))
          .then(pl.lit("P2"))
          .otherwise(pl.lit(""))
    )

    # 实体级别封顶：长尾层信噪比结构性偏低，最多只到观察名单（P2）
    caps = tiering.get("entity_limits", {})
    if caps:
        capped = pl.lit(False)
        for ent in caps:
            capped = capped | (pl.col("entity") == ent)
        watch_only = (
            pl.when(pl.col("candidate") & pl.col("raw_significant")
                    & (abs_z >= float(p2r["min_abs_z"])) & (rel_abs >= rel_floor))
              .then(pl.lit("P2"))
              .otherwise(pl.lit(""))
        )
        tier = pl.when(capped).then(watch_only).otherwise(tier)
    # 事件方向：对 "up" 指标，低于基线为坏；对 "down"（退货率）指标，高于基线为坏
    dirs = {m.name: m.direction for m in METRIC_SPECS}
    scored = scored.with_columns(
        tier.alias("tier"),
        pl.col("metric").replace_strict(dirs, return_dtype=pl.Utf8).alias("direction"),
    )
    scored = scored.with_columns(
        pl.when(pl.col("direction") == "up")
          .then((pl.col("value") < pl.col("baseline")))
          .otherwise((pl.col("value") > pl.col("baseline")))
          .alias("is_bad_event")
    )
    return scored


def add_cusum(long: pl.DataFrame, cfg: dict) -> pl.DataFrame:
    """双侧 CUSUM 漂移检测（附加层，不改变既有分级）。

    文献依据：BARO 用变点检测补"渐变盲区"；多实体 CPD 用 CUSUM 累计偏移。
    定义（稳健 Z 上）：
        S+_t = max(0, S+_{t-1} + z_t - k)
        S-_t = max(0, S-_{t-1} - z_t - k)
    当 S+ 或 S- 超过决策界 h 时标记 drift_flag。
    设计要点：CUSUM 的灵敏度与"累计偏移"挂钩，而非单日幅度——这正是
    5%/天渐变 7 天才 +34%、单日永远不够显著时的补法。
    无打分日（z 为 NaN）不推进累计、也不清零。
    """
    dc = (cfg.get("monitoring", {}) or {}).get("drift", {}) or {}
    if not dc.get("enabled", False):
        return long.with_columns([
            pl.lit(0.0).alias("cusum_pos"), pl.lit(0.0).alias("cusum_neg"),
            pl.lit(False).alias("drift_flag")])
    k = float(dc.get("k", 0.5))
    h = float(dc.get("h", 5.0))

    # 注意：数组按 _i（原始行号）写入，必须贴回未排序的原表；
    # 若贴回排序后的帧，列会整体错位、不同序列互相串值（已踩坑，勿改）。
    df = long.sort("date_key")
    n = df.height
    s_pos = np.zeros(n)
    s_neg = np.zeros(n)
    flag = np.zeros(n, dtype=bool)
    for part in df.partition_by(["entity", "metric"], maintain_order=True):
        idx = part["_i"].to_numpy()
        z = part["z_robust"].to_numpy().astype(float)
        sp = sn = 0.0
        was_above = False
        for j in range(part.height):
            zj = z[j]
            if np.isnan(zj):
                s_pos[idx[j]] = sp
                s_neg[idx[j]] = sn
                continue
            sp = max(0.0, sp + zj - k)
            sn = max(0.0, sn - zj - k)
            above = (sp > h) or (sn > h)
            s_pos[idx[j]] = sp
            s_neg[idx[j]] = sn
            # 升沿触发、触发后不复位（每段长偏移只报一次；复位重武装会因
            # 噪声反复触雷——本项目实测生产告警从 80 条涨到 424 条，已弃用）。
            flag[idx[j]] = above and not was_above
            was_above = above
    return long.with_columns([
        pl.Series("cusum_pos", s_pos),
        pl.Series("cusum_neg", s_neg),
        pl.Series("drift_flag", flag),
    ])


def cn(metric: str) -> str:
    return METRIC_BY_NAME[metric].cn_name if metric in METRIC_BY_NAME else metric
