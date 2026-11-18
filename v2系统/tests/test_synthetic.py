from dataclasses import replace
from datetime import date, timedelta
import json
from itertools import islice
from pathlib import Path

import pytest

from metricpilot_v2.contracts import ChangeDirection, QualityStatus
from metricpilot_v2.errors import ContractError
from metricpilot_v2.synthetic import InjectionSpec, SeriesSpec, generate_series, inject_events, iter_protocol_cases


START = date(2026, 1, 5)
SALES = ("synthetic_daily", "market_a", "volume")
RATIO = ("synthetic_daily", "market_b", "avg_ticket")


def test_seeded_noise_is_reproducible_and_normal_truth_is_explicit():
    spec = SeriesSpec(SALES, START, 112, relative_noise_sigma=0.02)
    first = generate_series(spec, 101)
    assert first == generate_series(spec, 101)
    assert first.observations != generate_series(spec, 102).observations
    assert len(first.point_truth) == 112
    assert all(label.direction is ChangeDirection.FLAT for label in first.point_truth)
    assert isinstance(first.observations[0].value, float)
    assert all(row.value > 0 for row in first.observations)


def test_weekly_and_constant_controls_are_distinct():
    spec = SeriesSpec(SALES, START, 14)
    normal = generate_series(spec, 101)
    weekly = generate_series(replace(spec, profile="weekly_seasonal"), 101)
    assert [row.value for row in normal.observations] == [100] * 14
    assert [row.value for row in weekly.observations[:7]] == [row.value for row in weekly.observations[7:]]
    assert len({row.value for row in weekly.observations}) > 1


@pytest.mark.parametrize(("kind", "effect", "expected"), [
    ("pulse", -0.5, [-50]),
    ("step", 0.3, [30, 30, 30]),
    ("trend", 0.1, [10, 21, 33.1]),
    ("trend", -0.1, [-10, -19, -27.1]),
])
def test_actual_injection_trajectory_and_unchanged_original(kind, effect, expected):
    source = generate_series(SeriesSpec(SALES, START, 10), 101)
    offset = 2
    event = InjectionSpec("event", SALES, kind, START + timedelta(days=offset), len(expected), effect)
    result = inject_events(source.observations, [event])
    changes = result.events[0].changes
    assert [item.actual_delta for item in changes] == pytest.approx(expected)
    assert [item.original_value for item in changes] == [100] * len(expected)
    assert [row.value for row in source.observations] == [100] * 10
    assert result.observations[:offset] == source.observations[:offset]
    assert result.observations[offset + len(expected):] == source.observations[offset + len(expected):]
    for item, row in zip(changes, result.observations[offset:]):
        assert item.injected_value == row.value
        assert item.actual_delta == row.value - item.original_value
        assert row.available_at == source.observations[offset + item.day_offset].available_at


def test_calendar_is_preserved_and_trend_uses_calendar_day_offsets():
    spec = SeriesSpec(SALES, START, 10, holidays=(START + timedelta(days=1),))
    source = generate_series(spec, 101)
    result = inject_events(source.observations, [InjectionSpec("e", SALES, "trend", START, 3, 0.1)])
    event = result.events[0]
    assert [item.day_offset for item in event.changes] == [0, 2]
    assert [item.actual_delta for item in event.changes] == pytest.approx([10, 33.1])
    assert event.skipped_non_trading == spec.holidays
    assert result.observations[1] == source.observations[1]
    assert result.point_truth[1].direction is ChangeDirection.FLAT
    assert result.observations[1].quality is QualityStatus.NON_TRADING


def test_ratio_injection_changes_numerator_and_stays_isolated_by_scope():
    additive = generate_series(SeriesSpec(SALES, START, 4), 101)
    ratio = generate_series(SeriesSpec(RATIO, START, 4, level=12, ratio_denominator=20), 101)
    records = additive.observations + ratio.observations
    event = InjectionSpec("e", RATIO, "pulse", START, 1, 0.5, affected_dimensions=(("region", "north"),))
    result = inject_events(records, [event])
    assert result.observations[:4] == additive.observations
    row = result.observations[4]
    assert (row.numerator, row.denominator, row.value) == (360, 20, 18)
    assert result.events[0].changes[0].original_numerator == 240
    assert result.events[0].truth.scope == RATIO
    assert result.events[0].parameters.affected_dimensions == (("region", "north"),)
    assert not hasattr(row, "event_id") and not hasattr(row, "relative_effect")


def test_local_availability_follows_midnight_across_dst():
    spec = SeriesSpec(SALES, date(2026, 3, 29), 2, timezone="Europe/London")
    row = generate_series(spec, 101).observations[0]
    assert row.available_at - row.timestamp == timedelta(hours=23)
    assert row.available_at.hour == 23


def test_rejects_overlapping_windows_and_missing_or_nontrading_pulse():
    spec = SeriesSpec(SALES, START, 3, holidays=(START + timedelta(days=1),))
    records = generate_series(spec, 101).observations
    pulse = InjectionSpec("a", SALES, "pulse", START, 1, 0.5)
    with pytest.raises(ContractError, match="overlapping"):
        inject_events(records, [pulse, replace(pulse, event_id="b")])
    with pytest.raises(ContractError, match="no daily record"):
        inject_events(records[1:], [pulse])
    with pytest.raises(ContractError, match="no eligible trading days"):
        inject_events(records, [replace(pulse, start=START + timedelta(days=1))])


def test_protocol_matrix_keeps_splits_controls_and_injection_windows_separate():
    root = Path(__file__).resolve().parents[1]
    protocol = json.loads((root / "configs/s0_protocol.json").read_text())
    for split, expected_offset, expected_seed in (("development", 280, 101), ("confirmation", 392, 2001)):
        control, first_pulse, *_ = islice(iter_protocol_cases(protocol, split, start=START), 12)
        assert control.normal.seed == expected_seed
        assert control.injection is None
        assert len(first_pulse.observations) == 560
        event = first_pulse.injection.events[0]
        assert event.parameters.start == START + timedelta(days=expected_offset)
        assert first_pulse.normal is control.normal
        assert first_pulse.evaluation_start < event.parameters.start <= first_pulse.evaluation_end
        assert control.scenario_id != first_pulse.scenario_id
        assert first_pulse.observations[0] == control.observations[0]
