"""Compare same-weekday history settings on development data with fixed S7 rules."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import timedelta
import json
from statistics import median

from validate_s7 import CONFIGS, TIMELY, _scenario_plan
from metricpilot_v2.adapters import csv_series, retail
from metricpilot_v2.config import load_config, project_root
from metricpilot_v2.contracts import InputType, QualityStatus, to_dict
from metricpilot_v2.evaluation import evaluate_events
from metricpilot_v2.pipeline import EvaluationLabels, evaluate, projected_notices, registered_plan, replay, source_digest
from metricpilot_v2.policies import load_alert_policy
from metricpilot_v2.quality import ELIGIBLE
from metricpilot_v2.synthetic import iter_protocol_cases


STUDY = "configs/experiments/s8_coverage_study.json"
ROOT = project_root()


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def remap_history(config, window: int, minimum: int):
    return replace(config, baseline=replace(config.baseline, window_days=window, min_history=minimum))


def study_settings(study):
    if "window_days_candidates" in study:
        return "window_days", {str(days): (days, study["minimum_history"]) for days in study["window_days_candidates"]}
    return "min_history", {str(n): (study["same_weekday_days"], n) for n in study["minimum_history_candidates"]}


def with_missing_history(rows, origin, missing_offsets):
    missing = frozenset(origin + timedelta(days=i) for i in missing_offsets)
    return tuple(
        replace(row, value=None, numerator=None, denominator=None,
                quality=QualityStatus.MISSING, reason=None)
        if row.timestamp.date() in missing else row for row in rows
    )


def real_development(study, policy):
    _, settings = study_settings(study)
    report = defaultdict(dict)
    for name, path in CONFIGS.items():
        config = load_config(ROOT / path)
        plan = registered_plan(ROOT, name, study["source_split"])
        bounds = {"start": plan.fit_start, "end": plan.evaluation_end}
        if config.dataset.input_type is InputType.RETAIL_TRANSACTIONS:
            adapted = retail.load_observations(config, plan.as_of, **bounds)
            rows = adapted.observations
        else:
            _, rows = csv_series.load_replay(config, plan.as_of, **bounds)
        fingerprint = source_digest(config.input_path)
        for key, (window, minimum) in settings.items():
            adjusted = remap_history(config, window, minimum)
            result = replay(adjusted, rows, plan=plan, policy=policy, data_version=fingerprint)
            evaluation = evaluate(result, EvaluationLabels(), adjusted, plan)
            samples = Counter(score.evidence.sample_count for score in result.scores
                              if score.result.observation.quality in ELIGIBLE)
            report[key][name] = {
                "plan": plan, "source_sha256": fingerprint, "config_sha256": adjusted.config_version,
                "coverage": evaluation["coverage"], "quality_eligible_history_sample_counts": dict(samples),
                "by_series": evaluation["by_series"],
            }
    return dict(report)


def synthetic_development(study, protocol, policy):
    spec = protocol["synthetic"]
    subset = {**protocol, "synthetic": {**spec, "development_seeds": study["synthetic_seeds"]}}
    config = load_config(ROOT / "configs/demo.yml")
    config = replace(config, dataset=replace(config.dataset, dataset_id=spec["dataset_ids"][0],
                     entities=tuple(spec["entity_ids"]), timezone="UTC"),
                     metrics=(replace(config.metrics[0], metric_id="volume"), config.metrics[1]))
    parameter, settings = study_settings(study)
    modes = {key: remap_history(config, window, minimum) for key, (window, minimum) in settings.items()}
    state = {key: {"totals": Counter(), "groups": defaultdict(Counter), "controls": defaultdict(Counter),
                   "delays": defaultdict(list)} for key in modes}
    previous = None
    frozen = {}
    cases = 0
    for case in iter_protocol_cases(subset, "development"):
        cases += 1
        plan = _scenario_plan(case, subset)
        origin = case.normal.spec.start
        rows = with_missing_history(case.observations, origin, study["synthetic_missing_day_offsets"])
        if previous is not case.normal:
            frozen = {}
            previous = case.normal
        truth = [item.truth for item in case.injection.events] if case.injection else []
        for key, cfg in modes.items():
            result = replay(cfg, rows, plan=plan, policy=policy, data_version=study["study_version"],
                            frozen=frozen.get(key))
            frozen[key] = result.calibration
            summarized = state[key]
            reports = result.events.notifications
            evaluated = evaluate_events(truth, projected_notices(reports),
                                        grace_calendar_days=protocol["matching"]["grace_calendar_days"],
                                        timely_limits=TIMELY)
            scorable = sum(item.result.valid for item in result.scores)
            summarized["totals"].update(
                events=len(truth), matched=evaluated.tp, missed=evaluated.fn, notifications=len(reports),
                false_notifications=evaluated.fp, eligible=sum(item.result.observation.quality in ELIGIBLE for item in result.scores),
                scorable=scorable, classified=sum(item.candidate is not None for item in result.scores),
                duplicate_reports=len(reports) - len({item.incident_id for item in reports}),
            )
            if not truth:
                summarized["controls"][str(case.normal.spec.relative_noise_sigma)].update(
                    scorable=scorable, notifications=len(reports),
                )
                continue
            label = truth[0]
            group = f"{label.kind.value}/{label.direction.value}"
            counts = summarized["groups"][group]
            counts.update(events=1, matched=evaluated.tp, missed=evaluated.fn)
            if evaluated.matching.matches:
                delay = evaluated.matching.matches[0].additional_delay_seconds
                summarized["delays"][group].append(delay / 3600)
                if label.kind in TIMELY:
                    counts["timely"] += delay <= TIMELY[label.kind].total_seconds()
    for stats in state.values():
        for key, counts in stats["groups"].items():
            counts["recall"] = counts["matched"] / counts["events"]
            if key.split("/")[0] in ("pulse", "step"):
                counts["timely_recall"] = counts["timely"] / counts["events"]
        stats["median_additional_delay_hours"] = {key: median(values) for key, values in stats.pop("delays").items()}
    return {"cases": cases, f"by_{parameter}": state}


def select(study, protocol, actual, synthetic):
    parameter, settings = study_settings(study)
    gates = protocol["gates"]
    real_limits = gates["real_data_replay"]
    synthetic_limits = gates["synthetic_complete_labels"]
    rows = {}

    def check(failures, name, value, minimum=None, maximum=None):
        if value is None or (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            failures.append({"metric": name, "observed": value, "minimum": minimum, "maximum": maximum})

    for key in settings:
        failures = []
        real = actual[key]
        check(failures, "real.source_count", len(real), minimum=real_limits["independent_collection_origins_required"])
        for name, report in real.items():
            data = report["coverage"]
            check(failures, name + ".native_coverage", data["scorable_coverage_on_quality_eligible"],
                  minimum=real_limits["scorable_coverage_min_after_warmup_on_quality_eligible_days"])
            check(failures, name + ".first_reports_per_100_scorable_days", data["first_notifications_per_100_scorable_series_days"],
                  maximum=real_limits["background_first_notifications_max_per_100_scorable_series_days"])
        stats = synthetic[f"by_{parameter}"][key]
        totals = stats["totals"]
        for family, timing in (
            ("pulse", "pulse_first_available_evaluation_recall_min"), ("step", "step_recall_within_2_days_after_first_availability_min"),
        ):
            for direction in ("down", "up"):
                group = f"{family}/{direction}"
                points = stats["groups"].get(group, {})
                check(failures, group + ".truth_count", points.get("events"),
                      minimum=synthetic_limits["minimum_truth_events_per_gated_family_and_direction"])
                check(failures, group + ".recall", points.get("recall"),
                      minimum=synthetic_limits["event_recall_min_per_gated_family_and_direction"])
                check(failures, group + ".timely_recall", points.get("timely_recall"), minimum=synthetic_limits[timing])
        check(failures, "synthetic.precision", ratio(totals["matched"], totals["notifications"]),
              minimum=synthetic_limits["event_notification_precision_min"])
        check(failures, "synthetic.coverage", ratio(totals["scorable"], totals["eligible"]),
              minimum=synthetic_limits["scorable_coverage_min_after_warmup_on_quality_eligible_days"])
        check(failures, "synthetic.duplicates", totals["duplicate_reports"],
              maximum=synthetic_limits["duplicate_first_notifications_per_incident_max"])
        controls = stats["controls"]
        noiseless = controls.get("0.0", {}).get("notifications")
        check(failures, "synthetic.noiseless_notifications", noiseless,
              maximum=synthetic_limits["noiseless_no_event_control_notifications_max"])
        noisy_samples = sum(result["scorable"] for sigma, result in controls.items() if float(sigma) > 0)
        noisy_alerts = sum(result["notifications"] for sigma, result in controls.items() if float(sigma) > 0)
        check(failures, "synthetic.noisy_scorable_count", noisy_samples,
              minimum=synthetic_limits["minimum_postwarmup_normal_control_observations"])
        check(failures, "synthetic.noisy_first_reports_per_1000", ratio(1000 * noisy_alerts, noisy_samples),
              maximum=synthetic_limits["normal_control_notifications_max_per_1000_scorable_observations"])
        rows[key] = {
            "status": "pass" if not failures else "fail", "failures": failures,
            "noisy_normal_scorable": noisy_samples, "noisy_normal_first_reports": noisy_alerts,
            "noisy_normal_first_reports_per_1000": ratio(1000 * noisy_alerts, noisy_samples),
        }
    passed = [int(key) for key, item in rows.items() if item["status"] == "pass"]
    pick = min if parameter == "window_days" else max
    return {f"selected_{parameter}": pick(passed, default=None), "checks": rows}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--study", default=STUDY, help="Experiment JSON inside the v2 project")
    args = parser.parse_args()
    study_path = (ROOT / args.study).resolve()
    if not study_path.is_relative_to(ROOT):
        parser.error("--study must refer to a file inside the v2 project")
    study = read(study_path)
    protocol = read(ROOT / study["acceptance_protocol"])
    if study["source_split"] != "development" or not set(study["synthetic_seeds"]) <= set(
        protocol["synthetic"]["development_seeds"]
    ):
        raise ValueError("the study must use registered development splits and seeds")
    policy = load_alert_policy(ROOT / study.get("alert_policy", "configs/s5_alerts.yml"))
    actual = real_development(study, policy)
    synthetic = synthetic_development(study, protocol, policy)
    output = {"study": study, "study_sha256": source_digest(study_path), "policy_version": policy.version,
              "real": actual, "synthetic": synthetic, "decision": select(study, protocol, actual, synthetic)}
    print(json.dumps(to_dict(output), indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
