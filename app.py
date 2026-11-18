"""MetricPilotX · 本地指标监控与归因工作台。运行：uv run streamlit run app.py"""
from pathlib import Path
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import duckdb
import streamlit as st

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))
from metricpilot.dashboard_data import REPORT_DIR, clear_dashboard_cache

st.set_page_config(page_title="MetricPilotX · 指标监控工作台", page_icon=":material/monitoring:", layout="wide")
with st.sidebar:
    st.subheader("MetricPilotX", icon=":material/monitoring:")
    st.caption("指标健康度 · 异动归因")
    st.badge("历史数据 · 离线验证", color="blue")

page = st.navigation({
    "监控工作台": [
        st.Page("app_pages/overview.py", title="监控总览", icon=":material/dashboard:", default=True),
        st.Page("app_pages/alerts.py", title="告警中心", icon=":material/notifications_active:"),
        st.Page("app_pages/attribution.py", title="归因下钻", icon=":material/account_tree:"),
    ],
    "验证与评估": [st.Page("app_pages/evaluation.py", title="注入评估", icon=":material/science:")],
}, expanded=True)

with st.sidebar:
    with st.container(border=True):
        st.caption("数据来源")
        st.markdown("**UCI Online Retail**")
        st.caption("2010—2011 年公开零售交易数据")
        report = REPORT_DIR / "02_alerts.csv"
        if report.exists():
            modified = datetime.fromtimestamp(report.stat().st_mtime, ZoneInfo("Asia/Shanghai"))
            st.caption(f"告警文件更新 · {modified:%m-%d %H:%M}（北京时间）")
        if st.button("刷新本地数据", icon=":material/refresh:", width="stretch"):
            clear_dashboard_cache()
            st.rerun()
    st.caption("统计内核提供证据，归因结果辅助排查。")

try:
    page.run()
except FileNotFoundError as exc:
    st.error(f"缺少本地数据文件：{Path(exc.filename).name if exc.filename else exc}")
    st.info("请按 README 的快速开始步骤准备数据，再点击「刷新本地数据」。")
    st.code("uv run init_warehouse.py --inspect\nuv run analyze_country.py\nuv run analyze_attribution.py\nuv run inject_eval.py", language="bash")
except duckdb.Error as exc:
    st.error("数据仓库暂时无法读取，请确认建库与归因分析已完成，且没有其他任务正在写入。")
    with st.expander("查看错误详情"):
        st.text(str(exc))
