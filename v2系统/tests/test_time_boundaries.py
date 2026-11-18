from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from metricpilot_v2.calibration import CalibrationSpec, fit_calibration
from metricpilot_v2.config import BaselineSpec, load_config
from metricpilot_v2.contracts import HistoryUpdate, Observation, QualityStatus
from metricpilot_v2.detectors.base import replay_observations
from metricpilot_v2.detectors.seasonal_mad import SeasonalMAD
from metricpilot_v2.errors import ContractError, ErrorCode
from metricpilot_v2.quality import day_start, next_day_start


CONFIG = load_config(Path(__file__).resolve().parents[1] / "configs/demo.yml")
ZONE = ZoneInfo("Europe/London")
START = date(2026, 1, 5)


def moment(week):
    return day_start(START + timedelta(weeks=week), ZONE)


def obs(week, value=100, **changes):
    day = START + timedelta(weeks=week)
    values = dict(dataset_id="demo", entity_id="market_a", metric_id="sales", timestamp=day_start(day, ZONE),
                  available_at=next_day_start(day, ZONE), value=value, quality=QualityStatus.OBSERVED)
    values.update(changes)
    return Observation(**values)


def detector(window=7, policy=HistoryUpdate.ALL_ELIGIBLE, *, dataset=None, metrics=None):
    return SeasonalMAD(dataset or CONFIG.dataset, metrics or CONFIG.metrics,
                       BaselineSpec(window, 1, 1, 0), data_version="test-data", config_version="test-config",
                       history_update=policy)


def test_future_revision_and_value_cannot_change_earlier_batch_scores():
    original = obs(0, revision_id="r1")
    later = obs(0, 500, revision_id="r2", available_at=moment(1) + timedelta(days=2))
    future = obs(2, 700)
    target = obs(1, 120)
    expected = replay_observations(detector(14), (original, target), as_of=target.available_at)
    result = replay_observations(detector(14), (future, later, target, original), as_of=target.available_at)
    assert result == expected
    assert result[-1].result.baseline == 100


def test_preloaded_revisions_respect_cutoff_and_later_invalid_record_supersedes_old():
    d = detector(14)
    earlier = obs(0, revision_id="r1")
    revised = obs(0, 200, revision_id="r2", available_at=moment(1) + timedelta(days=2))
    invalid = obs(0, None, quality=QualityStatus.INVALID, reason=ErrorCode.INVALID_VALUE,
                  revision_id="r3", available_at=moment(1) + timedelta(days=3))
    target = obs(1, 120)
    d.fit([earlier, revised, invalid], as_of=invalid.available_at)
    assert d.score(target).result.baseline == 100
    assert d.score(target, as_of=revised.available_at).result.baseline == 200
    assert d.score(target, as_of=invalid.available_at).result.reason is ErrorCode.INSUFFICIENT_HISTORY
    with pytest.raises(ContractError, match="before observation availability"):
        d.score(target, as_of=moment(1))


def test_fit_does_not_load_arrivals_after_requested_cutoff():
    d = detector(14)
    old = obs(0, revision_id="r1")
    revision = obs(0, 200, revision_id="r2", available_at=moment(1) + timedelta(days=2))
    d.fit([old, revision], as_of=old.available_at)
    assert d.score(obs(1), as_of=revision.available_at).result.baseline == 100


def test_batch_is_equal_to_arrival_order_stepwise_and_replay_deduplicates_identical_arrivals():
    delayed = obs(0, available_at=obs(1).available_at)
    target = obs(1, 120)
    cutoff = target.available_at
    result = replay_observations(detector(), [target, delayed, delayed], as_of=cutoff)
    online = detector()
    detections = []
    for row in [delayed, target]:
        detection = online.score(row)
        online.update(detection)
        detections.append(detection)
    assert result == tuple(detections)
    assert result[-1].result.baseline == 100
    assert result[-1].result.score == 20


def test_same_timestamp_observation_is_excluded_even_after_update_and_revisions_are_checked():
    d = detector()
    target = obs(1, 900, revision_id="r1")
    prior = obs(0, 100)
    d.fit([prior, target], as_of=target.available_at)
    assert d.score(target).result.baseline == 100
    conflict = replace(target, value=300, revision_id="r2")
    with pytest.raises(ContractError, match="same-time"):
        replay_observations(detector(), [target, conflict], as_of=target.available_at)


def test_scope_isolation_and_metric_entity_rename_preserve_scores():
    both = [obs(0, 100), obs(1, 120),
            obs(0, 700, entity_id="market_b"), obs(1, 710, entity_id="market_b")]
    joined = replay_observations(detector(), both, as_of=obs(1).available_at)
    separate = replay_observations(detector(), both[:2], as_of=obs(1).available_at)
    assert tuple(item for item in joined if item.result.observation.entity_id == "market_a") == separate
    assert [item.result.score for item in joined if item.result.valid] == [20, 10]
    renamed = [replace(row, entity_id="store", metric_id="cash") for row in both[:2]]
    d = detector(dataset=replace(CONFIG.dataset, entities=("store",)),
                 metrics=(replace(CONFIG.metrics[0], metric_id="cash"),))
    assert replay_observations(d, renamed, as_of=obs(1).available_at)[-1].result.score == 20
    with pytest.raises(ContractError, match="unknown dataset"):
        d.score(replace(renamed[1], dataset_id="unrelated"))


def test_56_local_days_crossing_dst_include_boundary_despite_shifted_utc_hour():
    oldest = date(2026, 3, 2)
    days = [oldest + timedelta(weeks=i) for i in range(9)]
    rows = [replace(obs(0), timestamp=day_start(day, ZONE), available_at=next_day_start(day, ZONE))
            for day in days]
    assert rows[-1].timestamp.hour == 23 and rows[0].timestamp.hour == 0
    last = replay_observations(detector(56), rows, as_of=rows[-1].available_at)[-1]
    assert last.evidence.window_start == oldest
    assert last.evidence.sample_count == 8
    assert last.result.score == 0


def calibrate():
    first = obs(0)
    normal = obs(1, 103)
    cal_start = START + timedelta(weeks=1)
    cal_end = cal_start + timedelta(days=1)
    freeze = day_start(cal_end, ZONE)
    cal_score = replay_observations(detector(), [first, normal], as_of=freeze)[-1]
    spec = CalibrationSpec(0.99, 1)
    threshold = fit_calibration([cal_score], start=cal_start, end=cal_end,
                                frozen_at=freeze, timezone="Europe/London", spec=spec)
    return first, normal, cal_score, threshold


def test_calibration_uses_only_visible_scores_in_the_half_open_span_and_reproducible_version():
    first, normal, score, reference = calibrate()
    amended = replace(normal, value=999, revision_id="r2", available_at=reference.frozen_at + timedelta(days=1))
    future = obs(2, 500)
    d = detector()
    d.fit([first, normal], as_of=reference.frozen_at)
    results = [d.score(future), d.score(amended), score, score]
    fitted = fit_calibration(results, start=reference.start, end=reference.end, frozen_at=reference.frozen_at,
                             timezone=reference.timezone, spec=reference.spec)
    assert fitted == reference
    assert fitted.entries[0].sample_count == 1 and fitted.entries[0].threshold == 3
    assert fitted.apply(d.score(obs(2, 107))).candidate is True
    assert fitted.apply(d.score(obs(2, 106))).candidate is False
    assert fitted.apply(d.score(amended)).calibration_reason is ErrorCode.OUTSIDE_CALIBRATION_USE


def test_threshold_unavailable_reasons_are_distinct_from_zero_scores_and_guard_freeze():
    first, normal, score, reference = calibrate()
    sparse = fit_calibration([score], start=reference.start, end=reference.end, frozen_at=reference.frozen_at,
                             timezone=reference.timezone, spec=CalibrationSpec(min_scores=2))
    d = detector()
    d.fit([first, normal], as_of=reference.frozen_at)
    report = sparse.apply(d.score(obs(2, 103)))
    assert report.result.score == 0 and report.candidate is None
    assert report.calibration_reason is ErrorCode.INSUFFICIENT_CALIBRATION
    with pytest.raises(ContractError, match="not yet frozen"):
        reference.apply(d.score(first))
    with pytest.raises(ContractError, match="nonempty calibration period"):
        fit_calibration([score], start=reference.start, end=reference.end,
                        frozen_at=reference.frozen_at - timedelta(seconds=1), timezone=reference.timezone)


def test_excluding_candidates_changes_future_history_without_changing_first_score():
    first, normal, _, frozen = calibrate()
    warm = [first, normal]
    spike = obs(2, 200)
    next_week = obs(3, 103)
    reports = []
    for policy in HistoryUpdate:
        d = detector(policy=policy)
        d.fit(warm, as_of=frozen.frozen_at)
        reports.append(replay_observations(d, [spike, next_week], as_of=next_week.available_at, calibration=frozen))
    inclusive, filtered = reports
    assert inclusive[0].candidate is filtered[0].candidate is True
    assert inclusive[0].result.score == filtered[0].result.score == 97
    assert inclusive[1].result.baseline == 200
    assert filtered[1].result.reason is ErrorCode.INSUFFICIENT_HISTORY


def test_nearest_rank_calibration_is_independent_per_series_and_honors_direction():
    warm = [obs(0), obs(0, 200, entity_id="market_b")]
    calibration_rows = [
        obs(1, 101), obs(2, 104), obs(3, 112),
        obs(1, 210, entity_id="market_b"), obs(2, 230, entity_id="market_b"),
        obs(3, 270, entity_id="market_b"),
    ]
    metrics = (replace(CONFIG.metrics[0], monitor_direction="up"), CONFIG.metrics[1])
    d = detector(metrics=metrics)
    start, end = START + timedelta(weeks=1), START + timedelta(weeks=4)
    freeze = day_start(end, ZONE)
    d.fit(warm, as_of=day_start(start, ZONE))
    native = replay_observations(d, calibration_rows, as_of=freeze)
    threshold = fit_calibration(native, start=start, end=end, frozen_at=freeze, timezone="Europe/London",
                                spec=CalibrationSpec(0.5, 3))
    assert [(entry.sample_count, entry.threshold) for entry in threshold.entries] == [(3, 3), (3, 20)]
    down = threshold.apply(d.score(obs(4, 12)))
    assert down.result.score == 100 and down.candidate is False
    at_threshold = threshold.apply(d.score(obs(4, 115)))
    assert at_threshold.result.score == 3 and at_threshold.candidate is False
    over = threshold.apply(d.score(obs(4, 116)))
    assert over.result.score == 4 and over.candidate is True
    assert over.result.versions.calibration == threshold.version


def test_late_arrival_updates_future_windows_but_never_rewrites_prior_score():
    original = obs(0, 100, revision_id="r1")
    first_target = obs(1, 130)
    corrected = obs(0, 180, revision_id="r2", available_at=first_target.available_at + timedelta(days=2))
    last_target = obs(2, 155)
    d = detector(14)
    actual = replay_observations(d, [last_target, corrected, original, first_target], as_of=last_target.available_at)
    assert actual[1].result.baseline == 100
    assert actual[3].result.baseline == 155
    assert d.score(first_target) == actual[1]



def test_configured_history_policy_is_applied_by_default_and_versioned(tmp_path):
    content = (CONFIG.root / "configs/demo.yml").read_text()
    config_path = tmp_path / "with_policy.yml"
    config_path.write_text(content.replace("  min_history: 8", "  min_history: 8\n  history_update: exclude_candidates"))
    config = load_config(config_path, root=tmp_path)
    assert config.config_version != CONFIG.config_version
    d = SeasonalMAD(config.dataset, config.metrics, config.baseline,
                    data_version="test-data", config_version=config.config_version)
    assert d.history_update is HistoryUpdate.EXCLUDE_CANDIDATES
    config_path.write_text(content.replace("  min_history: 8", "  min_history: 8\n  history_update: all_eligible"))
    assert load_config(config_path, root=tmp_path).config_version == CONFIG.config_version
