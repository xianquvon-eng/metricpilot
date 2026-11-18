from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from metricpilot_v2.config import load_config
from metricpilot_v2.contracts import Observation, QualityStatus
from metricpilot_v2.errors import ContractError, ErrorCode
from metricpilot_v2.preprocessing import prepare_observations
from metricpilot_v2.quality import aggregate_observations, build_calendar, day_start, localize, validate_observations


CONFIG = load_config(Path(__file__).resolve().parents[1] / "configs/demo.yml")
ZONE = ZoneInfo("Europe/London")


def moment(day, hour=0):
    return datetime(2026, 1, day, hour, tzinfo=UTC)


def row(day=5, value=120, **overrides):
    fields = {"dataset_id": "demo", "entity_id": "market_a", "metric_id": "sales",
              "timestamp": moment(day), "available_at": moment(day + 1),
              "value": value, "quality": QualityStatus.OBSERVED}
    fields.update(overrides)
    return Observation(**fields)


def validate(rows, as_of, **bounds):
    dataset = replace(CONFIG.dataset, entities=("market_a",))
    return validate_observations(rows, dataset, (CONFIG.metrics[0],), as_of, **bounds)


def test_calendar_quality_distinguishes_zero_missing_non_trading_and_incomplete():
    dataset = replace(CONFIG.dataset, entities=("market_a",), trading_weekdays=(0, 1, 2, 3, 4),
                      holidays=(date(2026, 1, 6),))
    start, end = date(2026, 1, 5), date(2026, 1, 8)
    assert build_calendar(dataset, start, end) == (
        (start, True), (date(2026, 1, 6), False), (date(2026, 1, 7), True), (end, True),
    )
    result = validate_observations([row(value=0)], dataset,
                                   (CONFIG.metrics[0],), moment(8, 12), start=start, end=date(2026, 1, 9))
    assert [record.quality.value for record in result.observations] == [
        "true_zero", "non_trading", "missing", "partial",
    ]
    assert [record.value for record in result.observations] == [0, None, None, None]
    assert result.quality_report.end == end
    assert result.quality_report.issue_counts == {"AWAITING_DAILY_CLOSE": 1, "MISSING_DAY": 1}


@pytest.mark.parametrize("copies", [
    (row(value=120), row(value=121)),
    (row(value=120, revision_id="r1"), row(value=121, revision_id="r2")),
    (row(value=120, revision_id="r1"), row(value=121, revision_id="r1", available_at=moment(7))),
])
def test_ambiguous_revisions_fail_closed(copies):
    result = validate(copies, moment(8))
    record, = result.observations
    assert (record.quality, record.reason, record.value) == (QualityStatus.INVALID, ErrorCode.DUPLICATE_KEY, None)
    assert result.quality_report.issue_counts == {"DUPLICATE_KEY": 1}


def test_exact_replay_is_idempotent_but_auditable():
    first = row(revision_id="r1")
    second = row(value=130, revision_id="r2", available_at=moment(7))
    result = validate([second, first, second], moment(8))
    assert result.observations == (second,)
    assert result.quality_report.issue_counts == {"EXACT_REPLAY": 1}
    assert validate([first, second], moment(6)).observations == (first,)


def test_conflicting_calendar_and_claimed_early_complete_yield_invalid():
    dataset = replace(CONFIG.dataset, entities=("market_a",), holidays=(date(2026, 1, 6),))
    first = row(5, available_at=moment(5, 12))
    holiday = row(6)
    result = validate_observations([holiday, first], dataset, (CONFIG.metrics[0],), moment(8))
    assert [record.reason for record in result.observations] == [ErrorCode.INVALID_TIME, ErrorCode.INVALID_QUALITY]


def test_dst_time_resolution_and_next_local_day():
    assert day_start(date(2026, 3, 30), ZONE) - day_start(date(2026, 3, 29), ZONE) == timedelta(hours=23)
    for wall_time in (datetime(2026, 3, 29, 1, 30), datetime(2026, 10, 25, 1, 30)):
        with pytest.raises(ContractError, match="ambiguous or nonexistent"):
            localize(wall_time, ZONE, "source")


def test_metric_range_and_off_frequency_are_reported_without_a_score():
    result = validate([row(value=-1), row(7, timestamp=moment(7, 1))], moment(9),
                      start=date(2026, 1, 5), end=date(2026, 1, 7))
    assert result.observations[0].reason is ErrorCode.INVALID_VALUE
    assert result.observations[-1].quality is QualityStatus.MISSING
    assert result.quality_report.issue_counts["UNSUPPORTED_FREQUENCY"] == 1


def test_identity_retains_raw_partial_but_never_emits_it_as_model_input():
    confirmed = row(value=120)
    partial = row(7, 25, quality=QualityStatus.PARTIAL, available_at=moment(7, 12))
    future = row(8)
    output = prepare_observations([confirmed, partial, future], moment(7, 13))
    assert len(output) == 2
    assert (output[0].original_value, output[0].transformed_value) == (120, 120)
    assert (output[1].original_value, output[1].transformed_value) == (25, None)
    assert {record.transform_version for record in output} == {"identity-v1"}


def test_disjoint_additive_aggregate_fails_closed_for_incomplete_members():
    first = row(value=120)
    other = row(value=60, entity_id="market_b")
    metric = CONFIG.metrics[0]
    assert aggregate_observations([first, other], metric, entity_id="all").value == 180
    gap = replace(other, quality=QualityStatus.MISSING, value=None)
    result = aggregate_observations([first, gap], metric, entity_id="all")
    assert (result.quality, result.value) == (QualityStatus.PARTIAL, None)
    with pytest.raises(ContractError, match="same|share"):
        aggregate_observations([first, row(day=6, entity_id="market_b")], metric, entity_id="all")
