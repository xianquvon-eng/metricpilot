"""Validate the frozen v2 release candidate against the S0 gates."""

import argparse
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, timedelta
import json
from pathlib import Path
import resource
import sys
import tempfile
from time import perf_counter
from zoneinfo import ZoneInfo

from check_s6 import attribution_context, synthetic_partitions
from metricpilot_v2.adapters import csv_series, retail
from metricpilot_v2.artifacts import code_state, environment, write_scores
from metricpilot_v2.attribution import decompose_additive
from metricpilot_v2.config import load_config, project_root
from metricpilot_v2.contracts import ChangeDirection, InputType, to_dict
from metricpilot_v2.evaluation import evaluate_events
from metricpilot_v2.pipeline import (
    EvaluationLabels, ReplayPlan, evaluate, per_point_notices, projected_notices, registered_plan, replay, run,
    source_digest,
)
from metricpilot_v2.policies import load_alert_policy
from metricpilot_v2.quality import ELIGIBLE, day_start, next_day_start
from metricpilot_v2.synthetic import SeriesSpec, generate_series, iter_protocol_cases
from metricpilot_v2.truth import EventKind


CONFIGS = {
    "uci_online_retail": "configs/datasets/retail.yml",
    "uci_bike_sharing": "configs/datasets/uci_bike_sharing.yml",
    "uci_seoul_bike": "configs/datasets/uci_seoul_bike.yml",
}
MODES = ("seasonal_naive", "seasonal_mad", "incident_policy")
TIMELY = {EventKind.PULSE: timedelta(0), EventKind.STEP: timedelta(days=2)}
ROOT = project_root()
CACHE = ROOT / ".cache/s7"
FROZEN = CACHE / "frozen_candidate.json"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def fingerprint():
    files = [*CONFIGS.values(), "configs/demo.yml", "configs/s0_protocol.json", "configs/datasets/registry.json",
             "configs/s5_alerts.yml", "uv.lock", "pyproject.toml", "tools/validate_s7.py", "tools/prepare_s7_data.py",
             "tools/check_s6.py", "docs/S7_SOURCE_MANIFEST.json"]
    configs = [load_config(ROOT / name) for name in CONFIGS.values()]
    files.extend(config.dataset.source for config in configs)
    sources = read_json(ROOT / "docs/S7_SOURCE_MANIFEST.json")
    for name, files_to_check in sources.items():
        if name == "uci_online_retail":
            continue
        files.extend(f"data/raw/{name}/{file}" for file in files_to_check["files"])
    return {
        "files": {name: source_digest(ROOT / name) for name in sorted(set(files))},
        "package_source_sha256": code_state(ROOT)["package_source_sha256"],
        "mode": "fixed-S0-gates-and-S5-policy",
    }


def assert_frozen():
    if read_json(FROZEN) != fingerprint():
        raise ValueError("candidate inputs changed after freeze")


def naive(config):
    """Seasonal naive baseline. Use only the previous matching weekday."""
    return replace(config, baseline=replace(config.baseline, window_days=7, min_history=1))


def _source_run(dataset, split, policy):
    config = load_config(ROOT / CONFIGS[dataset])
    plan = registered_plan(ROOT, dataset, split)
    saved = run(config, plan=plan, policy=policy,
                retail_dimension=("product", "StockCode") if dataset == "uci_online_retail" else None)
    options = {"start": plan.fit_start, "end": plan.evaluation_end}
    if config.dataset.input_type is InputType.RETAIL_TRANSACTIONS:
        adapted = retail.load_observations(config, plan.as_of, **options)
        rows = adapted.observations
    else:
        _, rows = csv_series.load_replay(config, plan.as_of, **options)
    versions = saved.manifest["source_sha256"]
    comparison = {}
    for key, cfg in zip(MODES[:2], (naive(config), config)):
        results = replay(cfg, rows, plan=plan, policy=policy, data_version=versions)
        coverage = evaluate(results, EvaluationLabels(), cfg, plan)["coverage"]
        first = per_point_notices(results.scores, cfg.metrics, policy)
        comparison[key] = {"coverage": coverage, "notifications_per_candidate": len(first)}
    evaluation = read_json(saved.output_path / "evaluation.json")
    comparison["incident_policy"] = {"coverage": evaluation["coverage"], "by_series": evaluation["by_series"],
                                     "event_metrics": evaluation["event_metrics"]}
    return {"dataset": dataset, "split": split, "plan": plan, "run_path": saved.output_path.relative_to(ROOT),
            "source_sha256": versions, "comparison": comparison}


def real_comparison(policy, confirmation):
    if confirmation:
        assert_frozen()
    return [
        _source_run(dataset, "retrospective_comparison" if dataset == "uci_online_retail"
                    else ("confirmation" if confirmation else "development"), policy)
        for dataset in CONFIGS
    ]


def _scenario_plan(case, protocol):
    cal0, cal1 = protocol["synthetic"]["split_day_offsets_inclusive"]["calibration"]
    low = case.normal.spec.start
    return ReplayPlan(
        day_start(case.evaluation_end + timedelta(days=1), ZoneInfo("UTC")), low,
        low + timedelta(days=cal0), low + timedelta(days=cal1 + 1),
        case.evaluation_start, case.evaluation_end, case.split,
    )


def _group_statistics(state, case, scores, notices, protocol):
    labels = [entry.truth for entry in case.injection.events] if case.injection else []
    evaluated = evaluate_events(labels, notices, grace_calendar_days=protocol["matching"]["grace_calendar_days"],
                                timely_limits=TIMELY)
    state["totals"].update(events=len(labels), matched=evaluated.tp, missed=evaluated.fn,
                           notifications=evaluated.notification_count, unmatched=evaluated.fp,
                           eligible=sum(item.result.observation.quality in ELIGIBLE for item in scores),
                           scorable=sum(item.result.valid for item in scores))
    metric = case.normal.spec.scope[2]
    state["by_metric"][metric].update(events=len(labels), matched=evaluated.tp, missed=evaluated.fn,
                                      notifications=evaluated.notification_count, unmatched=evaluated.fp)
    if not labels:
        state["control_by_noise"][str(case.normal.spec.relative_noise_sigma)].update(
            cases=1, notifications=len(notices), scorable=sum(item.result.valid for item in scores))
        return evaluated
    label = labels[0]
    key = f"{label.kind.value}/{label.direction.value}"
    group = state["by_kind_direction"][key]
    group.update(events=1, matched=evaluated.tp, missed=evaluated.fn, notifications=len(notices), unmatched=evaluated.fp)
    if evaluated.matching.matches:
        match = evaluated.matching.matches[0]
        state["delay_hours"][key].append(match.additional_delay_seconds / 3600)
        if label.kind in TIMELY:
            group["timely"] += match.additional_delay_seconds <= TIMELY[label.kind].total_seconds()
    return evaluated


def _attribution_case(counts, case, result, evaluated, scores, metrics, notices):
    if not case.injection or case.normal.spec.scope[2] != "volume":
        return
    if case.injection.events[0].truth.kind not in (EventKind.PULSE, EventKind.STEP):
        return
    counts["injected"] += 1
    if not evaluated.matching.matches:
        counts["no_alert"] += 1
        return
    match = evaluated.matching.matches[0]
    notice = next(item for item in notices if item.notification_id == match.prediction_id)
    incident = next(item for item in result.events.incidents if item.incident_id == notice.incident_id)
    metric = next(item for item in metrics if item.metric_id == incident.metric_id)
    _, onset, window, visible = attribution_context(incident, notice, scores, ZoneInfo("UTC"))
    rows = (*onset.evidence.reference_observations, *(item.result.observation for item in visible))
    target = "branch_a" if incident.entity_id == "market_a" else "branch_b"
    partitions = synthetic_partitions(case, rows, target)
    attribution = decompose_additive(incident, metric, scores, window=window, partitions=partitions,
                                     dimension="branch", partition_version="fixture-branch-v1")
    predicted = min(attribution.result.contributions, key=lambda name: (-abs(attribution.result.contributions[name]), name))
    counts.update(attributed=1, top1=int(predicted == target), conserved=int(attribution.result.checks["conserved"]))


def synthetic_comparison(protocol, policy, split, seed):
    if split == "confirmation":
        if seed is not None:
            raise ValueError("confirmation uses every preregistered seed")
        assert_frozen()
    settings = protocol["synthetic"]
    if seed is not None:
        if seed not in settings["development_seeds"]:
            raise ValueError("expected a preregistered development seed")
        protocol = {**protocol, "synthetic": {**settings, "development_seeds": [seed]}}
    base = load_config(ROOT / "configs/demo.yml")
    cfg = replace(base, dataset=replace(base.dataset, dataset_id=settings["dataset_ids"][0],
                                         timezone="UTC", entities=tuple(settings["entity_ids"])),
                  metrics=(replace(base.metrics[0], metric_id="volume"), base.metrics[1]))
    configs = (naive(cfg), cfg)
    stats = {mode: {"totals": Counter(), "by_metric": defaultdict(Counter),
                    "by_kind_direction": defaultdict(Counter), "control_by_noise": defaultdict(Counter),
                    "delay_hours": defaultdict(list)} for mode in MODES}
    attribution = Counter()
    duplicates = 0
    preceding = None
    thresholds = (None, None)
    cases = 0
    for case in iter_protocol_cases(protocol, split):
        cases += 1
        plan = _scenario_plan(case, protocol)
        if preceding is not case.normal:
            thresholds = (None, None)
            preceding = case.normal
        rows = case.observations
        # Scoring receives only observations, not an injection ID or labels.
        version = "synthetic-input-v1"
        simple = replay(configs[0], rows, plan=plan, policy=policy, data_version=version, frozen=thresholds[0])
        robust = replay(configs[1], rows, plan=plan, policy=policy, data_version=version, frozen=thresholds[1])
        thresholds = simple.calibration, robust.calibration
        _group_statistics(stats[MODES[0]], case, simple.scores, per_point_notices(simple.scores, cfg.metrics, policy), protocol)
        _group_statistics(stats[MODES[1]], case, robust.scores, per_point_notices(robust.scores, cfg.metrics, policy), protocol)
        notice = robust.events.notifications
        duplicates += len(notice) - len({item.incident_id for item in notice})
        evaluation = _group_statistics(stats[MODES[2]], case, robust.scores, projected_notices(notice), protocol)
        _attribution_case(attribution, case, robust, evaluation, robust.scores, cfg.metrics, notice)
    from statistics import median
    for state in stats.values():
        for values in state["by_kind_direction"].values():
            values["recall"] = values["matched"] / values["events"]
            values["timely_recall"] = values["timely"] / values["events"]
        state["median_additional_delay_hours"] = {group: median(values) for group, values in state.pop("delay_hours").items()}
    return {"split": split, "seeds": protocol["synthetic"][f"{split}_seeds"], "cases": cases,
            "comparison": stats, "attribution": attribution, "duplicate_first_notifications": duplicates}


def benchmark(protocol, policy):
    assert_frozen()
    limits = protocol["gates"]["cost"]
    series, points = limits["benchmark_series"], limits["benchmark_days_per_series"]
    base = load_config(ROOT / "configs/demo.yml")
    entities = tuple(f"bench-{index:03d}" for index in range(series))
    cfg = replace(base, dataset=replace(base.dataset, timezone="UTC", entities=entities), metrics=(base.metrics[0],))
    start = date(2020, 1, 1)
    eval_start, end = start + timedelta(days=168), start + timedelta(days=168 + points - 1)
    plan = ReplayPlan(day_start(end + timedelta(days=1), ZoneInfo("UTC")), start,
                      start + timedelta(days=112), eval_start, eval_start, end, "benchmark")
    rows = tuple(row for entity in entities for row in generate_series(
        SeriesSpec(("demo", entity, cfg.metrics[0].metric_id), start, 168 + points, profile="weekly_seasonal"), 101,
    ).observations)
    with tempfile.TemporaryDirectory(dir=CACHE, prefix="benchmark-") as folder:
        out = Path(folder) / "scores.parquet"
        start_time = perf_counter()
        result = replay(cfg, rows, plan=plan, policy=policy, data_version="benchmark-v1")
        coverage = evaluate(result, EvaluationLabels(), cfg, plan)
        write_scores(out, result.scores)
        elapsed = perf_counter() - start_time
        size = out.stat().st_size
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    rss_bytes = rss if sys.platform == "darwin" else rss * 1024
    return {
        "evaluation_observations": len(result.scores), "input_observations": len(rows),
        "serialized_bytes": size, "wall_seconds": elapsed, "peak_rss_mib": rss_bytes / (1024 * 1024),
        "environment": environment(), "coverage": coverage["coverage"],
        "workload": "complete weekly normal series; ingest generation excluded, scoring + incidents + evaluation + Parquet included",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("freeze", "synthetic", "real", "benchmark"))
    parser.add_argument("--split", choices=("development", "confirmation"), default="development")
    parser.add_argument("--seed", type=int, help="optional single development seed for a quick replay")
    args = parser.parse_args()
    CACHE.mkdir(parents=True, exist_ok=True)
    protocol = read_json(ROOT / "configs/s0_protocol.json")
    policy = load_alert_policy(ROOT / "configs/s5_alerts.yml")
    if args.command == "freeze":
        report = fingerprint()
        if FROZEN.exists():
            assert_frozen()
        else:
            with FROZEN.open("x", encoding="utf-8") as stream:
                json.dump(report, stream, sort_keys=True, indent=2)
                stream.write("\n")
    elif args.command == "synthetic":
        report = synthetic_comparison(protocol, policy, args.split, args.seed)
    elif args.command == "real":
        report = real_comparison(policy, args.split == "confirmation")
    else:
        report = benchmark(protocol, policy)
    print(json.dumps(to_dict(report), ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
