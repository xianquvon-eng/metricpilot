from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from metricpilot_v2.config import load_config
from metricpilot_v2.contracts import (
    AttributionResult, Incident, Observation, ScoreResult, Versions,
    to_dict, validate_metric_value, validate_observation_batch,
)
from metricpilot_v2.errors import ContractError, ErrorCode
from tools.check_demo import read_fixture


ROOT = Path(__file__).resolve().parents[1]
START = datetime(2026, 1, 5, tzinfo=UTC)
AVAILABLE = START + timedelta(days=1)
VERSIONS = Versions("fixture-v1", "config-s1", "test-only", "not-calibrated")


def observation(**changes):
    fields = dict(dataset_id="demo", entity_id="market_a", metric_id="sales",
                  timestamp=START, available_at=AVAILABLE, value=120, quality="observed")
    fields.update(changes)
    return Observation(**fields)


def test_four_row_fixture_preserves_ratio_components_and_business_units():
    config = load_config(ROOT / "configs/demo.yml")
    rows = read_fixture(config)
    assert len(rows) == 4
    assert {row.entity_id for row in rows} == {"market_a", "market_b"}
    assert {row.metric_id for row in rows} == {"sales", "avg_ticket"}
    ratio_rows = [row for row in rows if row.metric_id == "avg_ticket"]
    assert sum(row.value for row in rows if row.metric_id == "sales") == 180
    assert sum(row.numerator for row in ratio_rows) / sum(row.denominator for row in ratio_rows) == pytest.approx(180 / 14)
    assert sum(row.value for row in ratio_rows) / 2 != pytest.approx(180 / 14)
    assert config.metrics[0].unit == "GBP"


def test_logical_keys_include_dataset_and_entity_but_not_revision_id():
    row = observation()
    assert len(validate_observation_batch([row, replace(row, dataset_id="other"), replace(row, entity_id="other")])) == 3
    with pytest.raises(ContractError) as error:
        validate_observation_batch([row, replace(row, revision_id="r2", available_at=AVAILABLE + timedelta(days=1))])
    assert error.value.code is ErrorCode.DUPLICATE_KEY
    assert "select revisions" in error.value.reason


def test_same_instant_in_different_timezones_is_a_duplicate_key():
    row = observation()
    local = replace(row, timestamp=START.astimezone(timezone(timedelta(hours=8))))
    assert local.timestamp.tzinfo is UTC
    with pytest.raises(ContractError, match="DUPLICATE_KEY"):
        validate_observation_batch([row, local])


@pytest.mark.parametrize("field", ["timestamp", "available_at"])
def test_rejects_naive_times(field):
    with pytest.raises(ContractError) as error:
        observation(**{field: START.replace(tzinfo=None)})
    assert error.value.code is ErrorCode.INVALID_TIME


def test_rejects_data_available_before_business_time():
    with pytest.raises(ContractError, match="available_at precedes"):
        observation(available_at=START - timedelta(seconds=1))


def test_data_errors_do_not_masquerade_as_config_errors():
    with pytest.raises(ContractError) as invalid_quality:
        observation(quality="unknown")
    assert invalid_quality.value.code is ErrorCode.INVALID_QUALITY
    with pytest.raises(ContractError) as invalid_identity:
        observation(entity_id="")
    assert invalid_identity.value.code is ErrorCode.INVALID_OBSERVATION


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), True, 10**1000])
def test_rejects_nonfinite_or_non_numeric_measurements(value):
    with pytest.raises(ContractError) as error:
        observation(value=value)
    assert error.value.code is ErrorCode.INVALID_VALUE


@pytest.mark.parametrize("changes", [
    {"quality": "observed", "value": None},
    {"quality": "missing", "value": 0},
    {"quality": "non_trading", "value": 0},
    {"quality": "true_zero", "value": 1},
    {"quality": "invalid", "value": None},
])
def test_quality_states_cannot_silently_impersonate_each_other(changes):
    with pytest.raises(ContractError):
        observation(**changes)


def test_zero_missing_and_invalid_denominator_are_distinct_representable_records():
    zero = observation(value=0, quality="true_zero")
    missing = observation(value=None, quality="missing")
    invalid = observation(metric_id="avg_ticket", value=None, quality="invalid", numerator=10,
                          denominator=0, reason=ErrorCode.INVALID_DENOMINATOR)
    assert zero.value == 0 and missing.value is None
    assert invalid.denominator == 0 and invalid.reason is ErrorCode.INVALID_DENOMINATOR
    ratio = load_config(ROOT / "configs/demo.yml").metrics[1]
    validate_metric_value(invalid, ratio)
    with pytest.raises(ContractError) as error:
        validate_metric_value(observation(metric_id="avg_ticket", value=0, numerator=10, denominator=0), ratio)
    assert error.value.code is ErrorCode.INVALID_DENOMINATOR


def test_metric_semantics_reject_inconsistent_ratio_and_respect_allowed_negative_values():
    config = load_config(ROOT / "configs/demo.yml")
    with pytest.raises(ContractError, match="value differs"):
        validate_metric_value(observation(metric_id="avg_ticket", value=13, numerator=120, denominator=10), config.metrics[1])
    validate_metric_value(observation(value=-5), replace(config.metrics[0], minimum=None))
    with pytest.raises(ContractError, match="declared range"):
        validate_metric_value(observation(value=-5), config.metrics[0])


def test_unscorable_result_serializes_null_with_reason_and_complete_versions():
    result = ScoreResult(observation(), AVAILABLE, VERSIONS, valid=False,
                         reason=ErrorCode.INSUFFICIENT_HISTORY)
    encoded = json.loads(json.dumps(to_dict(result), allow_nan=False))
    assert encoded["score"] is None
    assert encoded["reason"] == "INSUFFICIENT_HISTORY"
    assert encoded["versions"]["data"] == "fixture-v1"
    assert encoded["observation"]["available_at"].endswith("+00:00")


@pytest.mark.parametrize("changes", [
    {"score": -1, "direction": "down"},
    {"score": 1, "direction": None},
    {"score": 1, "direction": "up", "scale": 0},
    {"score": 1, "direction": "up", "reason": ErrorCode.INSUFFICIENT_HISTORY},
])
def test_valid_score_requires_coherent_fields(changes):
    with pytest.raises(ContractError):
        ScoreResult(observation(), AVAILABLE, VERSIONS, valid=True, **changes)


def test_cannot_score_future_or_quality_ineligible_data():
    with pytest.raises(ContractError, match="not yet available"):
        ScoreResult(observation(), START, VERSIONS, valid=True, score=1, direction="up")
    with pytest.raises(ContractError, match="INVALID_QUALITY"):
        ScoreResult(observation(quality="partial"), AVAILABLE, VERSIONS, valid=True, score=1, direction="up")
    with pytest.raises(ContractError, match="null score"):
        ScoreResult(observation(), AVAILABLE, VERSIONS, valid=False, score=0, reason=ErrorCode.INSUFFICIENT_HISTORY)


def incident(**changes):
    data = dict(incident_id="i1", dataset_id="demo", entity_id="market_a", metric_id="sales",
                direction="up", started_at=START, last_evidence_at=AVAILABLE, state="firing",
                severity="P1", versions=VERSIONS, first_reported_at=AVAILABLE, member_alert_ids=("a1",))
    data.update(changes)
    return Incident(**data)


def test_incident_has_explicit_notification_and_recovery_times():
    assert incident().first_reported_at == AVAILABLE
    with pytest.raises(ContractError, match="require first report"):
        incident(first_reported_at=None)
    with pytest.raises(ContractError, match="recovery time"):
        incident(state="resolved")
    assert incident(state="resolved", resolved_at=AVAILABLE + timedelta(days=1)).state == "resolved"
    with pytest.raises(ContractError, match="pending"):
        incident(state="pending")


def test_attribution_evidence_and_reference_bounds_and_immutability():
    contributions = {"north": 60.0}
    result = AttributionResult("i1", "demo", "market_a", "sales", VERSIONS,
                               START - timedelta(days=56), START, START, START, AVAILABLE,
                               "additive", "region", contributions, {"conservation": True})
    contributions["north"] = 999
    assert result.contributions["north"] == 60
    with pytest.raises(TypeError):
        result.checks["conservation"] = False
    with pytest.raises(ContractError, match="INVALID_TIME"):
        replace(result, reference_end=AVAILABLE)
    with pytest.raises(ContractError, match="INVALID_VALUE"):
        replace(result, contributions={"north": float("nan")})
    with pytest.raises(FrozenInstanceError):
        observation().value = 3
