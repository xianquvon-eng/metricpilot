"""前端回归：报告列变更、市场隔离、筛选边界与跨页上下文。"""
import datetime as dt
from pathlib import Path
import sys

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from metricpilot import dashboard_data as data


@pytest.mark.parametrize('with_drift', [False, True])
def test_evaluation_uses_headers_instead_of_column_positions(with_drift):
    columns = ['#', '类型', '幅度', '起始日', '检测(P0/P1)', '归因·客户', '归因·商品']
    row = ['1', 'pulse', '1.00', '2011-02-14', '✅', '✅', '❌']
    if with_drift:
        columns.insert(5, '漂移(CUSUM)')
        row.insert(5, '·')
    report = '| ' + ' | '.join(columns) + ' |\n| ' + ' | '.join(row) + ' |'
    event = data.parse_eval_table(report).row(0, named=True)
    assert event['detected'] is True
    assert event['cust_ok'] is True
    assert event['prod_ok'] is False
    assert event['drift'] is False
    assert event['start'] == dt.date(2011, 2, 14)


def test_empty_report_retains_schema():
    table = data.parse_eval_table('# 报告尚未生成')
    assert table.is_empty()
    assert table.schema == data.EVAL_SCHEMA


@pytest.fixture
def drill_database(tmp_path, monkeypatch):
    path = tmp_path / 'warehouse.duckdb'
    with duckdb.connect(str(path)) as con:
        con.execute('CREATE TABLE fact_order_item (customer_key BIGINT, product_key VARCHAR, invoice_no VARCHAR, invoice_date DATE, country VARCHAR, revenue_net DOUBLE, units_sold BIGINT)')
        con.execute("INSERT INTO fact_order_item VALUES (1, 'UK', 'a', '2011-09-20', 'United Kingdom', 999, 999), (2, 'DE', 'b', '2011-09-20', 'Germany', 10, 2), (2, 'DE', 'b', '2011-09-20', 'Germany', 20, 3), (2, 'DE', 'c', '2011-09-21', 'Germany', 400, 40), (3, 'FR', 'd', '2011-09-20', 'France', 15, 4)")
        con.execute("CREATE TABLE dim_customer AS SELECT 1::BIGINT customer_key, DATE '2011-09-01' first_order_date UNION ALL SELECT 2, DATE '2011-09-20' UNION ALL SELECT 3, DATE '2011-08-01'")
        con.execute("CREATE TABLE dim_product AS SELECT 'UK' product_key, '英国商品' product_desc UNION ALL SELECT 'DE', '德国商品' UNION ALL SELECT 'FR', '法国商品'")
    assignments = {'德国站': ['Germany'], '大盘': None, '长尾': ['Germany', 'France'], '空实体': []}
    monkeypatch.setattr(data, 'DB_PATH', path)
    monkeypatch.setattr(data, 'load_snapshot', lambda version: (None, None, None, assignments))
    data.load_drilldown.clear()
    yield
    data.load_drilldown.clear()


@pytest.mark.parametrize('metric,expected', [('revenue', 30), ('orders', 1), ('units_sold', 5)])
def test_drilldown_respects_entity_date_and_metric(drill_database, metric, expected):
    customers, products = data.load_drilldown((), '德国站', dt.date(2011, 9, 20), metric)
    assert products['SKU'].to_list() == ['DE']
    assert products['指标值'].to_list() == [expected]
    assert customers['指标值'].to_list() == [expected]
    assert customers['类型'].to_list() == ['新客']


def test_drilldown_supports_market_groups_and_empty_scope(drill_database):
    _, tail = data.load_drilldown((), '长尾', dt.date(2011, 9, 20), 'revenue')
    _, whole = data.load_drilldown((), '大盘', dt.date(2011, 9, 20), 'revenue')
    customers, empty = data.load_drilldown((), '空实体', dt.date(2011, 9, 20), 'revenue')
    assert set(tail['SKU']) == {'DE', 'FR'}
    assert set(whole['SKU']) == {'UK', 'DE', 'FR'}
    assert customers.is_empty() and empty.is_empty()


def test_source_changes_invalidate_cache_key(tmp_path, monkeypatch):
    monkeypatch.setattr(data, 'ROOT', tmp_path)
    monkeypatch.setattr(data, 'DB_PATH', tmp_path / 'warehouse.duckdb')
    monkeypatch.setattr(data, 'REPORT_DIR', tmp_path)
    before = data.source_version()
    (tmp_path / 'metrics.yml').write_text('baseline: 56')
    assert data.source_version() != before
    before = data.source_version()
    (tmp_path / '02_alerts.csv').write_text('date,tier\n2011-01-01,P0')
    assert data.source_version() != before


@pytest.fixture
def app():
    if not (data.DB_PATH.exists() and (data.REPORT_DIR / '02_alerts.csv').exists()):
        pytest.skip('UI 集成验证需要本地数据仓库与报告')
    from streamlit.testing.v1 import AppTest
    return AppTest.from_file(str(ROOT / 'app.py'), default_timeout=30).run()


def select_view(app, key, value):
    next(w for w in app.get('button_group') if w.key == key).set_value(value).run()
    assert not app.exception


def test_all_pages_and_views_render(app):
    assert not app.exception
    for value in ['实体曲线', '实体覆盖']:
        select_view(app, 'overview_view', value)
    app.switch_page('app_pages/alerts.py').run()
    assert not app.exception and not app.error
    select_view(app, 'alerts_view', '事件聚合')
    assert len(app.dataframe[0].value) > 0
    app.switch_page('app_pages/attribution.py').run()
    assert not app.exception and not app.error
    app.selectbox(key='attr_date').set_value(dt.date(2011, 9, 20)).run()
    app.selectbox(key='attr_metric').set_value('revenue').run()
    for value in ['维度分解', '客户与 SKU 下钻', '客单价量率拆分']:
        select_view(app, 'attribution_view', value)
        assert not app.error
    app.switch_page('app_pages/evaluation.py').run()
    assert not app.exception
    for value in ['逐事件结果', '原始报告']:
        select_view(app, 'evaluation_view', value)


def test_clear_tiers_is_empty_instead_of_showing_all(app):
    app.switch_page('app_pages/alerts.py').run()
    app.multiselect(key='alert_tiers').set_value([]).run()
    assert not app.exception
    assert any('没有告警' in item.value for item in app.info)
    assert not app.dataframe


def test_incomplete_date_and_p2_incidents_have_guidance(app):
    app.switch_page('app_pages/alerts.py').run()
    original = app.date_input(key='alert_dates').value
    app.date_input(key='alert_dates').set_value((original[0],)).run()
    assert not app.exception
    assert any('结束日期' in item.value for item in app.info)
    app.date_input(key='alert_dates').set_value(original).run()
    app.multiselect(key='alert_tiers').set_value(['P2']).run()
    select_view(app, 'alerts_view', '事件聚合')
    assert any('没有可归并' in item.value for item in app.info)


def test_alert_to_attribution_preserves_context(app):
    app.switch_page('app_pages/alerts.py').run()
    app.multiselect(key='alert_entities').set_value(['德国站']).run()
    app.multiselect(key='alert_metrics').set_value(['销售件数']).run()
    next(b for b in app.button if b.label == '进入归因分析').click().run()
    assert not app.exception
    assert app.selectbox(key='attr_entity').value == '德国站'
    assert app.selectbox(key='attr_metric').value == 'units_sold'
    assert app.selectbox(key='attr_date').value is not None
    # AppTest needs the destination pinned for subsequent simulated reruns.
    app.switch_page('app_pages/attribution.py').run()
    select_view(app, 'attribution_view', '客户与 SKU 下钻')
    assert len(app.dataframe) == 2


def test_evaluation_matches_current_report(app):
    if not (data.REPORT_DIR / '03_injection_eval.md').exists():
        pytest.skip('评估报告未生成')
    events = data.parse_eval_table((data.REPORT_DIR / '03_injection_eval.md').read_text())
    eligible = events.filter(events['detected'] | events['drift'])
    app.switch_page('app_pages/evaluation.py').run()
    assert not app.exception
    assert app.metric[0].value == f"{events['detected'].sum() / events.height:.0%}"
    assert app.metric[1].value == f"{eligible['cust_ok'].sum() / eligible.height:.0%}"
    assert app.metric[2].value == f"{eligible['prod_ok'].sum() / eligible.height:.0%}"
