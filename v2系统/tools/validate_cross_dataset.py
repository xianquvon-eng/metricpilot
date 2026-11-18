"""Evaluate the frozen S8 detector on independent power and hydrology datasets."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, timedelta
from statistics import median
from zoneinfo import ZoneInfo

from metricpilot_v2.adapters import csv_series
from metricpilot_v2.artifacts import code_state, environment, write_json
from metricpilot_v2.calibration import CalibrationSpec
from metricpilot_v2.config import load_config, resolve_project_path
from metricpilot_v2.evaluation import match_events
from metricpilot_v2.pipeline import (
    ReplayPlan, per_point_notices, projected_notices, replay, run, score_stream, source_digest,
)
from metricpilot_v2.policies import load_alert_policy
from metricpilot_v2.quality import day_start
from metricpilot_v2.synthetic import InjectionSpec, inject_events
from metricpilot_v2.truth import EventKind, SCORABLE_QUALITY

from prepare_cross_dataset import DAY, FREEZE, PROTOCOL, ROOT, raw_path, read_json


REPORTS = "reports/cross_dataset"
TIMELY = {EventKind.PULSE: 0, EventKind.STEP: 48 * 3600}
MODES = ("seasonal_naive", "seasonal_mad", "incident_policy")


def fingerprint(protocol, s8, configs):
    previous = read_json(ROOT / protocol["s8_freeze"])
    policy_file = s8["candidate"]["alert_policy"]
    package_digest = code_state(ROOT)["package_source_sha256"]
    if (package_digest != previous["package_source_sha256"]
            or source_digest(ROOT / policy_file) != previous["files"][policy_file]):
        raise ValueError("detector code or alert policy differs from the approved S8 snapshot")
    reference_path = s8["confirmation_sources"]["cta_daily_boardings"]["config"]
    if source_digest(ROOT / reference_path) != previous["files"][reference_path]:
        raise ValueError("S8 reference configuration differs from the approved snapshot")
    reference = load_config(ROOT / reference_path)
    paths = {PROTOCOL, ROOT / protocol["s8_protocol"], ROOT / protocol["s8_freeze"], ROOT / s8["base_protocol"],
             ROOT / policy_file, ROOT / reference_path, ROOT / "uv.lock", ROOT / "pyproject.toml",
             ROOT / "tools/prepare_cross_dataset.py", ROOT / "tools/validate_cross_dataset.py"}
    for name, registered in protocol["datasets"].items():
        config = configs[name]
        if config.dataset.dataset_id != name or config.baseline != reference.baseline:
            raise ValueError(f"{name}: dataset ID or baseline differs from the registered setup")
        paths.update((ROOT / registered["config"], config.input_path))
        paths.update(raw_path(file) for file in registered["downloads"])
    return {"version": protocol["version"], "package_source_sha256": package_digest,
            "files": {str(path.relative_to(ROOT)): source_digest(path) for path in sorted(paths)}}


def replay_plan(protocol, zone):
    fit, calibration, start, end = (date.fromisoformat(protocol[key]) for key in
                                    ("fit_start", "calibration_start", "evaluation_start", "evaluation_end"))
    return ReplayPlan(day_start(end + 2 * DAY, zone), fit, calibration, start, start, end, "cross_dataset")


def compare(control, changed, truth, grace):
    def first_match(notices):
        return next(iter(match_events((truth,), notices, grace_calendar_days=grace).matches), None)

    return {mode: {"control": first_match(control[mode]), "injected": first_match(changed[mode])} for mode in MODES}


def overlay(stream, changes):
    """Keep calendar-close placeholders and modify only the selected visible arrivals."""
    return tuple(replace(row, value=changes[row.key, row.available_at])
                 if (row.key, row.available_at) in changes else row for row in stream)


def run_cases(config, plan, stream, observations, policy, version, design, s0, main_replay, naive, naive_model,
              native_notices):
    zone = ZoneInfo(config.dataset.timezone)
    rows_by_scope = defaultdict(list)
    for row in stream:
        rows_by_scope[row.key[:3]].append(row)
    snapshot_by_scope = defaultdict(dict)
    for row in observations:
        snapshot_by_scope[row.key[:3]][row.timestamp.astimezone(zone).date()] = row
    grace = s0["matching"]["grace_calendar_days"]
    for scope, daily in sorted(snapshot_by_scope.items()):
        native = {mode: tuple(notice for notice in native_notices[mode] if notice.scope == scope) for mode in MODES}
        start = plan.evaluation_start + design["first_offset_days"] * DAY
        for kind, spec in s0["synthetic"]["gated_events"].items():
            duration = spec["duration_days"]
            latest_start = plan.evaluation_end - (duration - 1) * DAY
            for offset in range(0, (latest_start - start).days + 1, design["stride_days"]):
                onset = start + offset * DAY
                days = [daily.get(onset + day * DAY) for day in range(duration)]
                eligible = all(row is not None and row.quality in SCORABLE_QUALITY and row.value > 0 for row in days)
                for effect in spec["relative_effects"]:
                    event_id = f"{':'.join(scope)}:{kind}:{onset}:{effect:+g}"
                    scenario = InjectionSpec(event_id, scope, kind, onset, duration, effect, zone.key)
                    if not eligible:
                        yield {"case": scenario, "status": "skipped_input_quality"}
                        continue
                    injection = inject_events(days, (scenario,))
                    truth = injection.events[0].truth
                    modified = {(row.key, row.available_at): row.value for row in injection.observations}
                    altered = overlay(rows_by_scope[scope], modified)
                    case_plan = replace(plan, as_of=truth.end_available_at, evaluation_end=onset + (duration - 1) * DAY)
                    case_version = f"{version}:{event_id}"
                    candidate = replay(config, altered, plan=case_plan, policy=policy, data_version=case_version,
                                       frozen=main_replay.calibration)
                    simple_scores, _ = score_stream(naive, altered, plan=case_plan, data_version=case_version,
                                                   frozen=naive_model)
                    changed = {
                        "seasonal_naive": per_point_notices(simple_scores, config.metrics, policy),
                        "seasonal_mad": per_point_notices(candidate.scores, config.metrics, policy),
                        "incident_policy": projected_notices(candidate.events.notifications),
                    }
                    yield {"case": scenario, "status": "evaluated", "truth": truth,
                           "by_mode": compare(native, changed, truth, grace)}


def summarize_cases(cases):
    groups = defaultdict(list)
    for result in cases:
        spec = result["case"]
        direction = "up" if spec.relative_effect > 0 else "down"
        groups[spec.kind, direction].append(result)
    output = []
    for (kind, direction), rows in sorted(groups.items()):
        evaluated = [row["by_mode"] for row in rows if row["status"] == "evaluated"]
        by_mode = {}
        for mode in MODES:
            counts = Counter({key: 0 for key in ("matched", "timely", "control_matched", "added_matches", "lost_matches")})
            delays = []
            for row in evaluated:
                control, injected = row[mode]["control"], row[mode]["injected"]
                counts["control_matched"] += control is not None
                counts["lost_matches"] += control is not None and injected is None
                if injected is not None:
                    counts["matched"] += 1
                    counts["added_matches"] += control is None
                    counts["timely"] += injected.additional_delay_seconds <= TIMELY[kind]
                    delays.append(injected.additional_delay_seconds / 3600)
            by_mode[mode] = {**counts, "median_additional_delay_hours": median(delays) if delays else None}
        output.append({"kind": kind, "direction": direction, "planned": len(rows), "evaluated": len(evaluated),
                       "skipped": len(rows) - len(evaluated), "by_mode": by_mode})
    return output


def evaluate_dataset(config, plan, policy, version, design, s0):
    saved = run(config, plan=plan, policy=policy)
    if saved.manifest["source_sha256"] != version:
        raise ValueError("standardized data changed after verification")
    options = {"start": plan.fit_start, "end": plan.evaluation_end}
    imported, stream = csv_series.load_replay(config, plan.as_of, **options)
    candidate = replay(config, stream, plan=plan, policy=policy, data_version=version)
    naive = replace(config, baseline=replace(config.baseline, window_days=7, min_history=1))
    naive_scores, naive_model = score_stream(naive, stream, plan=plan, data_version=version)
    native = {
        "seasonal_naive": per_point_notices(naive_scores, config.metrics, policy),
        "seasonal_mad": per_point_notices(candidate.scores, config.metrics, policy),
        "incident_policy": projected_notices(candidate.events.notifications),
    }
    cases = list(run_cases(config, plan, stream, imported.observations, policy, version, design, s0, candidate,
                           naive, naive_model, native))
    if source_digest(config.input_path) != version:
        raise ValueError("standardized data changed during evaluation")
    write_json(saved.output_path / "injection_cases.json", cases)
    result = read_json(saved.output_path / "evaluation.json")
    coverage = result["coverage"]
    gates = s0["gates"]["real_data_replay"]
    scorable = coverage["scorable_coverage_on_quality_eligible"]
    burden = coverage["first_notifications_per_100_scorable_series_days"]
    return {
        "dataset": config.dataset.dataset_id, "run_path": saved.output_path.relative_to(ROOT), "plan": plan,
        "calibration": candidate.calibration.entries, "coverage": coverage, "by_series": result["by_series"],
        "real_event_metrics_status": result["event_metrics"]["status"],
        "natural_first_reports_by_mode": {mode: len(notices) for mode, notices in native.items()},
        "coverage_passed": scorable is not None and scorable >= gates["scorable_coverage_min_after_warmup_on_quality_eligible_days"],
        "burden_passed": burden is not None and burden <= gates["background_first_notifications_max_per_100_scorable_series_days"],
        "injection_groups": summarize_cases(cases),
    }


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("freeze", "run"))
    args = parser.parse_args()
    protocol = read_json(PROTOCOL)
    s8 = read_json(ROOT / protocol["s8_protocol"])
    configs = {name: load_config(ROOT / source["config"]) for name, source in protocol["datasets"].items()}
    snapshot = fingerprint(protocol, s8, configs)
    if args.command == "freeze":
        if not FREEZE.exists():
            write_json(FREEZE, snapshot)
    if not FREEZE.exists() or read_json(FREEZE) != snapshot:
        raise ValueError("inputs differ from the registered snapshot or are unfrozen; see the validation guide")
    if args.command == "freeze":
        print(f"Verified freeze {FREEZE.relative_to(ROOT)}")
        return
    s0 = read_json(ROOT / s8["base_protocol"])
    policy = load_alert_policy(ROOT / s8["candidate"]["alert_policy"])
    results = []
    for name, config in configs.items():
        plan = replay_plan(protocol, ZoneInfo(config.dataset.timezone))
        version = snapshot["files"][config.dataset.source]
        result = evaluate_dataset(config, plan, policy, version, protocol["injection"], s0)
        results.append(result)
        print(f"{name}: {result['run_path']}", flush=True)
    report_dir = resolve_project_path(ROOT, REPORTS, "validation reports")
    report = report_dir / "summary.json"
    write_json(report, {"version": protocol["version"], "freeze_sha256": source_digest(FREEZE),
                        "environment": environment(), "calibration_spec": CalibrationSpec(), "datasets": results})
    print(f"Summary: {report.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
