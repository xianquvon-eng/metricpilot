from dataclasses import replace
from datetime import UTC, date, datetime
import json
from pathlib import Path
import subprocess
import sys

import pytest

from metricpilot_v2.adapters import csv_series, retail
from metricpilot_v2.config import load_config
from metricpilot_v2.contracts import QualityStatus
from metricpilot_v2.errors import ContractError, ErrorCode
from metricpilot_v2.quality import aggregate_observations


ROOT = Path(__file__).resolve().parents[1]


def cutoff(value):
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def at(rows, day, entity, metric):
    return next(row for row in rows if row.timestamp.date() == date.fromisoformat(day)
                and row.entity_id == entity and row.metric_id == metric)


@pytest.fixture
def long_config():
    config = load_config(ROOT / "configs/demo.yml")
    dataset = replace(
        config.dataset, source="tests/fixtures/s3_daily_long.csv", entities=("north", "south"),
        field_mapping={
            "timestamp": "day", "entity_id": "territory", "metric_id": "measure",
            "value": "reading", "available_at": "received", "quality": "state", "revision_id": "change",
            "sales_amount": "sales_part", "order_count": "invoice_part",
        },
    )
    return replace(config, dataset=dataset)


def test_renamed_long_columns_use_same_contract_and_ratio_of_sums(long_config):
    result = csv_series.load_observations(long_config, cutoff("2026-01-07T05:00:00"))
    day_rows = [row for row in result.observations if row.metric_id == "avg_ticket"]
    total = aggregate_observations(day_rows, long_config.metrics[1], entity_id="all")
    assert (total.numerator, total.denominator, total.value) == (180, 14, 180 / 14)
    assert result.quality_report.visible_source_rows == 5
    assert result.quality_report.issue_counts == {"EXACT_REPLAY": 1}


def test_historical_revisions_and_partial_records_are_selected_causally(long_config):
    late = csv_series.load_observations(long_config, cutoff("2026-01-08T09:00:00"))
    early = csv_series.load_observations(long_config, cutoff("2026-01-07T10:00:00"))
    day = "2026-01-05"
    assert at(early.observations, day, "north", "sales").value == 120
    assert at(late.observations, day, "north", "sales").value == 125
    partial = at(early.observations, "2026-01-07", "north", "sales")
    assert (partial.quality, partial.value) == (QualityStatus.PARTIAL, 5)
    assert at(late.observations, "2026-01-07", "north", "sales").value == 20
    assert len({row.key for row in late.observations}) == len(late.observations)


def test_wide_locale_format_derived_ratio_zero_and_zero_denominator():
    config = load_config(ROOT / "configs/datasets/csv_wide_demo.yml")
    result = csv_series.load_observations(config, cutoff("2026-01-09T00:00:00"),
                                          start=date(2026, 1, 5), end=date(2026, 1, 8))
    sales = at(result.observations, "2026-01-05", "shop_east", "sales")
    ratio = at(result.observations, "2026-01-05", "shop_east", "avg_ticket")
    assert sales.value == 1200.50
    assert (ratio.numerator, ratio.denominator, ratio.value) == (1200.50, 10, 120.05)
    zero = at(result.observations, "2026-01-06", "shop_east", "sales")
    invalid = at(result.observations, "2026-01-06", "shop_east", "avg_ticket")
    assert (zero.quality, zero.value) == (QualityStatus.TRUE_ZERO, 0)
    assert (invalid.quality, invalid.value, invalid.denominator, invalid.reason) == (
        QualityStatus.INVALID, None, 0, ErrorCode.INVALID_DENOMINATOR,
    )
    assert at(result.observations, "2026-01-07", "shop_east", "sales").quality is QualityStatus.MISSING
    assert result.quality_report.issue_counts["INVALID_DENOMINATOR"] == 1


def test_invalid_future_payload_cannot_change_earlier_snapshot(long_config, tmp_path):
    source = tmp_path / "source.csv"
    content = long_config.input_path.read_text()
    source.write_text(content)
    config = replace(long_config, root=tmp_path, dataset=replace(long_config.dataset, source=source.name))
    as_of = cutoff("2026-01-07T00:00:00")
    original = csv_series.load_observations(config, as_of)
    source.write_text(content + "2026-01-05,north,sales,bad,2026-01-09T00:00:00Z,observed,r3,,\n")
    assert csv_series.load_observations(config, as_of) == original
    later = csv_series.load_observations(config, cutoff("2026-01-09T00:00:00"))
    record = at(later.observations, "2026-01-05", "north", "sales")
    assert (record.quality, record.revision_id, record.reason) == (QualityStatus.INVALID, "r3", ErrorCode.INVALID_VALUE)


def test_missing_header_and_row_shape_fail_at_the_correct_level(long_config, tmp_path):
    source = tmp_path / "source.csv"
    header = long_config.input_path.read_text().splitlines()[0]
    config = replace(long_config, root=tmp_path, dataset=replace(long_config.dataset, source=source.name))
    source.write_text(header.replace(",received", "") + "\n")
    with pytest.raises(ContractError, match="missing mapped columns: received"):
        csv_series.load_observations(config, cutoff("2026-01-07T00:00:00"))
    source.write_text(header + "\n2026-01-05,north,sales,120,2026-01-06T00:00:00Z\n")
    invalid = csv_series.load_observations(config, cutoff("2026-01-07T00:00:00"))
    assert invalid.quality_report.issue_counts["INVALID_OBSERVATION"] == 1
    assert at(invalid.observations, "2026-01-05", "north", "sales").quality is QualityStatus.INVALID


def test_malformed_local_date_and_numeric_grouping_are_reported(tmp_path):
    config = load_config(ROOT / "configs/datasets/csv_wide_demo.yml")
    source = tmp_path / "source.csv"
    source.write_text("日期;门店;销售金额;订单数\n01/XX/2026;shop_east;120,00;2\n05/01/2026;shop_east;12.00,50;2\n")
    config = replace(config, root=tmp_path, dataset=replace(config.dataset, source=source.name))
    result = csv_series.load_observations(config, cutoff("2026-01-07T00:00:00"))
    counts = result.quality_report.issue_counts
    assert counts["INVALID_TIME"] == 1 and counts["INVALID_VALUE"] == 2
    assert {issue.line for issue in result.quality_report.issue_examples if issue.code.startswith("INVALID")} == {2, 3}


@pytest.fixture
def retail_config():
    config = load_config(ROOT / "configs/datasets/retail.yml")
    dataset = replace(config.dataset, source="tests/fixtures/s3_retail.csv",
                      entities=("all_markets", "United Kingdom", "France", "Iceland"),
                      field_mapping={**config.dataset.field_mapping, "currency": "Currency"})
    return replace(config, dataset=dataset, retail=replace(config.retail, partial_dates=(date(2026, 1, 6),)))


def test_retail_total_recomputes_distinct_keys_refunds_and_ratio_components(retail_config):
    result = retail.load_observations(retail_config, cutoff("2026-01-07T00:00:00"))
    rows = result.observations

    def total(metric):
        return at(rows, "2026-01-05", "all_markets", metric)

    assert total("positive_quantity_revenue_gbp").value == 82
    assert total("units_sold").value == 8
    assert total("units_returned").value == 2
    assert total("unique_known_customers").value == 2
    assert total("orders_distinct_invoice").value == 4
    ticket = total("avg_ticket_ratio")
    assert (ticket.numerator, ticket.denominator, ticket.value) == (82, 4, 20.5)
    returns = total("return_rate_ratio")
    assert (returns.numerator, returns.denominator, returns.value) == (2, 10, 0.2)
    orders = [row for row in rows if row.entity_id != "all_markets" and row.metric_id == "orders_distinct_invoice"
              and row.timestamp.date() == date(2026, 1, 5)]
    assert sum(row.value for row in orders) == 5
    # Same customer appears in two markets. Summing local distinct counts would overstate it.
    assert sum(row.value for row in rows if row.metric_id == "unique_known_customers"
               and row.entity_id != "all_markets" and row.timestamp.date() == date(2026, 1, 5)) == 3
    with pytest.raises(ContractError, match="raw keys"):
        aggregate_observations(orders, retail_config.metrics[3], entity_id="all")
    assert result.quality_report.issue_counts == {"GUEST_LINE": 2, "NONPOSITIVE_UNIT_PRICE": 1, "RETURN_LINE": 1}


def test_retail_partial_and_wrong_currency_are_not_treated_as_normal(retail_config):
    early = retail.load_observations(retail_config, cutoff("2026-01-05T23:00:00"),
                                     start=date(2026, 1, 5), end=date(2026, 1, 5))
    assert early.quality_report.visible_source_rows == 0
    assert set(early.quality_report.quality_counts) == {"partial"}
    late = retail.load_observations(retail_config, cutoff("2026-01-09T00:00:00"))
    rows = late.observations
    metric = "positive_quantity_revenue_gbp"
    assert at(rows, "2026-01-06", "France", metric).quality is QualityStatus.PARTIAL
    assert at(rows, "2026-01-07", "all_markets", metric).quality is QualityStatus.MISSING
    assert at(rows, "2026-01-08", "all_markets", metric).quality is QualityStatus.INVALID
    assert late.quality_report.issue_counts["INVALID_VALUE"] == 1


def test_retail_rejects_unsupported_unkeyed_aggregation(retail_config):
    wrong = replace(retail_config.metrics[5], aggregation="ratio_of_sums")
    config = replace(retail_config, metrics=(wrong,))
    with pytest.raises(ContractError, match="supported raw retail metric"):
        retail.load_observations(config, cutoff("2026-01-09T00:00:00"))



def test_cli_surfaces_import_findings_and_keeps_stdout_as_json():
    result = subprocess.run([sys.executable, "tools/check_s3.py"], cwd=ROOT, check=True,
                            capture_output=True, text=True)
    report = json.loads(result.stdout)["quality_report"]
    assert report["quality_counts"]["invalid"] == 1
    assert "[S3 导入检查]" in result.stderr
    assert "无效 1 条" in result.stderr and "缺失 6 条" in result.stderr
    assert "INVALID_DENOMINATOR 1" in result.stderr and "CSV 第 4 行" in result.stderr
