"""MetricPilotX 的原生 Streamlit 视图，共享统计与归因内核。"""
from __future__ import annotations

import math

import plotly.express as px
import plotly.graph_objects as go
import polars as pl
import streamlit as st

from metricpilot import attribution, core
from metricpilot.dashboard_data import (
    load_alerts, load_decomposition, load_drilldown, load_evaluation,
    load_series, load_snapshot, source_version,
)

TIER_COLORS = {"P0": "#B43B46", "P1": "#B77720", "P2": "#8794AA"}
ADDITIVE = ["revenue", "orders", "units_sold"]


def page_header(title: str, subtitle: str, number: str):
    st.caption(f"METRICPILOTX / {number}")
    st.title(title)
    st.caption(subtitle)


def view_selector(options: list[str], key: str):
    return st.segmented_control("切换视图", options, default=None if key in st.session_state else options[0], required=True,
                                key=key, label_visibility="collapsed")


def chart(fig, height=320):
    fig.update_layout(
        height=height, font=dict(family="PingFang SC, Microsoft YaHei, sans-serif", size=12),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        margin=dict(l=8, r=8, t=28, b=8), hovermode="closest",
        legend=dict(title_text="", orientation="h", yanchor="bottom", y=1.02, x=0),
    )
    fig.update_xaxes(showgrid=False, zeroline=False)
    fig.update_yaxes(gridcolor="rgba(125,140,160,.15)", zeroline=False)
    st.plotly_chart(fig, width="stretch", config={"displayModeBar": False})


def metric_cards(items):
    with st.container(horizontal=True):
        for label, value, help_text in items:
            st.metric(label, value, border=True, help=help_text)


def number(value: float, metric="revenue"):
    if value is None or not math.isfinite(value):
        return "—"
    if metric == "return_rate":
        return f"{value:.2%}"
    prefix = "£" if metric in ("revenue", "revenue_gross", "avg_order_value") else ""
    return f"{prefix}{value:,.0f}"


def alert_table(frame: pl.DataFrame) -> pl.DataFrame:
    return frame.select(
        pl.col("date_key").alias("日期"), pl.col("tier").alias("级别"),
        pl.col("entity").alias("实体"), pl.col("metric_cn").alias("指标"),
        pl.col("value").alias("实际值"), pl.col("baseline").alias("基线"),
        (pl.col("rel_delta") * 100).alias("偏差（%）"), pl.col("z_robust").alias("稳健 Z"),
        *([pl.col("chronic").alias("慢性告警")] if "chronic" in frame.columns else []),
    )


ALERT_COLUMNS = {
    "实际值": st.column_config.NumberColumn(format="localized"),
    "基线": st.column_config.NumberColumn(format="localized"),
    "偏差（%）": st.column_config.NumberColumn(format="%+.1f%%"),
    "稳健 Z": st.column_config.NumberColumn(format="%.2f"),
}


def open_attribution(row: dict):
    st.session_state["pending_alert"] = {k: row[k] for k in ("entity", "date_key", "metric")}
    # Reset dependent widgets before the target page is created.
    for key in ("attr_entity", "attr_date", "attr_metric"):
        st.session_state.pop(key, None)
    st.switch_page("app_pages/attribution.py")


def overview():
    page_header("监控总览", "从告警负载到业务波动，快速找到需要排查的指标。", "01 · OVERVIEW")
    version = source_version()
    alerts = load_alerts(version)
    cfg, daily, coverage, assignments = load_snapshot(version)
    actionable = alerts.filter(pl.col("tier").is_in(["P0", "P1"]))
    metric_cards([
        ("P0 · 优先排查", f"{alerts.filter(pl.col('tier') == 'P0').height:,}", "全监控区间累计告警条数，并非今日待办。"),
        ("P1 · 需要确认", f"{alerts.filter(pl.col('tier') == 'P1').height:,}", "通过逐日截面 FDR 的一般告警。"),
        ("P2 · 保持观察", f"{alerts.filter(pl.col('tier') == 'P2').height:,}", "观察名单，不升级为排查事件。"),
        ("按日归并事件", f"{actionable['date_key'].n_unique():,}", "同日 P0/P1 归并，是减少排查负载的近似口径，不代表已证实同源。"),
    ])
    st.caption(f"{daily['date_key'].min():%Y.%m.%d} — {daily['date_key'].max():%Y.%m.%d}  ·  "
               f"{len(assignments)} 个实体 / {len(core.METRIC_SPECS)} 个指标 / {daily['date_key'].n_unique()} 个交易日  ·  上方均为区间累计")
    sub = view_selector(["告警走势", "实体曲线", "实体覆盖"], "overview_view")
    if sub == "告警走势":
        left, right = st.columns([1.8, 1])
        with left, st.container(border=True):
            st.subheader("告警负载", anchor=False)
            st.caption("按月查看各级别告警的分布")
            if alerts.is_empty():
                st.info("当前报告没有告警。")
            else:
                monthly = alerts.with_columns(pl.col("date_key").dt.strftime("%Y-%m").alias("月份")).group_by("月份", "tier").len().sort("月份")
                fig = px.bar(monthly.to_pandas(), x="月份", y="len", color="tier", barmode="stack",
                             color_discrete_map=TIER_COLORS, category_orders={"tier": ["P0", "P1", "P2"]},
                             labels={"len": "告警数", "tier": "级别"})
                chart(fig)
        with right, st.container(border=True):
            st.subheader("排查入口", anchor=False)
            if actionable.is_empty():
                st.success("当前报告无 P0/P1 告警。")
            else:
                latest = actionable.row(0, named=True)
                st.caption("最近一个告警日")
                st.markdown(f"### {latest['date_key']:%Y.%m.%d}")
                st.markdown(f"**{latest['entity']} · {latest['metric_cn']}**")
                st.metric("相对基线偏差", f"{latest['rel_delta']:+.1%}", label_visibility="visible")
                st.caption("数值波动不等于业务受损，需结合指标方向与事实下钻判断。")
                if st.button("前往告警中心", type="primary", icon=":material/arrow_forward:", width="stretch"):
                    st.switch_page("app_pages/alerts.py")
        with st.container(border=True):
            st.subheader("最近告警", anchor=False)
            st.dataframe(alert_table(alerts.head(8)), hide_index=True, column_config=ALERT_COLUMNS)
    elif sub == "实体曲线":
        with st.container(border=True):
            a, b = st.columns(2)
            entity = a.selectbox("监控实体", list(assignments), key="series_entity")
            metric = b.selectbox("监控指标", [m.name for m in core.METRIC_SPECS], format_func=core.cn, key="series_metric")
            series = load_series(version, entity, metric)
            fig = go.Figure()
            fig.add_scatter(x=series["date_key"].to_list(), y=series["value"].to_list(), name="实际值", line=dict(color="#315B96", width=2))
            fig.add_scatter(x=series["date_key"].to_list(), y=series["baseline"].to_list(), name="滚动基线", line=dict(color="#B77720", width=2, dash="dot"))
            markers = alerts.filter((pl.col("entity") == entity) & (pl.col("metric") == metric))
            for tier in ("P0", "P1", "P2"):
                dots = markers.filter(pl.col("tier") == tier)
                fig.add_scatter(x=dots["date_key"].to_list(), y=dots["value"].to_list(), name=tier, mode="markers",
                                marker=dict(color=TIER_COLORS[tier], size=7))
            fig.update_layout(hovermode="x unified", yaxis_title="比率" if metric == "return_rate" else core.cn(metric))
            if metric == "return_rate":
                fig.update_yaxes(tickformat=".0%")
            chart(fig, 390)
            baseline = cfg["monitoring"]["baseline"]
            st.caption(f"基线复用监控内核：回看 {baseline['window_days']} 天，同星期几取中位数，至少 {baseline['min_periods']} 个样本。预热期不显示基线。")
    else:
        with st.container(border=True):
            st.subheader("实体覆盖画像", anchor=False)
            st.dataframe(coverage.rename({"entity": "实体", "n_countries": "国家数", "revenue_share_pct": "营收占比（%）", "median_active_share_pct": "活跃日占比中位数（%）"}), hide_index=True)
            threshold = cfg["monitoring"]["entities"]["min_active_day_share"]
            st.caption(f"候选市场活跃日占比达到 {threshold:.0%} 才单独监控，其余并入长尾。大盘与子市场重叠，营收占比不可跨行相加。")


def alerts_page():
    page_header("告警中心", "缩小排查范围，查看证据，再进入归因分析。", "02 · ALERTS")
    alerts = load_alerts(source_version())
    if alerts.is_empty():
        st.info("当前报告没有告警。")
        return
    sub = view_selector(["告警明细", "事件聚合"], "alerts_view")
    with st.container(border=True):
        a, b, c = st.columns([1, 1.4, 1.4])
        tiers = a.multiselect("告警级别", ["P0", "P1", "P2"], default=["P0", "P1"], key="alert_tiers", placeholder="请选择级别")
        entities = b.multiselect("监控实体", sorted(alerts["entity"].unique()), key="alert_entities", placeholder="全部实体")
        metrics = c.multiselect("监控指标", sorted(alerts["metric_cn"].unique()), key="alert_metrics", placeholder="全部指标")
        a, b = st.columns([2, 1])
        dates = a.date_input("告警日期范围", (alerts["date_key"].min(), alerts["date_key"].max()),
                             min_value=alerts["date_key"].min(), max_value=alerts["date_key"].max(), key="alert_dates")
        direction = b.selectbox("波动方向", ["全部方向", "低于基线", "高于基线"], key="alert_direction")
    if len(dates) != 2:
        st.info("请选择结束日期以应用日期范围。")
        return
    filtered = alerts.filter(pl.col("tier").is_in(tiers) & pl.col("date_key").is_between(*dates))
    if entities:
        filtered = filtered.filter(pl.col("entity").is_in(entities))
    if metrics:
        filtered = filtered.filter(pl.col("metric_cn").is_in(metrics))
    if direction != "全部方向":
        filtered = filtered.filter(pl.col("rel_delta") < 0 if direction == "低于基线" else pl.col("rel_delta") > 0)
    st.caption(f"匹配 {filtered.height} / {alerts.height} 条告警  ·  点击表头排序  ·  营收与客单价单位为 GBP，退货率实际值为 0–1 比率")
    if filtered.is_empty():
        st.info("当前条件下没有告警。可扩大日期范围或重新选择级别。")
        return
    if sub == "告警明细":
        st.dataframe(alert_table(filtered), hide_index=True, height=400, column_config=ALERT_COLUMNS)
        with st.container(horizontal=True):
            st.download_button("导出筛选结果", filtered.write_csv().encode("utf-8-sig"), file_name="metricpilot_alerts_filtered.csv", mime="text/csv", icon=":material/download:")
        st.subheader("分析一条告警", anchor=False)
        rows = filtered.to_dicts()
        selected = st.selectbox("待分析告警", range(len(rows)), format_func=lambda i: f"{rows[i]['date_key']} · {rows[i]['tier']} · {rows[i]['entity']} · {rows[i]['metric_cn']} · {rows[i]['rel_delta']:+.1%}", key="alert_pick")
        row = rows[selected]
        st.caption(core.PLAYBOOK.get(row["metric"], "核对业务与数据口径。"))
        supported = row["metric"] in ADDITIVE + ["avg_order_value"]
        if st.button("进入归因分析", type="primary", icon=":material/account_tree:", disabled=not supported):
            open_attribution(row)
        if not supported:
            st.caption("当前自动归因支持净营收、订单数、销售件数与客单价；其他指标请按上方排查建议核查。")
    else:
        incidents = (filtered.filter(pl.col("tier").is_in(["P0", "P1"]))
                     .group_by("date_key").agg(pl.col("tier").min().alias("最高级别"), pl.len().alias("告警数"),
                         pl.col("entity").unique().sort().str.join("、").alias("涉及实体"),
                         pl.col("metric_cn").unique().sort().str.join("、").alias("涉及指标"))
                     .sort("date_key", descending=True).rename({"date_key": "日期"}))
        st.caption("仅对当前筛选中的 P0/P1 按日归并。同日不代表同源，仍需归因验证。")
        if incidents.is_empty():
            st.info("当前筛选只有观察级别告警，没有可归并的 P0/P1 事件。")
        else:
            st.dataframe(incidents, hide_index=True, height=430)
            st.download_button("导出事件列表", incidents.write_csv().encode("utf-8-sig"), file_name="metricpilot_incidents.csv", mime="text/csv")


def attribution_page():
    page_header("归因下钻", "选择异常日期，沿维度贡献追踪到客户和商品。", "03 · ATTRIBUTION")
    version = source_version()
    cfg, daily, _, assignments = load_snapshot(version)
    options = load_alerts(version).filter(pl.col("tier").is_in(["P0", "P1"]) & pl.col("metric").is_in(ADDITIVE + ["avg_order_value"]))
    if options.is_empty():
        st.info("没有支持自动归因的 P0/P1 告警。")
        return
    pending = st.session_state.pop("pending_alert", None)
    if pending:
        st.session_state["attr_entity"] = pending["entity"]
        st.session_state["attr_date"] = pending["date_key"]
        st.session_state["attr_metric"] = pending["metric"]
        st.session_state["attribution_view"] = "客单价量率拆分" if pending["metric"] == "avg_order_value" else "维度分解"
    with st.container(border=True):
        a, b, c = st.columns(3)
        entity = a.selectbox("监控实体", sorted(options["entity"].unique()), key="attr_entity")
        dates = options.filter(pl.col("entity") == entity)["date_key"].unique().sort(descending=True).to_list()
        if st.session_state.get("attr_date") not in dates:
            st.session_state["attr_date"] = dates[0]
        date = b.selectbox("告警日期", dates, key="attr_date")
        metrics = options.filter((pl.col("entity") == entity) & (pl.col("date_key") == date))["metric"].unique().sort().to_list()
        if st.session_state.get("attr_metric") not in metrics:
            st.session_state["attr_metric"] = metrics[0]
        metric = c.selectbox("异常指标", metrics, format_func=core.cn, key="attr_metric")
    if "attribution_view" not in st.session_state:
        st.session_state["attribution_view"] = "客单价量率拆分" if metric == "avg_order_value" else "维度分解"
    sub = view_selector(["维度分解", "客户与 SKU 下钻", "客单价量率拆分"], "attribution_view")
    if sub == "客单价量率拆分":
        try:
            split = attribution.ratio_split(daily, entity, date, cfg)
        except ValueError as exc:
            st.info(f"当前日期无法计算客单价拆分：{exc}")
            return
        st.caption(f"分析范围：{entity} · {date} · 客单价（净营收 / 订单数）")
        metric_cards([("实际客单价", number(split["实际比率"], "avg_order_value"), "当天营收 / 当天订单数。"),
                      ("基线客单价", number(split["基线比率"], "avg_order_value"), "营收基线 / 订单基线，与直接对客单价取中位数的监控基线口径不同。"),
                      ("相对变化", f"{split['相对变化']:+.1%}", "相对于营收基线 / 订单基线。")])
        values = [split["分子效应(log)"], split["分母效应(log)"], split["对数总变化"]]
        with st.container(border=True):
            chart(go.Figure(go.Waterfall(x=["营收效应", "订单效应", "对数总变化"], y=values,
                               measure=["relative", "relative", "total"], connector=dict(line=dict(color="#B6C2D3")),
                               increasing=dict(marker=dict(color="#315B96")), decreasing=dict(marker=dict(color="#B43B46")),
                               totals=dict(marker=dict(color="#637A94")))))
            st.caption("正值推高客单价，负值拉低客单价。两项相加等于 ln(实际客单价 / 基线客单价)。")
        return
    if metric == "avg_order_value":
        st.info("客单价为比率指标，请切换至「客单价量率拆分」。维度分解与客户/SKU 下钻适用于可加总指标。")
        return
    ent = daily.filter(pl.col("entity") == entity)
    actual = float(ent.filter(pl.col("date_key") == date)[metric][0])
    baseline = attribution.weekday_baseline(ent, metric, date, cfg)
    delta = actual - baseline
    metric_cards([("实际 · " + core.cn(metric), number(actual, metric), "所选实体与日期的指标值。"),
                  ("滚动基线", number(baseline, metric), "与监控内核一致。"),
                  ("偏离基线", number(delta, metric), "实际值 − 基线。")])
    if sub == "客户与 SKU 下钻":
        customers, products = load_drilldown(version, entity, date, metric)
        st.caption(f"{entity} · {date} · 按{core.cn(metric)}降序，展示当日 Top 10。这里展示实际值，不是异常贡献度。")
        if metric == "orders":
            st.caption("同一订单可包含多个 SKU，商品订单数不可跨行相加；游客合并为未识别客户组。")
        a, b = st.columns(2)
        for col, title, data in ((a, "客户下钻", customers), (b, "商品下钻", products)):
            with col, st.container(border=True):
                st.subheader(title, anchor=False)
                st.dataframe(data.rename({"指标值": core.cn(metric)}), hide_index=True)
        return
    with st.container(border=True):
        dimension_label = st.segmented_control("归因维度", ["国家", "客户类型", "商品层"], default="客户类型", required=True, key="attr_dimension")
        dimension = {"国家": "country", "客户类型": "cust_type", "商品层": "product"}[dimension_label]
        if dimension == "country" and assignments[entity] is not None and len(assignments[entity]) == 1:
            st.info("当前实体只覆盖一个国家，请查看客户类型或商品层。")
            return
        if dimension == "product" and metric == "orders":
            st.info("同一订单可能跨多个商品层，商品订单数不可加。请切换国家或客户类型维度，或使用净营收、销售件数查看商品贡献。")
            return
        dec = load_decomposition(version, entity, date, metric, dimension)
        unit = "GBP" if metric == "revenue" else "单" if metric == "orders" else "件"
        plot = dec.head(10).sort("contribution").with_columns(
            pl.when(pl.col("contribution") >= 0).then(pl.lit("正贡献")).otherwise(pl.lit("负贡献")).alias("方向"))
        fig = px.bar(plot.to_pandas(), y="dim_value", x="contribution", color="方向", orientation="h",
                     color_discrete_map={"正贡献": "#315B96", "负贡献": "#B43B46"},
                     labels={"dim_value": dimension_label, "contribution": f"对偏差的贡献（{unit}）"})
        chart(fig)
        residual = float(dec["contribution"].sum()) - delta
        st.caption(f"图中展示绝对贡献 Top 10；全量贡献之和与总偏差的校验误差：{abs(residual):.2e}。不同维度为独立拆解，不可跨维度相加。")
        if abs(residual) > max(1e-6, abs(delta) * 1e-8):
            st.warning("当前维度未通过可加性校验，请核对指标口径；以下数值不能作为完整偏差分解。")
        result = dec.select(pl.col("dim_value").alias(dimension_label), pl.col("actual").alias("实际"),
                            pl.col("expected").alias("份额期望"), pl.col("contribution").alias("贡献"),
                            (pl.col("pct_of_delta") * 100).alias("占总偏差（%）"))
        st.dataframe(result, hide_index=True, column_config={"占总偏差（%）": st.column_config.NumberColumn(format="%+.1f%%")})
        st.download_button("导出当前维度归因", result.write_csv().encode("utf-8-sig"), file_name=f"attribution_{date}_{dimension}.csv", mime="text/csv")
    st.caption("基线份额法解释数值偏差，不证明因果。持续异动可能污染基线，请结合窗口归因报告复核。")


def evaluation_page():
    page_header("注入评估", "用已知异动检查检测与归因能力，明确适用范围。", "04 · EVALUATION")
    events, markdown = load_evaluation(source_version())
    sub = view_selector(["评估概览", "逐事件结果", "原始报告"], "evaluation_view")
    if events.is_empty():
        st.warning("报告中没有可识别的评估事件，请重新运行 uv run inject_eval.py。")
        return
    detected = events.filter(pl.col("detected"))
    attributed = events.filter(pl.col("detected") | pl.col("drift"))
    n, hit, eligible = events.height, detected.height, attributed.height
    cust = attributed.filter(pl.col("cust_ok")).height
    prod = attributed.filter(pl.col("prod_ok")).height
    metric_cards([
        ("检测召回率", f"{hit / n:.0%}", f"P0/P1 检出 {hit}/{n} 个注入事件。"),
        ("客户归因 Top 1", f"{cust / eligible:.0%}" if eligible else "—", f"{cust}/{eligible}；分母为检测或漂移通道检出的事件。"),
        ("商品归因 Top 1", f"{prod / eligible:.0%}" if eligible else "—", f"{prod}/{eligible}；分母为检测或漂移通道检出的事件。"),
    ])
    st.caption(f"{n} 个事实层注入事件 · P0/P1 检出 {hit} 个 · 含 CUSUM 通道检出 {eligible} 个 · 归因命中 {cust}/{eligible}（客户）、{prod}/{eligible}（商品）")
    if sub == "原始报告":
        st.markdown(markdown)
    elif sub == "逐事件结果":
        only_missed = st.toggle("只看未检出的事件", key="eval_missed")
        result = events.filter(~pl.col("detected")) if only_missed else events
        st.dataframe(result.rename({"id": "事件", "type": "类型", "mag": "幅度", "start": "起始日", "detected": "P0/P1 检出", "drift": "CUSUM 检出", "cust_ok": "客户 Top 1", "prod_ok": "商品 Top 1"}), hide_index=True)
        st.caption("pulse = 单日脉冲；step = 7 天阶跃；trend = 7 天渐变。幅度为注入参数。未检出事件不参与归因准确率计算。")
        st.download_button("导出事件结果", result.write_csv().encode("utf-8-sig"), file_name="metricpilot_evaluation.csv", mime="text/csv")
    else:
        with st.container(border=True):
            st.subheader("哪些异动更容易被发现？", anchor=False)
            grouped = events.group_by("type").agg(pl.len().alias("事件数"), pl.col("detected").sum().alias("检出数")).with_columns((pl.col("检出数") / pl.col("事件数")).alias("召回率")).sort("type")
            fig = px.bar(grouped.to_pandas(), x="type", y="召回率", text="召回率", range_y=[0, 1.15],
                         labels={"type": "异动类型"}, color="type", color_discrete_map={"pulse": "#315B96", "step": "#6986B1", "trend": "#B77720"})
            fig.update_traces(texttemplate="%{text:.0%}", textposition="outside")
            fig.update_yaxes(tickformat=".0%")
            fig.update_layout(showlegend=False)
            chart(fig)
            st.dataframe(grouped, hide_index=True, column_config={"召回率": st.column_config.NumberColumn(format="percent")})
        st.info("缓慢渐变仍是当前方法的薄弱项。注入集中在英国站、游客订单和单一 SKU，结果不能直接外推到全部生产场景。", icon=":material/info:")
