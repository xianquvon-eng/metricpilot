"""Run S4 on development synthetic controls or the frozen retail history."""

import argparse
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from hashlib import sha256
import json
from statistics import median
from zoneinfo import ZoneInfo

from metricpilot_v2.adapters import retail
from metricpilot_v2.calibration import CalibrationSpec, fit_calibration
from metricpilot_v2.config import load_config, project_root
from metricpilot_v2.contracts import ChangeDirection, HistoryUpdate, to_dict
from metricpilot_v2.detectors.base import replay_observations
from metricpilot_v2.detectors.seasonal_mad import SeasonalMAD
from metricpilot_v2.evaluation import EventNotification, PointPrediction, evaluate_events, evaluate_points
from metricpilot_v2.quality import day_start
from metricpilot_v2.synthetic import iter_protocol_cases
from metricpilot_v2.truth import EventKind


def detector(config, data_version, policy=None):
    return SeasonalMAD(config.dataset, config.metrics, config.baseline, data_version=data_version,
                       config_version=config.config_version, history_update=policy)


def split_period(transition_start, offsets, name):
    start, last = offsets[name]
    return transition_start + timedelta(days=start), transition_start + timedelta(days=last + 1)


def calibration_for(config, rows, start, end, data_version):
    zone = ZoneInfo(config.dataset.timezone)
    low, freeze = day_start(start, zone), day_start(end, zone)
    d = detector(config, data_version, HistoryUpdate.ALL_ELIGIBLE)
    d.fit((row for row in rows if row.timestamp < low), as_of=low)
    scores = replay_observations(d, (row for row in rows if low <= row.timestamp < freeze), as_of=freeze)
    return fit_calibration(scores, start=start, end=end, frozen_at=freeze, timezone=config.dataset.timezone,
                           spec=CalibrationSpec(quantile=0.99, min_scores=30))


def score_period(config, rows, start, end, data_version, model, policy=None):
    zone = ZoneInfo(config.dataset.timezone)
    low, high = day_start(start, zone), day_start(end, zone)
    d = detector(config, data_version, policy)
    d.fit((row for row in rows if row.timestamp < low), as_of=model.frozen_at)
    return replay_observations(d, (row for row in rows if low <= row.timestamp < high),
                               as_of=high, calibration=model)


def evaluate_case(case, scores, grace):
    keys = {}
    point_predictions = []
    notifications = []
    for detection in scores:
        score = detection.result
        row = score.observation
        keys[row.key] = detection
        if detection.candidate is None:
            point_predictions.append(PointPrediction(row.key, None, score.reason or detection.calibration_reason))
        else:
            direction = score.direction if detection.candidate else ChangeDirection.FLAT
            point_predictions.append(PointPrediction(row.key, direction))
        if detection.candidate:
            prediction_id = f"point-{len(notifications)}"
            notifications.append(EventNotification(prediction_id, prediction_id, row.key[:3], score.direction,
                                                   row.timestamp, row.available_at, score.scored_at))
    # Synthetic dates are UTC and complete; explicitly build labels for the requested
    # interval so unscored eligible positives still count as misses.
    labels = [label for label in case.point_truth
              if case.evaluation_start <= label.observation.timestamp.date() <= case.evaluation_end]
    point_report = evaluate_points(labels, point_predictions)
    events = [entry.truth for entry in case.injection.events] if case.injection else []
    event_report = evaluate_events(events, notifications, grace_calendar_days=grace,
                                   timely_limits={EventKind.PULSE: timedelta(0), EventKind.STEP: timedelta(days=2)})
    normal_keys = {label.observation.key for label in labels if label.direction is ChangeDirection.FLAT}
    background = sum(item.candidate is True and key in normal_keys for key, item in keys.items())
    scorable = sum(item.candidate is not None and key in normal_keys for key, item in keys.items())
    return point_report, event_report, background, scorable


def development_inputs(root, protocol, seed):
    base = load_config(root / "configs/demo.yml")
    settings = protocol["synthetic"]
    selected = deepcopy(protocol)
    selected["synthetic"]["development_seeds"] = [seed]
    start = date(2024, 1, 1)
    offsets = settings["split_day_offsets_inclusive"]
    cal_start, cal_end = split_period(start, offsets, "calibration")
    dataset = replace(base.dataset, dataset_id=settings["dataset_ids"][0],
                      timezone="UTC", entities=tuple(settings["entity_ids"]))
    config = replace(base, dataset=dataset, metrics=(replace(base.metrics[0], metric_id="volume"), base.metrics[1]))
    return config, selected, start, cal_start, cal_end


def development_scoring(root, protocol, seed, policies):
    config, selected, start, cal_start, cal_end = development_inputs(root, protocol, seed)
    offsets = protocol["synthetic"]["split_day_offsets_inclusive"]
    dev_start, dev_end = split_period(start, offsets, "development")
    preceding = None
    for case in iter_protocol_cases(selected, "development", start=start):
        rows = case.observations
        data_version = sha256(repr(rows[:offsets["development"][1] + 1]).encode()).hexdigest()
        if preceding is not case.normal:
            cal_version = sha256(repr(rows[:offsets["calibration"][1] + 1]).encode()).hexdigest()
            model = calibration_for(config, case.normal.observations, cal_start, cal_end, cal_version)
            preceding = case.normal
        scores = {policy: score_period(config, rows, dev_start, dev_end, data_version, model, policy)
                  for policy in policies}
        yield case, config.metrics, scores


def synthetic_report(root, protocol, seed):
    offsets = protocol["synthetic"]["split_day_offsets_inclusive"]
    start = date(2024, 1, 1)
    cal_start, cal_end = split_period(start, offsets, "calibration")
    dev_start, dev_end = split_period(start, offsets, "development")
    by_policy = {policy: {
        "control_by_noise": defaultdict(Counter),
        "injection_by_kind_direction": defaultdict(Counter),
        "delays_by_kind_direction": defaultdict(list),
    } for policy in HistoryUpdate}
    cases = 0
    for case, _, scored in development_scoring(root, protocol, seed, HistoryUpdate):
        cases += 1
        for policy, summary in by_policy.items():
            scores = scored[policy]
            points, events, background, scorable = evaluate_case(
                case, scores, protocol["matching"]["grace_calendar_days"])
            if case.injection is None:
                bucket = summary["control_by_noise"][str(case.normal.spec.relative_noise_sigma)]
                bucket.update(cases=1, candidates=background, scorable_points=scorable)
                continue
            truth = case.injection.events[0].truth
            group = f"{truth.kind.value}/{truth.direction.value}"
            bucket = summary["injection_by_kind_direction"][group]
            bucket.update(events=1, detected=events.tp, point_tp=points.tp, point_fp=points.fp, point_fn=points.fn,
                          background_candidates=background, background_scorable_points=scorable)
            if events.matching.matches:
                match = events.matching.matches[0]
                summary["delays_by_kind_direction"][group].append(match.additional_delay_seconds)
                if truth.kind in (EventKind.PULSE, EventKind.STEP):
                    timely = 0 if truth.kind is EventKind.PULSE else 2 * 86400
                    bucket["timely"] += match.additional_delay_seconds <= timely

    for summary in by_policy.values():
        delays = summary.pop("delays_by_kind_direction")
        for group, bucket in summary["injection_by_kind_direction"].items():
            bucket["event_recall"] = bucket["detected"] / bucket["events"]
            if group.startswith(("pulse/", "step/")):
                bucket["timely_recall"] = bucket["timely"] / bucket["events"]
            if delays[group]:
                bucket["median_additional_delay_hours"] = median(delays[group]) / 3600
    return {
        "stage": "S4", "dataset": "synthetic", "split": "development", "seed": seed,
        "cases": cases, "calibration_period": [cal_start, cal_end], "development_period": [dev_start, dev_end],
        "calibration": to_dict(CalibrationSpec()), "history_update_comparison": to_dict(by_policy),
        "candidate_projection": "One evaluation notification per candidate point. S5 event rules are pending.",
    }


def retail_scoring(root):
    config = load_config(root / "configs/datasets/retail.yml")
    zone = ZoneInfo(config.dataset.timezone)
    end = date(2011, 12, 10)
    result = retail.load_observations(config, day_start(end, zone))
    rows = result.observations
    with (root / "docs/reference_v1/manifest.json").open(encoding="utf-8") as stream:
        snapshot = json.load(stream)
    source = config.input_path.relative_to(root).as_posix()
    data_version = next(item["sha256"] for item in snapshot["artifacts"] if item["snapshot_path"] == source)
    cal_start, test_start = date(2011, 3, 1), date(2011, 5, 1)
    model = calibration_for(config, rows, cal_start, test_start, data_version)
    scores = score_period(config, rows, test_start, end, data_version, model)

    return config, result, model, scores


def retail_report(root):
    config, result, model, scores = retail_scoring(root)
    candidates = sorted((row for row in scores if row.candidate), key=lambda row: row.result.score, reverse=True)
    return {
        "stage": "S4", "dataset": config.dataset.dataset_id, "split": "retrospective",
        "points": len(scores), "valid_scores": sum(row.result.valid for row in scores),
        "scored_with_threshold": sum(row.candidate is not None for row in scores),
        "candidate_points": len(candidates),
        "unscorable_reasons": to_dict(Counter(row.result.reason for row in scores if not row.result.valid)),
        "uncalibrated_scopes": sum(entry.threshold is None for entry in model.entries),
        "quality_report": to_dict(result.quality_report), "thresholds": to_dict(model),
        "top_candidates": to_dict(candidates[:5]),
        "label_status": "Incomplete real anomaly labels. Counts describe workload and coverage.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--retail", action="store_true", help="replay the frozen source instead of the synthetic demo")
    parser.add_argument("--seed", type=int, default=101, help="one preregistered development seed")
    args = parser.parse_args()
    root = project_root()
    with (root / "configs/s0_protocol.json").open(encoding="utf-8") as stream:
        protocol = json.load(stream)
    if args.retail:
        report = retail_report(root)
    else:
        if args.seed not in protocol["synthetic"]["development_seeds"]:
            parser.error("seed must be from the development list in s0_protocol.json")
        report = synthetic_report(root, protocol, args.seed)
    print(json.dumps(to_dict(report), indent=2, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
