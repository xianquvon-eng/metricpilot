from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from metricpilot_v2.config import BaselineSpec, load_config
from metricpilot_v2.contracts import ChangeDirection, Observation, QualityStatus
from metricpilot_v2.detectors.base import replay_observations
from metricpilot_v2.detectors.seasonal_mad import SeasonalMAD
from metricpilot_v2.errors import ErrorCode
from metricpilot_v2.quality import day_start, next_day_start
from metricpilot_v2.synthetic import SeriesSpec, generate_series


CONFIG = load_config(Path(__file__).resolve().parents[1] / "configs/demo.yml")
ZONE = ZoneInfo("Europe/London")
MONDAY = date(2026, 1, 5)


def detector(spec=None, *, metrics=None, dataset=None):
    return SeasonalMAD(dataset or CONFIG.dataset, metrics or CONFIG.metrics, spec or CONFIG.baseline,
                       data_version="test-data", config_version="test-config")


def obs(weeks, value, **changes):
    day = MONDAY + timedelta(weeks=weeks)
    fields = {
        "dataset_id": "demo", "entity_id": "market_a", "metric_id": "sales",
        "timestamp": day_start(day, ZONE), "available_at": next_day_start(day, ZONE),
        "value": value, "quality": QualityStatus.TRUE_ZERO if value == 0 else QualityStatus.OBSERVED,
    }
    fields.update(changes)
    return Observation(**fields)


def test_score_reports_sample_dates_robust_scale_and_direction_before_update():
    d = detector(BaselineSpec(21, 3, 0.01, 0))
    results = replay_observations(d, [obs(0, 100), obs(1, 90), obs(2, 110), obs(3, 130)], as_of=obs(3, 0).available_at)
    assert all(item.result.reason is ErrorCode.INSUFFICIENT_HISTORY for item in results[:3])
    item = results[-1]
    assert item.result.baseline == 100
    assert item.result.scale == pytest.approx(14.826)
    assert item.result.score == pytest.approx(30 / 14.826)
    assert item.result.direction is ChangeDirection.UP
    assert item.evidence.signed_delta == 30 and item.evidence.relative_delta == 0.3
    assert (item.evidence.sample_count, item.evidence.oldest_day, item.evidence.newest_day,
            item.evidence.history_span_days) == (3, MONDAY, MONDAY + timedelta(days=14), 14)
    assert item.evidence.window_start == MONDAY


def test_real_calendar_window_does_not_extend_past_oldest_day_when_missing():
    d = detector()
    history = [obs(i, 100) for i in range(-1, 8) if i != 2]
    history += [obs(2, 100, quality=QualityStatus.PARTIAL)]
    target = obs(8, 130)
    result = replay_observations(d, history + [target], as_of=target.available_at)[-1]
    assert result.evidence.sample_count == 7
    assert result.evidence.window_start == MONDAY
    assert result.result.reason is ErrorCode.INSUFFICIENT_HISTORY
    assert result.result.score is None


def test_ratio_reference_uses_component_medians_and_mad_of_observed_ratios():
    d = detector(BaselineSpec(21, 3, 0.01, 0))

    def ratio(i, n, d):
        return obs(i, n / d, metric_id="avg_ticket", numerator=n, denominator=d)

    history = [ratio(0, 100, 10), ratio(1, 100, 1), ratio(2, 10, 2)]
    target = ratio(3, 120, 2)
    d.fit(history, as_of=target.available_at)
    score = d.score(target)
    assert (score.evidence.numerator_reference, score.evidence.denominator_reference) == (100, 2)
    assert score.evidence.raw_mad == 5
    assert score.result.baseline == 50
    assert score.result.score == pytest.approx(10 / (1.4826 * 5))


@pytest.mark.parametrize(("center", "value", "absolute", "relative", "expected_scale", "expected_score"), [
    (0, 5, 2, 0.05, 2, 2.5),
    (-10, -15, 0, 0.2, 2, 2.5),
    (100, 100, 0.01, 0.05, 5, 0),
    (0, 0, 0, 0.05, None, None),
])
def test_zero_negative_and_constant_history_use_explicit_floors(
    center, value, absolute, relative, expected_scale, expected_score,
):
    metric = replace(CONFIG.metrics[0], minimum=None)
    d = detector(BaselineSpec(7, 1, absolute, relative), metrics=(metric,))
    target = obs(1, value)
    d.fit([obs(0, center)], as_of=target.available_at)
    score = d.score(target)
    assert score.result.baseline == center
    assert score.result.scale == expected_scale
    assert score.result.score == expected_score
    assert score.result.reason is (ErrorCode.DEGENERATE_SCALE if expected_score is None else None)
    if center == 0:
        assert score.evidence.relative_delta is None


def test_periodic_normal_points_are_flat_even_when_neighbouring_days_differ():
    rows = generate_series(SeriesSpec(("demo", "market_a", "sales"), MONDAY, 70,
                                     timezone="Europe/London", profile="weekly_seasonal"), 101).observations
    results = replay_observations(detector(), rows, as_of=rows[-1].available_at)
    assert len({row.value for row in rows[:7]}) > 1
    assert [x.result.score for x in results[56:]] == [0] * 14


@pytest.mark.parametrize("status", [QualityStatus.MISSING, QualityStatus.PARTIAL, QualityStatus.NON_TRADING])
def test_incomplete_quality_returns_reason_and_does_not_train(status):
    d = detector(BaselineSpec(7, 1))
    bad = obs(1, None, quality=status)
    after = obs(2, 100)
    result = replay_observations(d, [obs(0, 100), bad, after], as_of=after.available_at)
    assert result[1].result.reason is ErrorCode.INVALID_QUALITY
    assert result[2].result.reason is ErrorCode.INSUFFICIENT_HISTORY
