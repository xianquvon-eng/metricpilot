from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from metricpilot_v2.contracts import Observation
from metricpilot_v2.errors import ContractError, ErrorCode
from metricpilot_v2.evaluation import EventNotification, PointPrediction, evaluate_events, evaluate_points, match_events
from metricpilot_v2.truth import EventKind, EventTruth, PointTruth


START = datetime(2026, 1, 5, tzinfo=UTC)
DAY = timedelta(days=1)
SCOPE = ("demo", "market_a", "sales")


def event(event_id, start=0, end=0, **changes):
    return replace(EventTruth(event_id, SCOPE, EventKind.STEP, "down",
                              START + start * DAY, START + end * DAY,
                              START + (start + 1) * DAY, START + (end + 1) * DAY), **changes)


def notification(prediction_id, evidence=0, *, delay=timedelta(0), **changes):
    timestamp = START + evidence * DAY
    available = timestamp + DAY
    return replace(EventNotification(prediction_id, prediction_id, SCOPE, "down", timestamp, available,
                                     available + delay), **changes)


def point(offset, direction, quality="observed"):
    timestamp = START + offset * DAY
    value = 100 if quality == "observed" else None
    return PointTruth(Observation(*SCOPE, timestamp, timestamp + DAY, value, quality), direction)


def test_point_counts_direction_errors_and_unscorable_misses():
    labels = [point(0, "down"), point(1, "up"), point(2, "flat"), point(3, "down"),
              point(4, "flat", quality="missing"), point(5, "flat")]
    predictions = [PointPrediction(labels[0].observation.key, "down"),
                   PointPrediction(labels[1].observation.key, "down"),
                   PointPrediction(labels[2].observation.key, "up"),
                   PointPrediction(labels[3].observation.key, None, ErrorCode.INSUFFICIENT_HISTORY),
                   PointPrediction(labels[5].observation.key, "flat")]
    result = evaluate_points(labels, predictions)
    assert (result.tp, result.fp, result.fn) == (1, 2, 2)
    assert result.precision.value == result.recall.value == pytest.approx(1 / 3)
    assert result.scorable_coverage.value == 0.8
    assert result.excluded_quality == {"missing": 1}
    assert result.unscorable_miss_reasons == {"INSUFFICIENT_HISTORY": 1}


def test_point_zero_denominators_absent_predictions_and_unlabeled_scope():
    normal, anomalous = point(0, "flat"), point(1, "down")
    result = evaluate_points([normal], [])
    assert result.precision.value is result.recall.value is None
    assert result.precision.reason and result.recall.reason
    assert result.unscorable_reasons == {"NO_PREDICTION": 1}
    unknown = PointPrediction(anomalous.observation.key, "down")
    result = evaluate_points([normal], [unknown], complete_labels=False)
    assert result.status == "not_evaluable" and result.fp is None
    assert result.unadjudicated_predictions == 1
    assert evaluate_points([], []).reason == "no_labels"
    assert evaluate_points(None, [unknown]).tp is None


def test_point_duplicate_truth_or_predictions_are_errors():
    label = point(0, "flat")
    pred = PointPrediction(label.observation.key, "flat")
    with pytest.raises(ContractError, match="duplicate point prediction"):
        evaluate_points([label], [pred, pred])
    with pytest.raises(ContractError, match="duplicate point truth"):
        evaluate_points([label, label], [pred])


def test_event_hand_count_repeated_incident_other_entity_and_delay():
    label = event("A", 0, 3)
    valid = notification("P1")
    other_entity = notification("P2", scope=("demo", "market_b", "sales"))
    repeated = notification("P3", evidence=1, incident_id="P1")
    second_incident = notification("P4", evidence=2)
    report = evaluate_events([label], [valid, other_entity, repeated, second_incident])
    assert (report.tp, report.fp, report.fn) == (1, 3, 0)
    assert report.precision.value == 0.25
    assert report.recall.value == 1
    assert report.matching.duplicate_prediction_ids == ("P3", "P4")
    assert report.duplicate_rate.value == 0.5
    match, = report.matching.matches
    assert match.prediction_id == "P1"
    assert (match.total_delay_seconds, match.additional_delay_seconds) == (86400, 0)


def test_maximum_cardinality_reroutes_a_match_that_greedy_would_lose():
    broad, narrow = event("A", 0, 2), event("B", 0, 0)
    shared, broad_only = notification("P1", 0), notification("P2", 1)
    result = match_events([broad, narrow], [shared, broad_only])
    assert [(m.truth_id, m.prediction_id) for m in result.matches] == [("A", "P2"), ("B", "P1")]


def test_global_delay_precedes_ids_and_ties_are_stable_under_input_reordering():
    earlier, later = event("A", 0, 2), event("B", 1, 2)
    p = notification("P", 1)
    assert match_events([earlier, later], [p]).matches[0].truth_id == "B"
    tied = [event("A", 0, 2), event("B", 0, 2)]
    first, second = notification("y", 0), notification("z", 0)
    result = match_events(tied[::-1], [second, first])
    assert [(m.truth_id, m.prediction_id) for m in result.matches] == [("A", "y"), ("B", "z")]


def test_business_date_end_notification_deadline_direction_and_scope_boundaries():
    pulse = event("A", kind=EventKind.PULSE)
    exact = notification("ok")
    assert evaluate_events([pulse], [exact]).tp == 1
    cases = [notification("late", delay=timedelta(microseconds=1)),
             notification("wrong_direction", direction="up"),
             notification("other_dataset", scope=("other", *SCOPE[1:])),
             notification("other_metric", scope=(*SCOPE[:2], "orders")),
             notification("wrong_day", evidence=-1, delay=DAY)]
    for wrong in cases:
        result = evaluate_events([pulse], [wrong])
        assert (result.tp, result.fp, result.fn) == (0, 1, 1)
    assert evaluate_events([pulse], cases[:1], grace_calendar_days=1).tp == 1
    with pytest.raises(ContractError, match="precedes available evidence"):
        replace(exact, notified_at=START)


def test_local_calendar_grace_accounts_for_dst():
    early = datetime(2026, 3, 27, tzinfo=UTC)
    label = EventTruth("A", SCOPE, "pulse", "down", early, early, early + DAY, early + DAY, "Europe/London")
    assert label.deadline(2) - label.end_available_at == timedelta(hours=47)


def test_later_duplicate_cannot_rescue_an_incident_with_wrong_first_evidence():
    first = notification("P1", evidence=-1)
    later = notification("P2", incident_id="P1")
    result = evaluate_events([event("A")], [later, first])
    assert (result.tp, result.fp, result.fn) == (0, 2, 1)
    assert result.matching.duplicate_prediction_ids == ("P2",)


def test_timely_recall_denominator_includes_missed_events():
    early, late, missed = event("A", 0, 3), event("B", 6, 10), event("C", 12, 16)
    result = evaluate_events([early, late, missed], [notification("P1"), notification("P2", 9)],
                             timely_limits={EventKind.STEP: 2 * DAY})
    group, = result.by_kind_direction
    assert result.fn == 1 and result.matching.missed_truth_ids == ("C",)
    assert group.recall.value == pytest.approx(2 / 3)
    assert group.timely_recall.value == pytest.approx(1 / 3)


def test_real_partial_labels_and_complete_negative_control_are_distinct():
    outside = notification("background", evidence=3)
    report = evaluate_events([event("A")], [outside], complete_labels=False)
    assert report.status == "not_evaluable"
    assert report.fn == 1 and report.fp is None
    assert report.precision.value is report.recall.value is None
    assert report.unadjudicated_prediction_ids == ("background",)
    report = evaluate_events(None, [outside])
    assert report.reason == "no_labels" and report.tp is report.fn is None
    negative_control = evaluate_events([], [outside], complete_labels=True)
    assert (negative_control.tp, negative_control.fp, negative_control.fn) == (0, 1, 0)
    assert negative_control.precision.value == 0 and negative_control.recall.value is None
    assert evaluate_events([], []).duplicate_rate.value is None
