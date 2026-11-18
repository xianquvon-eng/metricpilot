"""Run the S2 example with hand-written notifications and show the resulting counts."""

from collections import Counter
from datetime import date, timedelta
import json
from pathlib import Path

from metricpilot_v2.contracts import to_dict
from metricpilot_v2.evaluation import EventNotification, PointPrediction, evaluate_events, evaluate_points
from metricpilot_v2.synthetic import GENERATOR_VERSION, InjectionSpec, SeriesSpec, generate_series, inject_events
from metricpilot_v2.truth import EventKind


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    protocol = json.loads((root / "configs/s0_protocol.json").read_text(encoding="utf-8"))
    settings = protocol["synthetic"]
    start = date(2026, 1, 5)
    days = settings["days_per_series"]
    seed = settings["development_seeds"][0]
    split_start, split_end = settings["split_day_offsets_inclusive"]["development"]
    event_offset = split_start + 56
    scopes = [(settings["dataset_ids"][0], entity, metric)
              for entity in settings["entity_ids"] for metric in settings["metric_ids"]]
    source = [
        generate_series(SeriesSpec(
            scope, start, days, profile="weekly_seasonal", relative_noise_sigma=0.02,
            level=12 if scope[2] == "avg_ticket" else 100,
            ratio_denominator=20 if scope[2] == "avg_ticket" else None,
        ), seed)
        for scope in scopes
    ]
    event_start = start + timedelta(days=event_offset)
    plans = (
        InjectionSpec("pulse-a", scopes[0], "pulse", event_start, 1, -0.5),
        InjectionSpec("step-a", scopes[1], "step", event_start, 7, 0.3),
        InjectionSpec("trend-b", scopes[2], "trend", event_start, 14, 0.05),
    )
    result = inject_events(tuple(row for series in source for row in series.observations), plans)

    # Hand-written predictions reproduce an exact hit, a later hit, a wrong
    # direction and a repeated notification. Their positions are test inputs.
    def notice(prediction_id, incident_id, scope_index, offset, direction):
        evidence = source[scope_index].observations[event_offset + offset]
        return EventNotification(prediction_id, incident_id, evidence.key[:3], direction,
                                 evidence.timestamp, evidence.available_at, evidence.available_at)

    notifications = (
        notice("p1", "incident-1", 0, 0, "down"),
        notice("p2", "incident-2", 1, 1, "up"),
        notice("p3", "incident-3", 2, 0, "down"),
        notice("p4", "incident-2", 1, 2, "up"),
    )
    days_named = {
        (scopes[0], event_offset): "down",
        (scopes[1], event_offset + 1): "up",
        (scopes[2], event_offset): "down",
    }
    point_labels, predictions = [], []
    for scope_index, scope in enumerate(scopes):
        for offset in range(split_start, split_end + 1):
            label = result.point_truth[scope_index * days + offset]
            point_labels.append(label)
            key = source[scope_index].observations[offset].key
            predictions.append(PointPrediction(key, days_named.get((scope, offset), "flat")))
    point_report = evaluate_points(point_labels, predictions)
    event_report = evaluate_events(
        [event.truth for event in result.events], notifications,
        grace_calendar_days=protocol["matching"]["grace_calendar_days"],
        timely_limits={EventKind.PULSE: timedelta(0), EventKind.STEP: timedelta(days=2)},
    )
    assert (point_report.tp, point_report.fp, point_report.fn) == (2, 1, 20)
    assert (event_report.tp, event_report.fp, event_report.fn) == (2, 2, 1)
    payload = {
        "stage": "S2", "prediction_source": "hand_written", "generator_version": GENERATOR_VERSION,
        "protocol_version": protocol["protocol_version"], "seed": seed,
        "observation_count": len(result.observations),
        "label_counts": dict(Counter(label.direction.value for label in point_labels)),
        "events": [{
            "truth": to_dict(event.truth), "parameters": to_dict(event.parameters),
            "changed_observations": len(event.changes), "first_changes": to_dict(event.changes[:3]),
        } for event in result.events],
        "point_evaluation": to_dict(point_report), "event_evaluation": to_dict(event_report),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
