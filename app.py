"""MetricPilotX · 策略监控看板（W4）

四页结构，全部读取仓库已有产物，不新增任何存储：
    1. 监控总览：KPI、实体覆盖、载荷走势（P0/P1 按日）、实体营收 vs 基线
    2. 告警中心：过滤 + 明细 + 事件聚合 + 导出 CSV
    3. 归因下钻：选一条告警，做维度分解（国家/客户类型/商品层）+ 客户与 SKU 下钻 + 客单价量率拆分
    4. 注入评估：检测召回率（分类型）与归因 top-1 命中率

运行：
    uv run streamlit run app.py

说明：离线验证版本，非生产系统；数据源为 UCI Online Retail 公开数据集。
"""

from __future__ import annotations

import datetime as dt
import re
import sys
from pathlib import Path

import duckdb
import polars as pl
import streamlit as st
import yaml

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT / "src"))

from metricpilot import attribution, core  # noqa: E402

DB_PATH = ROOT / "data" / "metricpilot.duckdb"
EVAL_DB_PATH = ROOT / "data" / "metricpilot_eval.duckdb"
REPORT_DIR = ROOT / "reports"

st.set_page_config(page_title="MetricPilotX · 策略监控看板", page_icon="📊", layout="wide")

# ----------------------------------------------------------------------
# 视觉：冷调纸白 + 墨蓝；宋体给标题，苹方给正文；数字等宽
# ----------------------------------------------------------------------
st.markdown("""
<style>
:root { --ink:#1C2430; --muted:#5B6472; --hairline:#DCD9D2; --paper:#F7F6F2; --accent:#26456E; }
html, body, [data-testid="stAppViewContainer"] * {
  font-family: "PingFang SC", "Hiragino Sans GB", "Helvetica Neue", Helvetica, Arial, sans-serif;
}
[data-testid="stAppViewContainer"] { background: var(--paper); }
h1, h2, h3 {
  font-family: "Songti SC", "Noto Serif SC", "Times New Roman", serif !important;
  color: var(--ink); letter-spacing: .01em;
}
.mp-head { border-bottom: 2px solid var(--ink); padding-bottom: .55rem; margin: .1rem 0 1.1rem; }
.mp-head .t { font-family: "Songti SC", "Noto Serif SC", serif; font-size: 1.85rem;
             font-weight: 700; color: var(--ink); line-height: 1.25; }
.mp-head .s { color: var(--muted); font-size: .85rem; margin-top: .3rem; }
/* KPI 台账条：竖线分隔，不用卡片 */
[data-testid="stMetric"] { border-left: 1px solid var(--hairline); padding: .05rem 0 .05rem 1.1rem; }
[data-testid="column"]:first-child [data-testid="stMetric"] { border-left: none; padding-left: 0; }
[data-testid="stMetricLabel"] p { color: var(--muted); font-size: .8rem; }
[data-testid="stMetricValue"] { font-variant-numeric: tabular-nums; font-weight: 600; color: var(--ink); }
/* 侧边栏 */
[data-testid="stSidebar"] { background: #FBFAF7; border-right: 1px solid var(--hairline); }
[data-testid="stSidebar"] .mp-side { font-family: "Songti SC","Noto Serif SC",serif;
  font-size: 1.3rem; font-weight: 700; color: var(--ink); margin-bottom: .1rem; }
[data-testid="stSidebar"] .mp-side-sub { color: var(--muted); font-size: .78rem; margin-bottom: 1rem; }
/* 表格 / 选项卡 / 按钮 */
[data-testid="stDataFrame"] { border: 1px solid var(--hairline); border-radius: 4px; }
.stTabs [data-baseweb="tab"] { font-size: .88rem; }
.stTabs [aria-selected="true"] { color: var(--accent); }
.stDownloadButton button { border-radius: 4px; border: 1px solid var(--hairline); background: #fff; }
hr { border-color: var(--hairline); }

/* ---- 细节层：统一 4px 圆角、去阴影、发丝线 ---- */
.block-container { max-width: 1180px; padding-top: 2.2rem; }
[data-testid="stHeader"] { background: transparent; }
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] p { color: #6B7280; font-size: .78rem; }
/* 输入类控件：细边框、4px 圆角、无阴影 */
[data-testid="stSelectbox"] div[data-baseweb="select"] > div {
  border-radius: 4px; border: 1px solid var(--hairline); background: #fff;
  box-shadow: none; min-height: 2.3rem;
}
[data-testid="stSelectbox"] div[data-baseweb="select"] > div:hover { border-color: #B9B5AB; }
[data-testid="stSelectbox"] div[data-baseweb="select"] > div:focus-within { border-color: var(--accent); box-shadow: none; }
[data-testid="stSelectbox"] label p { color: var(--muted); font-size: .8rem; }
/* 选项卡：发丝底线 + 墨蓝下划线 */
[data-baseweb="tab-list"] { gap: 1.4rem; border-bottom: 1px solid var(--hairline); }
[data-baseweb="tab"] { padding: 0 0 .45rem 0; background: transparent; }
[data-baseweb="tab"] p { font-size: .86rem; }
[data-baseweb="tab-highlight"] { background-color: var(--accent); height: 2px; }
[data-baseweb="tab-border"] { background: var(--hairline); }
/* 按钮：白底细边，悬停转墨蓝 */
.stButton button, .stDownloadButton button {
  border-radius: 4px; border: 1px solid var(--hairline); background: #fff;
  box-shadow: none; color: var(--ink); font-size: .84rem; padding: .35rem .9rem;
}
.stButton button:hover, .stDownloadButton button:hover {
  border-color: var(--accent); color: var(--accent); background: #fff;
}
/* 信息条 */
[data-testid="stAlert"] { border-radius: 4px; border: 1px solid var(--hairline); }
/* KPI 台账条：上下发丝线 */
[data-testid="stHorizontalBlock"]:has([data-testid="stMetric"]) {
  border-top: 1px solid var(--hairline); border-bottom: 1px solid var(--hairline);
  padding: .55rem 0 .5rem 0;
}
/* 图表面板：白底细边，像仪表盘 */
[data-testid="stPlotlyChart"] {
  background: #fff; border: 1px solid var(--hairline); border-radius: 4px;
  padding: .2rem .4rem 0 .4rem;
}
/* 侧边栏导航 */
[data-testid="stSidebar"] [data-testid="stRadio"] label { padding: .18rem 0; font-size: .88rem; }
[data-testid="stSidebar"] [role="radiogroup"] { gap: .1rem; }
/* 表格滚动条低调化 */
[data-testid="stDataFrame"] ::-webkit-scrollbar { height: 8px; }
\n
/* ---- 产品化收口：隐藏默认 chrome，加顶部压条 ---- */
#MainMenu, footer, [data-testid="stToolbar"], [data-testid="stDecoration"] { display: none !important; }
[data-testid="stHeader"] { background: transparent; height: 0; }
.stApp::before { content: ""; position: fixed; top: 0; left: 0; right: 0; height: 3px;
  background: var(--accent); z-index: 999; }
/* 洞察句：结论先行 */
.mp-insight { border-left: 3px solid var(--accent); background: #FBFAF7;
  padding: .55rem .9rem; margin: .2rem 0 1.1rem; color: var(--ink);
  font-size: .88rem; line-height: 1.7; }
.mp-insight b { font-weight: 600; }
\n
/* ---- 侧边栏：Claude 桌面端风格（暖底、全行导航、底部环境信息） ---- */
[data-testid="stSidebar"] {
  background: #EFECE3; border-right: 1px solid #E1DDD3;
  min-width: 250px; max-width: 268px;
}
[data-testid="stSidebar"] .mp-side {
  font-family: "Songti SC", "Noto Serif SC", serif; font-size: 1.42rem;
  font-weight: 700; color: #1C2430; margin: .1rem 0 .15rem;
}
[data-testid="stSidebar"] .mp-side-sub { color: #6B6252; font-size: .78rem; margin-bottom: .2rem; }
[data-testid="stSidebar"] .mp-nav-label {
  color: #8A8272; font-size: .72rem; margin: 1.1rem 0 .4rem .15rem;
}
[data-testid="stSidebar"] [role="radiogroup"] label {
  display: flex; align-items: center; width: 100%;
  padding: .42rem .65rem; border-radius: 6px; margin: 0 0 2px 0;
  cursor: pointer; transition: background .12s ease;
}
[data-testid="stSidebar"] [role="radiogroup"] label > div:first-child { display: none; }
[data-testid="stSidebar"] [role="radiogroup"] label p { color: #33302A; font-size: .9rem; }
[data-testid="stSidebar"] [role="radiogroup"] label:hover { background: rgba(28,36,48,.055); }
[data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked) { background: #E5E1D4; }
[data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked) p { color: #1C2430; font-weight: 600; }
[data-testid="stSidebar"] hr { border-color: #DEDACE; }
[data-testid="stSidebar"] .mp-side-bottom {
  margin-top: 1.6rem; padding-top: .75rem; border-top: 1px solid #DEDACE;
  color: #8A8272; font-size: .73rem; line-height: 1.7;
}
\n
/* 隐藏侧栏收起/展开按钮（图标字体离线时会渲染成 keyboard_double_… 文本） */
[data-testid="stSidebarCollapseButton"],
[data-testid="stSidebarCollapsedControl"],
[data-testid="collapsedControl"] { display: none !important; }
/* 兜底：侧栏内漏网的材料图标文本一律隐藏（避免误伤 KPI 的问号提示图标） */
[data-testid="stSidebar"] span[data-testid="stIconMaterial"] { display: none !important; }
\n
/* ---- 侧栏：品牌身份块沉底（Claude 桌面端式） ---- */
[data-testid="stSidebar"] { width: 264px !important; min-width: 264px; max-width: 264px; }
[data-testid="stSidebar"] [data-testid="stSidebarUserContent"] { padding-bottom: 118px; }
[data-testid="stSidebar"] .mp-nav-label { margin: .2rem 0 .5rem .15rem; }
[data-testid="stSidebar"] .mp-side-bottom {
  position: fixed; left: 0; bottom: 0; width: 264px; z-index: 100;
  display: flex; align-items: center; gap: .62rem;
  padding: .9rem .85rem 1.05rem; background: #EFECE3;
  border-top: 1px solid #DEDACE;
}
.mp-avatar { width: 34px; height: 34px; border-radius: 8px; flex: 0 0 34px;
  background: #26456E; color: #F7F6F2; display: flex; align-items: center;
  justify-content: center; font-family: "Songti SC", serif; font-size: .92rem; font-weight: 700; }
.mp-id { line-height: 1.3; min-width: 0; }
.mp-id .n { font-family: "Songti SC", "Noto Serif SC", serif; font-size: .95rem;
  font-weight: 700; color: #1C2430; }
.mp-id .s { color: #8A8272; font-size: .68rem; white-space: nowrap; overflow: hidden;
  text-overflow: ellipsis; }
.mp-chev { margin-left: auto; color: #8A8272; font-size: 1rem; flex: 0 0 auto; }
\n
/* ---- 侧栏二级导航（当前主栏的下级视图） ---- */
[data-testid="stSidebar"] .st-key-subnav {
  border-left: 1px solid #DEDACE; margin: .1rem 0 .2rem .35rem; padding-left: .55rem;
}
[data-testid="stSidebar"] .st-key-subnav .mp-nav-label { margin: .1rem 0 .25rem .15rem; }
[data-testid="stSidebar"] .st-key-subnav [role="radiogroup"] label { padding: .28rem .55rem; }
[data-testid="stSidebar"] .st-key-subnav [role="radiogroup"] label p { font-size: .84rem; color: #55503F; }
\n
/* ---- 侧栏分组头：整行按钮，无边框 ---- */
[data-testid="stSidebar"] .stButton > button {
  width: 100%; justify-content: flex-start; text-align: left;
  background: transparent; border: none; box-shadow: none;
  border-radius: 6px; padding: .4rem .65rem;
  font-size: .9rem; font-weight: 500; color: #33302A;
}
[data-testid="stSidebar"] .stButton > button:hover {
  background: rgba(28, 36, 48, .055); color: #1C2430; border: none;
}
[data-testid="stSidebar"] .stButton > button:focus:not(:active) { color: #1C2430; }
/* 子项容器：缩进 + 竖线引导 */
[data-testid="stSidebar"] [class*="st-key-subnav_"] {
  border-left: 1px solid #DEDACE; margin: .05rem 0 .3rem 1.05rem; padding-left: .45rem;
}
[data-testid="stSidebar"] [class*="st-key-subnav_"] [role="radiogroup"] label {
  padding: .26rem .55rem; border-radius: 6px;
}
[data-testid="stSidebar"] [class*="st-key-subnav_"] [role="radiogroup"] label p {
  font-size: .85rem; color: #55503F;
}
\n
/* ---- 侧栏收窄与对齐修正（覆盖层，放最后生效） ---- */
[data-testid="stSidebar"] {
  width: 224px !important; min-width: 224px !important; max-width: 224px !important;
}
[data-testid="stSidebar"] [data-testid="stSidebarUserContent"] {
  padding: 1.1rem .7rem 112px .8rem !important;
}
[data-testid="stSidebar"] [data-testid="stVerticalBlock"] { gap: .18rem !important; }
[data-testid="stSidebar"] .stButton > button,
[data-testid="stSidebar"] .stButton button {
  display: flex !important; justify-content: flex-start !important;
  text-align: left !important; width: 100% !important;
  background: transparent !important; border: none !important; box-shadow: none !important;
  border-radius: 6px !important; padding: .38rem .5rem !important;
  font-size: .88rem !important; font-weight: 500 !important; color: #33302A !important;
}
[data-testid="stSidebar"] .stButton > button p,
[data-testid="stSidebar"] .stButton button p {
  text-align: left !important; width: 100% !important; font-size: .88rem !important;
}
[data-testid="stSidebar"] .stButton > button:hover { background: rgba(28,36,48,.055) !important; }
/* 单选圆圈保留（此前尝试隐藏会误伤文字容器，已放弃） */
[data-testid="stSidebar"] [class*="st-key-subnav_"] {
  border-left: 1px solid #DEDACE;
  margin: .05rem 0 .3rem .85rem !important;
  padding-left: .35rem !important;
}
[data-testid="stSidebar"] [class*="st-key-subnav_"] [role="radiogroup"] label {
  padding: .26rem .45rem !important; border-radius: 6px !important;
}
[data-testid="stSidebar"] .mp-nav-label { margin: .1rem 0 .3rem .2rem !important; }
[data-testid="stSidebar"] .mp-side-bottom { width: 224px !important; }
\n
/* ---- 分组头最终修正：外层容器左对齐 + 内部文字层撑满 ---- */
[data-testid="stSidebar"] [data-testid="stButton"] {
  display: flex !important; justify-content: flex-start !important;
  width: 100% !important; margin: 0 !important;
}
[data-testid="stSidebar"] [data-testid="stButton"] button {
  display: flex !important; justify-content: flex-start !important;
  align-items: center !important; text-align: left !important;
  width: 100% !important; margin: 0 !important; min-height: 2.1rem !important;
  padding: .35rem .5rem !important;
  background: transparent !important; border: none !important; box-shadow: none !important;
  border-radius: 6px !important;
}
[data-testid="stSidebar"] [data-testid="stButton"] button:hover {
  background: rgba(28, 36, 48, .055) !important;
}
[data-testid="stSidebar"] [data-testid="stButton"] button > div {
  display: block !important; width: 100% !important; text-align: left !important;
}
[data-testid="stSidebar"] [data-testid="stButton"] button p {
  text-align: left !important; margin: 0 !important;
  font-size: .88rem !important; color: #33302A !important;
}
\n</style>
""", unsafe_allow_html=True)


def page_header(title: str, subtitle: str) -> None:
    st.markdown(
        f'<div class="mp-head"><div class="t">{title}</div><div class="s">{subtitle}</div></div>',
        unsafe_allow_html=True,
    )


def style_fig(fig):
    fig.update_layout(
        font=dict(family="PingFang SC, Helvetica Neue, Arial", size=12, color="#1C2430"),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        xaxis=dict(gridcolor="#E7E4DE", linecolor="#DCD9D2", zeroline=False),
        yaxis=dict(gridcolor="#E7E4DE", linecolor="#DCD9D2", zeroline=False),
        legend=dict(font=dict(size=11)),
        margin=dict(l=10, r=10, t=24, b=10),
    )
    return fig


# ----------------------------------------------------------------------
# 数据层（全部带缓存）
# ----------------------------------------------------------------------
@st.cache_data(show_spinner=False)
def load_cfg() -> dict:
    return yaml.safe_load((ROOT / "metrics.yml").read_text(encoding="utf-8"))


@st.cache_data(show_spinner=False)
def load_alerts() -> pl.DataFrame:
    return pl.read_csv(REPORT_DIR / "02_alerts.csv", try_parse_dates=True)


@st.cache_data(show_spinner=False)
def load_entity_daily(db: str):
    con = duckdb.connect(db, read_only=True)
    mart = core.load_mart(con)
    con.close()
    cfg = load_cfg()
    assignments, coverage = core.resolve_entities(mart, cfg)
    daily = core.build_entity_daily(mart, assignments, cfg)
    return daily, coverage, assignments


@st.cache_data(show_spinner=False)
def entity_series_with_baseline(db: str, entity: str, metric: str) -> pl.DataFrame:
    """单实体序列 + 滚动基线（复用生产内核，含预热期）。"""
    daily, _, _ = load_entity_daily(db)
    cfg = load_cfg()
    long = core.to_long(daily).filter(
        (pl.col("entity") == entity) & (pl.col("metric") == metric))
    scored = core.add_rolling_baseline(long, cfg)
    return scored.sort("date_key")


@st.cache_data(show_spinner=False)
def load_eval_table() -> pl.DataFrame:
    """解析 03_injection_eval.md 的逐事件表。"""
    md = (REPORT_DIR / "03_injection_eval.md").read_text(encoding="utf-8")
    rows = []
    for line in md.splitlines():
        m = re.match(r"\| (\d+) \| (\w+) \| ([\d.]+) \| (\d{4}-\d{2}-\d{2}) \| (.+?) \| (.+?) \| (.+?) \|", line)
        if m:
            rows.append({
                "id": int(m.group(1)), "type": m.group(2),
                "mag": float(m.group(3)), "start": m.group(4),
                "detected": "✅" in m.group(5),
                "cust_ok": "✅" in m.group(6),
                "prod_ok": "✅" in m.group(7),
            })
    return pl.DataFrame(rows)


def fmt(x: float) -> str:
    return f"{x:,.0f}"


# ----------------------------------------------------------------------
# 页面 1：监控总览
# ----------------------------------------------------------------------
def page_overview(sub: str):
    page_header("监控总览", "六个实体 × 七个指标的并发监控。先看总量与走势，再下钻到单条序列。")
    alerts = load_alerts()
    daily, coverage, _ = load_entity_daily(str(DB_PATH))

    p0 = alerts.filter(pl.col("tier") == "P0").height
    p1 = alerts.filter(pl.col("tier") == "P1").height
    p2 = alerts.filter(pl.col("tier") == "P2").height
    incidents = alerts.filter(pl.col("tier").is_in(["P0", "P1"]))["date_key"].n_unique()
    n_days = daily["date_key"].n_unique()

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("P0 当日必查", p0, help="通过逐日截面 BH-FDR ∧ |稳健 Z|≥5 ∧ 相对偏差≥20%——当日必须人工排查")
    c2.metric("P1 当日确认", p1, help="通过逐日截面 BH-FDR，当日确认即可，可顺延至下一工作日")
    c3.metric("P2 观察", p2, help="|稳健 Z|>3 且原始显著，但未通过 FDR——只记录不升级；长尾并层最高只到 P2")
    c4.metric("事件（P0+P1 按日归并）", incidents, help="同一日期内多条 P0/P1 视为同一业务事件（如一次大单打穿 5 个指标），归并后按事件处理")
    c5.metric("监控交易日", n_days, help="剔除周六非营业日、公共假日与数据截断日（2011-12-09）后可参与检测的交易日数")

    st.caption(f"监控区间 {daily['date_key'].min()} ~ {daily['date_key'].max()} ｜ "
               "6 实体 × 7 指标 = 42 条序列 ｜ 滚动日历基线 + 逐日截面 BH-FDR "
               "｜ 数据源：UCI Online Retail（离线验证，非生产系统）")

    # 洞察先行（参考 Grafana / Nexus 类监控产品的"insight-first"）
    latest = (alerts.filter(pl.col("tier").is_in(["P0", "P1"]))
                    .sort("date_key").tail(1))
    top_ent = (alerts.filter(pl.col("tier") == "P0")
                     .group_by("entity").len().sort("len", descending=True))
    if latest.height and top_ent.height:
        r = latest.row(0, named=True)
        st.markdown(
            f'<div class="mp-insight">最新事件 <b>{r["date_key"]}</b> · '
            f'{r["entity"]} · {r["metric_cn"]}（{r["rel_delta"]:+.0%}）；'
            f'P0 最集中的实体：{top_ent["entity"][0]}（{top_ent["len"][0]} 条）。'
            f'两条主线的解读见「归因下钻」与「注入评估」。</div>',
            unsafe_allow_html=True)

    if sub == "告警走势":
        try:
            import plotly.express as px
            tmp = (alerts.with_columns(pl.col("date_key").dt.strftime("%Y-%m").alias("月份"))
                         .group_by(["月份", "tier"]).len()
                         .pivot(on="tier", index="月份", values="len").fill_null(0))
            cols = [c for c in ["P0", "P1", "P2"] if c in tmp.columns]
            fig = px.bar(tmp.to_pandas(), x="月份", y=cols, barmode="stack",
                         color_discrete_sequence=["#B42318", "#B54708", "#8A94A6"])
            fig.update_layout(margin=dict(l=10, r=10, t=10, b=10), height=340,
                              legend_title_text="")
            st.plotly_chart(style_fig(fig), width="stretch", config={"displayModeBar": False})
            st.caption("按月堆叠：P0 砖红 / P1 赭橙 / P2 灰。11–12 月集中是季节性放大 + 滚动基线滞后的叠加。")
        except Exception as e:  # pragma: no cover
            st.warning(f"图表渲染失败：{e}")

    elif sub == "实体曲线":
        c1, c2 = st.columns([1.6, 1.2])
        ent = c1.selectbox("实体", ["大盘（全部市场）", "英国站", "德国站", "法国站",
                                    "爱尔兰站", "海外长尾（并层）"])
        metric = c2.selectbox("指标", ["revenue", "orders", "units_sold"])
        series = entity_series_with_baseline(str(DB_PATH), ent, metric)
        import plotly.graph_objects as go
        x = series["date_key"].to_list()
        fig = go.Figure()
        fig.add_trace(go.Scatter(x=x, y=series["value"].to_list(), mode="lines",
                                 name="实际",
                                 line=dict(width=1.6, color="#26456E")))
        fig.add_trace(go.Scatter(x=x, y=series["baseline"].to_list(), mode="lines",
                                 name="滚动基线",
                                 line=dict(width=2.0, color="#B4552D")))
        fig.update_layout(height=360, margin=dict(l=10, r=10, t=10, b=10),
                          legend=dict(orientation="h", yanchor="bottom", y=1.02))
        st.plotly_chart(style_fig(fig), width="stretch", config={"displayModeBar": False})
        st.caption("实际 = 墨蓝，滚动基线 = 铜色；两线分离处即为异动。"
                   "基线只用当日之前 56 天同星期几的中位数，预热期无基线属正常。")

    else:  # 实体覆盖
        st.dataframe(coverage, width="stretch", hide_index=True)
        st.caption("实体分层规则：活跃日占比 ≥ 55% 的国家单独监控，其余并入长尾并层——"
                   "低密度序列的中位数与 MAD 会退化为 0，单独监控全是噪声。")


# ----------------------------------------------------------------------
# 页面 2：告警中心
# ----------------------------------------------------------------------
def page_alerts(sub: str):
    page_header("告警中心", "按级别、实体、指标过滤告警；同日同源告警归并为一个事件处理。")
    alerts = load_alerts()

    c1, c2, c3 = st.columns([1.2, 1.6, 1.6])
    tiers = c1.multiselect("级别", ["P0", "P1", "P2"], default=["P0", "P1"])
    ents = c2.multiselect("实体", sorted(alerts["entity"].unique().to_list()))
    mets = c3.multiselect("指标", sorted(alerts["metric_cn"].unique().to_list()))

    f = alerts
    if tiers:
        f = f.filter(pl.col("tier").is_in(tiers))
    if ents:
        f = f.filter(pl.col("entity").is_in(ents))
    if mets:
        f = f.filter(pl.col("metric_cn").is_in(mets))

    if sub == "告警明细":
        st.caption(f"筛选结果：{f.height} 条告警 ｜ 双击列头可排序")

        def _fmt_num(x, m):
            if x is None:
                return "—"
            if m == "return_rate":
                return f"{x * 100:.2f}%"
            return f"{x:,.0f}"

        view = f.with_columns(
            pl.struct(["value", "metric"]).map_elements(
                lambda s: _fmt_num(s["value"], s["metric"]), return_dtype=pl.Utf8).alias("实际"),
            pl.struct(["baseline", "metric"]).map_elements(
                lambda s: _fmt_num(s["baseline"], s["metric"]), return_dtype=pl.Utf8).alias("基线"),
            (pl.col("rel_delta") * 100).round(1).cast(pl.Utf8).add(pl.lit("%")).alias("偏差"),
            pl.col("z_robust").round(1).cast(pl.Utf8).alias("稳健Z"),
        ).select([
            pl.col("date_key").alias("日期"), pl.col("tier").alias("级别"),
            pl.col("entity").alias("实体"), pl.col("metric_cn").alias("指标"),
            "实际", "基线", "偏差", "稳健Z",
        ])
        st.dataframe(view, width="stretch", hide_index=True, height=440)

        st.download_button("导出当前筛选结果 CSV",
                           f.write_csv().encode("utf-8"),
                           file_name="metricpilot_alerts_filtered.csv")
    else:  # 事件聚合
        inc = (f.filter(pl.col("tier").is_in(["P0", "P1"]))
                 .group_by("date_key")
                 .agg(
                     pl.col("tier").min().alias("最高级别"),
                     pl.len().alias("告警数"),
                     pl.col("entity").unique().alias("涉及实体"),
                     pl.col("metric_cn").unique().alias("涉及指标"),
                     pl.col("rel_delta").abs().max().alias("最大偏差"),
                 )
                 .sort("date_key", descending=True))
        inc_view = inc.select([
            pl.col("date_key").alias("日期"), pl.col("最高级别"),
            pl.col("告警数"), pl.col("涉及实体"),
            (pl.col("最大偏差") * 100).round(1).alias("最大偏差%"),
        ])
        st.dataframe(inc_view, width="stretch", hide_index=True, height=460)
        st.caption("同一天的多条 P0/P1 归并为一个事件——一次大单可能同时打穿营收、件数、客单价等 5 条序列。")


# ----------------------------------------------------------------------
# 页面 3：归因下钻
# ----------------------------------------------------------------------
def page_attribution(sub: str):
    page_header("归因下钻", "选一条告警，把总偏差拆到能认领的对象上——各维度贡献之和恰等于总偏差。")
    alerts = load_alerts()
    daily, _, assignments = load_entity_daily(str(DB_PATH))
    cfg = load_cfg()
    con = duckdb.connect(str(DB_PATH), read_only=True)

    try:
        if sub == "维度分解":
            st.markdown("选择一条告警，把总偏差按**国家 / 客户类型 / 商品层**分解"
                        "（基线份额法：各维度贡献之和精确等于总偏差）。")
            options = (alerts.filter(pl.col("tier").is_in(["P0", "P1"]))
                             .filter(pl.col("metric").is_in(["revenue", "orders", "units_sold"]))
                             .select("date_key", "entity", "metric")
                             .unique())
            c1, c2, c3 = st.columns(3)
            entity = c1.selectbox("① 实体", sorted(options["entity"].unique().to_list()),
                                  key="sel_entity")
            dates = (options.filter(pl.col("entity") == entity)
                            .select("date_key").unique().sort("date_key", descending=True))
            date = c2.selectbox("② 日期（倒序）", dates["date_key"].to_list(), key="sel_date")
            mets = (options.filter((pl.col("entity") == entity) & (pl.col("date_key") == date))
                           .select("metric").unique().sort("metric"))
            metric = c3.selectbox("③ 指标", mets["metric"].to_list(), key="sel_metric")
            st.session_state["attr_ctx"] = {"entity": entity, "date": date, "metric": metric}

            countries = assignments.get(entity)
            dims = {d: attribution.load_dim_long(con, d)
                    for d in ("country", "cust_type", "product")}
            ent = daily.filter(pl.col("entity") == entity).sort("date_key")
            actual = float(ent.filter(pl.col("date_key") == date)[metric][0])
            b = attribution.weekday_baseline(ent, metric, date, cfg)
            st.markdown(f"**{entity} · {date} · {metric}**：实际 {fmt(actual)}，"
                        f"基线 {fmt(b)}，偏差 **{fmt(actual - b)}（{actual / b - 1:+.0%}）**")

            import plotly.express as px
            tabs = st.tabs(["国家", "客户类型", "商品层"])
            for tab, dim_name, label in zip(tabs, ("country", "cust_type", "product"),
                                            ("国家", "客户类型", "商品层")):
                with tab:
                    if dim_name == "country" and countries is not None:
                        st.info("该实体为单市场，无国家维度。")
                        continue
                    dec = attribution.decompose(daily, dims[dim_name], entity, date,
                                                metric=metric, countries=countries, cfg=cfg)
                    dec = dec.head(10).with_columns(
                        (pl.col("contribution")).round(1).alias("贡献"))
                    fig = px.bar(dec.to_pandas(), x="dim_value", y="contribution",
                                 labels={"dim_value": label, "contribution": "贡献（£）"})
                    fig.update_layout(height=280, margin=dict(l=10, r=10, t=10, b=10))
                    st.plotly_chart(style_fig(fig), width="stretch",
                                    config={"displayModeBar": False})
                    st.dataframe(
                        dec.select([
                            pl.col("dim_value").alias(label),
                            pl.col("actual").round(0).alias("实际"),
                            pl.col("expected").round(0).alias("期望(份额×基线)"),
                            pl.col("贡献"),
                            (pl.col("pct_of_delta") * 100).round(1).alias("占总偏差%"),
                        ]),
                        width="stretch", hide_index=True)

        else:
            ctx = st.session_state.get("attr_ctx")
            if not ctx:
                st.info("请先在「归因下钻 · 维度分解」中选择一条告警——下钻与拆分都基于该选择。")
                return
            entity, date, metric = ctx["entity"], ctx["date"], ctx["metric"]
            st.caption(f"当前选择：{entity} · {date} · {metric}（在「维度分解」中修改）")

            if sub == "客户与SKU下钻":
                cust = con.sql(f"""
                    SELECT f.customer_key, c.first_order_date, SUM(f.revenue_net) AS rev
                    FROM fact_order_item f LEFT JOIN dim_customer c USING(customer_key)
                    WHERE f.invoice_date = DATE '{date}' AND f.country = 'United Kingdom'
                    GROUP BY 1,2 ORDER BY rev DESC LIMIT 5
                """).pl()
                cust = cust.with_columns(
                    pl.when(pl.col("customer_key").is_null()).then(pl.lit("（游客）"))
                      .otherwise(pl.col("customer_key").cast(pl.Utf8)).alias("客户ID"),
                    pl.when(pl.col("first_order_date") == date).then(pl.lit("新客"))
                      .when(pl.col("customer_key").is_null()).then(pl.lit("—"))
                      .otherwise(pl.lit("老客")).alias("类型"),
                    pl.col("rev").round(0).alias("当日营收"),
                )
                st.subheader("客户级下钻（英国站当日 Top 5）")
                st.dataframe(cust.select(["客户ID", "first_order_date", "当日营收", "类型"]),
                             width="stretch", hide_index=True)
                st.caption("客户类型维度的来源：新客 = 首单日在当天；游客 = 订单无客户 ID（占 24.93%）。")

                sku = con.sql(f"""
                    SELECT f.product_key, ANY_VALUE(p.product_desc) AS "商品描述",
                           SUM(f.revenue_net) AS "当日营收"
                    FROM fact_order_item f LEFT JOIN dim_product p USING(product_key)
                    WHERE f.invoice_date = DATE '{date}' AND f.country = 'United Kingdom'
                    GROUP BY 1 ORDER BY "当日营收" DESC LIMIT 5
                """).pl()
                st.subheader("SKU 级下钻（英国站当日 Top 5）")
                st.dataframe(sku, width="stretch", hide_index=True)
                st.caption("商品层归因落在“其他”时，这一步负责把“其他”拆回具体 SKU。")

            else:  # 客单价量率拆分
                try:
                    sp = attribution.ratio_split(daily, entity, date, cfg)
                    st.markdown(f"客单价：实际 **{sp['实际比率']:,.0f}**，基线 **{sp['基线比率']:,.0f}**，"
                                f"相对变化 **{sp['相对变化']:+.0%}**")
                    st.markdown(f"- 分子效应（营收）：**{sp['分子效应(log)']:+.3f}**\n"
                                f"- 分母效应（订单）：**{sp['分母效应(log)']:+.3f}**\n"
                                f"- 合计 = ln(实际/基线) = **{sp['对数总变化']:+.3f}**")
                    st.caption("分子效应为正、分母效应为负 = 客单价上涨主要来自单笔更大（大单），"
                               "而非订单减少——两者对应的运营动作相反。")
                except Exception as e:
                    st.warning(f"该实体/日期无法做量率拆分：{e}")
    finally:
        con.close()


# ----------------------------------------------------------------------
# 页面 4：注入评估
# ----------------------------------------------------------------------
def page_eval(sub: str):
    page_header("注入评估", "注入已知异动，测量系统的能力边界：抓得到什么、拆得对什么。")
    if not (REPORT_DIR / "03_injection_eval.md").exists():
        st.error("未找到评估报告：请先运行 `uv run inject_eval.py`。")
        return

    ev = load_eval_table()
    total = ev.height
    hit = ev.filter(pl.col("detected")).height
    cust = ev.filter(pl.col("cust_ok")).height
    prod = ev.filter(pl.col("prod_ok")).height

    c1, c2, c3 = st.columns(3)
    c1.metric("检测召回率", f"{hit}/{total}", f"{hit / total:.0%}")
    c2.metric("归因 top-1（客户类型）", f"{cust}/{hit}")
    c3.metric("归因 top-1（商品）", f"{prod}/{hit}")

    if sub == "逐事件结果":
        st.subheader("分类型召回")
        by_type = (ev.group_by("type")
                     .agg(pl.len().alias("总数"), pl.col("detected").sum().alias("检出"))
                     .with_columns((pl.col("检出") / pl.col("总数")).alias("召回率"))
                     .sort("type"))
        import plotly.express as px
        fig = px.bar(by_type.to_pandas(), x="type", y="召回率", text="召回率",
                     range_y=[0, 1], labels={"type": "异动类型"})
        fig.update_traces(texttemplate="%{text:.0%}", marker_color="#26456E")
        fig.update_layout(height=260, margin=dict(l=10, r=10, t=10, b=10))
        st.plotly_chart(style_fig(fig), width="stretch", config={"displayModeBar": False})

        st.subheader("逐事件结果")
        st.dataframe(ev.sort("id"), width="stretch", hide_index=True, height=380)
        st.caption("pulse=单日脉冲；step=连续 7 天阶跃；trend=连续 7 天渐变。"
                   "未检出集中在 trend——缓慢漂移是当前日级监控的结构性盲区（见 W5 变点检测）。")
    else:
        st.markdown((REPORT_DIR / "03_injection_eval.md").read_text(encoding="utf-8"))


# ----------------------------------------------------------------------
# 入口
# ----------------------------------------------------------------------
NAV = {
    "监控总览": ["告警走势", "实体曲线", "实体覆盖"],
    "告警中心": ["告警明细", "事件聚合"],
    "归因下钻": ["维度分解", "客户与SKU下钻", "客单价量率拆分"],
    "注入评估": ["逐事件结果", "原始报告"],
}

NAV = {
    "监控总览": ["告警走势", "实体曲线", "实体覆盖"],
    "告警中心": ["告警明细", "事件聚合"],
    "归因下钻": ["维度分解", "客户与SKU下钻", "客单价量率拆分"],
    "注入评估": ["逐事件结果", "原始报告"],
}

# 侧栏状态：nav_page=当前主栏；nav_open=当前展开的分组（可收起为 None）
st.session_state.setdefault("nav_page", "监控总览")
st.session_state.setdefault("nav_open", "监控总览")

with st.sidebar:
    st.markdown('<div class="mp-nav-label">页面</div>', unsafe_allow_html=True)
    for name in NAV:
        is_open = st.session_state["nav_open"] == name
        mark = "▾" if is_open else "▸"
        if st.button(f"{name}　{mark}", key=f"nav_head_{name}", width="stretch"):
            if is_open:
                st.session_state["nav_open"] = None          # 再点一次收起
            else:
                st.session_state["nav_open"] = name
                st.session_state["nav_page"] = name
                st.session_state.setdefault(f"nav_sub_{name}", NAV[name][0])
            st.rerun()
        if is_open:
            with st.container(key=f"subnav_{name}"):
                sub = st.radio("子视图", NAV[name], label_visibility="collapsed",
                               key=f"nav_sub_{name}")
    st.markdown(
        '<div class="mp-side-bottom">'
        '<div class="mp-avatar">MX</div>'
        '<div class="mp-id"><div class="n">MetricPilotX</div>'
        '<div class="s">策略监控 · 本地演示 · UCI 公开数据</div></div>'
        '<div class="mp-chev">›</div>'
        '</div>',
        unsafe_allow_html=True)

page = st.session_state["nav_page"]
sub = st.session_state.get(f"nav_sub_{page}", NAV[page][0])
if page == "监控总览":
    page_overview(sub)
elif page == "告警中心":
    page_alerts(sub)
elif page == "归因下钻":
    page_attribution(sub)
else:
    page_eval(sub)
