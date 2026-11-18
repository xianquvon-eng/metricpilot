from dataclasses import replace
from datetime import date, timedelta

import pytest

from metricpilot_v2.contracts import IncidentState, QualityStatus
from metricpilot_v2.errors import ContractError
from metricpilot_v2.incidents import IncidentMachine, replay_incidents
from metricpilot_v2.policies import AlertPolicy, AlertRule, Confirmation, Gaps, InstantTrigger


def test_single_ordinary_point_expires_without_a_notification(s5_inputs):
    metrics, score = s5_inputs
    machine = IncidentMachine(metrics, AlertPolicy())
    point = score(0, 25)
    pending = machine.process(point)
    assert [entry.current for entry in pending.transitions] == ["pending"]
    assert machine.incidents[0].state is IncidentState.PENDING
    assert not pending.notifications
    for i in (1, 2, 3):
        ended = machine.process(score(i))
        assert not ended.notifications
    assert ended.transitions[0].reason == "frequency_window_expired"
    assert not machine.incidents


def test_step_reports_once_then_recovers_and_can_recur(s5_inputs):
    metrics, score = s5_inputs
    machine = IncidentMachine(metrics, AlertPolicy())
    first, second, third = (score(i, 25) for i in range(3))
    assert not machine.process(first).notifications
    notification, = machine.process(second).notifications
    assert notification.channel == "confirmed"
    assert notification.notified_at == second.result.scored_at
    assert not machine.process(third).notifications
    running, = machine.incidents
    assert running.started_at == first.result.observation.timestamp
    assert running.first_reported_at == second.result.scored_at
    assert running.last_evidence_at == third.result.scored_at and len(running.member_alert_ids) == 3
    assert not machine.process(score(3)).transitions
    resolved = machine.process(score(4))
    assert resolved.transitions[0].reason == "normal_evidence"
    assert machine.incidents[0].state is IncidentState.RESOLVED
    assert not machine.process(score(5, 20)).notifications
    recurrence, = machine.process(score(6, 20)).notifications
    assert recurrence.incident_id != notification.incident_id


def test_severe_pulse_reports_immediately_and_followup_escalation_never_resends(s5_inputs):
    metrics, score = s5_inputs
    policy = AlertPolicy(rule=AlertRule(instant=InstantTrigger(6, minimum_relative_change=0.40)))
    machine = IncidentMachine(metrics, policy)
    pulse = score(0, -55)
    immediate, = machine.process(pulse).notifications
    assert immediate.channel == "immediate" and immediate.severity == "critical"
    assert immediate.notified_at == pulse.result.scored_at
    assert not machine.process(score(1, -50)).notifications
    assert not machine.process(pulse).notifications
    assert machine.incidents[0].severity == "critical"


def test_quality_gaps_never_count_as_recovery_or_extend_elapsed_evidence(s5_inputs):
    metrics, score = s5_inputs
    policy = AlertPolicy(confirmation=Confirmation(mode="elapsed", min_elapsed_hours=24))
    machine = IncidentMachine(metrics, policy)
    assert not machine.process(score(0, 25)).notifications
    assert not machine.process(score(1, quality=QualityStatus.MISSING)).notifications
    assert not machine.process(score(2, 25)).notifications
    assert machine.process(score(3, 25)).notifications
    assert not machine.process(score(4)).transitions
    assert not machine.process(score(5, quality=QualityStatus.PARTIAL)).transitions
    assert not machine.process(score(6)).transitions
    assert machine.incidents[0].state is IncidentState.FIRING
    assert machine.process(score(7)).transitions[0].current == "resolved"


def test_pending_timeout_has_no_fake_business_recovery_and_frequency_counts_valid_days(s5_inputs):
    metrics, score = s5_inputs
    timeout = IncidentMachine(metrics, AlertPolicy(pending_timeout_hours=48))
    timeout.process(score(0, 25))
    timeout.process(score(1, quality=QualityStatus.NON_TRADING))
    expired = timeout.process(score(2, quality=QualityStatus.MISSING))
    assert expired.transitions[0].reason == "pending_timeout"
    assert expired.transitions[0].current == "normal" and not timeout.incidents

    pause = IncidentMachine(metrics, AlertPolicy())
    pause.process(score(0, 25))
    pause.process(score(1, quality=QualityStatus.NON_TRADING))
    pause.process(score(2))
    notice, = pause.process(score(3, 25)).notifications
    assert notice.channel == "confirmed"
    assert len(pause.incidents[0].member_alert_ids) == 2


def test_configurable_gaps_reset_pending_and_suppression_cannot_resolve(s5_inputs):
    metrics, score = s5_inputs
    policy = AlertPolicy(rule=AlertRule(minimum_absolute_change=20), gaps=Gaps(missing="reset_pending"))
    machine = IncidentMachine(metrics, policy)
    machine.process(score(0, 25))
    outcome = machine.process(score(1, quality=QualityStatus.MISSING))
    assert outcome.transitions[0].reason == "gap_reset:missing"
    assert not machine.process(score(2, 25)).notifications
    assert machine.process(score(3, 25)).notifications
    machine.process(score(4))
    suppressed = machine.process(score(5, 15))
    assert not suppressed.transitions
    assert not machine.process(score(6)).transitions
    assert machine.process(score(7)).transitions[0].current == "resolved"


def test_late_revision_does_not_count_twice_but_partial_day_can_become_valid(s5_inputs):
    metrics, score = s5_inputs
    machine = IncidentMachine(metrics, AlertPolicy())
    machine.process(score(0, 20, revision_id="r1"))
    revised = score(0, 30, revision_id="r2", arrival_delay=timedelta(hours=3))
    assert machine.process(revised).ignored_reason == "already_evaluated_or_older_business_day"
    partial = score(1, 20, revision_id="partial", quality=QualityStatus.PARTIAL)
    assert not machine.process(partial).notifications
    final = score(1, 25, revision_id="final", arrival_delay=timedelta(hours=3))
    assert machine.process(final).notifications
    assert len(machine.incidents[0].member_alert_ids) == 2


def test_replay_is_idempotent_and_state_isolated_across_entities_and_directions(s5_inputs):
    metrics, score = s5_inputs
    machine = IncidentMachine(metrics, AlertPolicy())
    scores = [score(0, 25), score(0, 25, entity="market_b"), score(1, -25),
              score(2, 25), score(2, -25, entity="market_b")]
    cutoff = scores[-1].result.scored_at
    result = replay_incidents(machine, reversed(scores), as_of=cutoff)
    assert len(result.notifications) == 1
    assert result.notifications[0].scope[1] == "market_a" and result.notifications[0].direction == "up"
    next_replay = replay_incidents(machine, scores, as_of=cutoff)
    assert next_replay.incidents == result.incidents
    assert not next_replay.notifications and next_replay.ignored == {"replayed_arrival": len(scores)}
    with pytest.raises(ContractError, match="fresh machine"):
        replay_incidents(machine, scores, as_of=scores[2].result.scored_at)
    assert replay_incidents(IncidentMachine(metrics, AlertPolicy()), scores, as_of=cutoff) == result
    early = replay_incidents(IncidentMachine(metrics, AlertPolicy()), scores, as_of=scores[2].result.scored_at)
    assert not early.notifications


def test_elapsed_uses_actual_hours_across_spring_clock_change(s5_inputs):
    metrics, score = s5_inputs
    since = date(2026, 3, 29)
    machine = IncidentMachine(metrics, AlertPolicy(confirmation=Confirmation(mode="elapsed", min_elapsed_hours=24)))
    a, b, c = (score(i, 25, since=since) for i in range(3))
    assert b.result.observation.timestamp - a.result.observation.timestamp == timedelta(hours=23)
    assert not machine.process(a).notifications
    assert not machine.process(b).notifications
    assert machine.process(c).notifications


def test_cooldown_holds_ordinary_repeats_but_critical_still_reports(s5_inputs):
    metrics, score = s5_inputs
    policy = AlertPolicy(rule=AlertRule(instant=InstantTrigger(6, minimum_relative_change=0.40)),
                         confirmation=Confirmation(min_candidates=1), recovery_observations=1,
                         cooldown_hours=72)
    machine = IncidentMachine(metrics, policy)
    assert machine.process(score(0, 25)).notifications
    assert machine.process(score(1)).transitions[0].current == "resolved"
    assert not machine.process(score(2, 25)).notifications
    critical, = machine.process(score(3, 60)).notifications
    assert critical.channel == "immediate"


def test_conflicting_same_arrival_and_clock_rewind_fail_loudly(s5_inputs):
    metrics, score = s5_inputs
    machine = IncidentMachine(metrics, AlertPolicy())
    machine.process(score(2, 25))
    with pytest.raises(ContractError, match="same availability"):
        machine.process(score(2, 35))
    with pytest.raises(ContractError, match="follow scoring time"):
        machine.process(score(1, 25))
