from dataclasses import replace
from pathlib import Path

import pytest

from metricpilot_v2.contracts import QualityStatus
from metricpilot_v2.errors import ContractError
from metricpilot_v2.policies import (
    AlertRule, Confirmation, Impact, InstantTrigger, Verdict, VolumeFloor, evaluate_rule, load_alert_policy,
)


ROOT = Path(__file__).resolve().parents[1]


def test_direction_business_impact_and_statistical_recovery_are_separate(s5_inputs):
    metrics, score = s5_inputs
    metric = replace(metrics[0], monitor_direction="down")
    rule = AlertRule()
    down = evaluate_rule(score(0, -20, metric=metric), metric, rule)
    up = evaluate_rule(score(1, 20, metric=metric), metric, rule)
    normal = evaluate_rule(score(2, 10, metric=metric), metric, rule)
    assert (down.verdict, down.impact, down.direction_pass) == (Verdict.CANDIDATE, Impact.ADVERSE, True)
    assert (up.verdict, up.impact, up.direction_pass) == (Verdict.SUPPRESSED, Impact.FAVORABLE, False)
    assert normal.verdict is Verdict.NORMAL
    worse_when_higher = replace(metrics[0], business_impact="higher_is_worse")
    assert evaluate_rule(score(3, 20, metric=worse_when_higher), worse_when_higher, rule).impact is Impact.ADVERSE


def test_amplitude_volume_and_instant_gates_keep_distinct_reasons(s5_inputs):
    metrics, score = s5_inputs
    ratio = metrics[1]
    rule = AlertRule(15, 0.20, VolumeFloor("denominator", 10), InstantTrigger(6, minimum_relative_change=0.40))
    small = evaluate_rule(score(0, 18, metric=ratio, volume=15), ratio, rule)
    no_volume = evaluate_rule(score(1, 55, metric=ratio), ratio, rule)
    low_volume = evaluate_rule(score(2, 55, metric=ratio, volume=5), ratio, rule)
    ordinary = evaluate_rule(score(3, 22, metric=ratio, volume=15), ratio, rule)
    severe = evaluate_rule(score(4, 50, metric=ratio, volume=15), ratio, rule)
    assert small.reasons == ("below_magnitude_floor",)
    assert no_volume.reasons == ("volume_unavailable",)
    assert low_volume.reasons == ("below_volume_floor",) and not low_volume.immediate
    assert ordinary.verdict is severe.verdict is Verdict.CANDIDATE
    assert ordinary.impact is severe.impact is Impact.NEUTRAL
    assert not ordinary.immediate and severe.immediate


def test_missing_relative_reference_and_uncalibrated_scores_do_not_become_normal(s5_inputs):
    metrics, score = s5_inputs
    metric = metrics[0]
    zero_ref = evaluate_rule(score(0, 60, baseline=0), metric, AlertRule(minimum_relative_change=0.10))
    assert zero_ref.verdict is Verdict.SUPPRESSED
    assert zero_ref.reasons == ("magnitude_unavailable",)
    unknown = evaluate_rule(score(1, 50, calibrated=False), metric, AlertRule())
    assert unknown.verdict is Verdict.UNKNOWN and unknown.reasons == ("INSUFFICIENT_CALIBRATION",)
    closed = evaluate_rule(score(2, quality=QualityStatus.NON_TRADING), metric, AlertRule())
    assert closed.verdict is Verdict.NON_TRADING


def test_yaml_policy_has_stable_identity_and_checks_configuration(tmp_path):
    default = load_alert_policy(ROOT / "configs/s5_alerts.yml")
    assert default.confirmation == Confirmation(min_candidates=2, window_observations=3)
    assert default.rule.instant.minimum_relative_change == 0.40
    file = tmp_path / "alerts.yml"
    file.write_text("metric_rules:\n  avg_ticket:\n    volume: {source: denominator, minimum: 25}\n")
    configured = load_alert_policy(file, root=tmp_path)
    assert configured.metric_rules["avg_ticket"].volume.minimum == 25
    assert configured.version != default.version
    assert configured.version == load_alert_policy(file, root=tmp_path).version
    file.write_text("confirmation: {min_candidates: 4, window_observations: 3}\n")
    with pytest.raises(ContractError, match="min_candidates"):
        load_alert_policy(file, root=tmp_path)
    file.write_text("rule: {instant: {minimum_relative_change: 1}}\n")
    with pytest.raises(ContractError, match="minimum_score"):
        load_alert_policy(file, root=tmp_path)
