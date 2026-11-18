"""Freeze and validate the 98-day candidate with independent confirmation inputs."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, timedelta
import json
from pathlib import Path
import resource
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from zoneinfo import ZoneInfo

from check_s8_coverage import remap_history, with_missing_history
from summarize_s7_gates import release_gates
from validate_s7 import MODES, _attribution_case, _group_statistics, _scenario_plan, naive

from metricpilot_v2.artifacts import code_state, environment, write_scores
from metricpilot_v2.config import load_config, project_root
from metricpilot_v2.contracts import to_dict
from metricpilot_v2.pipeline import (EvaluationLabels, ReplayPlan, evaluate, per_point_notices, projected_notices,
                                     registered_plan, replay, run, score_stream, source_digest)
from metricpilot_v2.policies import load_alert_policy
from metricpilot_v2.quality import day_start, next_day_start
from metricpilot_v2.synthetic import SeriesSpec, generate_series, iter_protocol_cases


ROOT = project_root()
REGISTRY = ROOT / "configs/confirmation/s8_protocol.json"
FREEZE = ROOT / "docs/S8_CONFIRMATION_FREEZE.json"
CACHE = ROOT / ".cache/s8_confirmation"
UTC = ZoneInfo("UTC")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def protocol_for(registry):
    protocol = read(ROOT / registry["base_protocol"])
    synthetic = protocol["synthetic"]
    seeds = registry["confirmation_seeds"]
    established = set(synthetic["development_seeds"] + synthetic["confirmation_seeds"])
    if len(set(seeds)) != len(seeds) or set(seeds) & established:
        raise ValueError("confirmation must use distinct and previously unscored seeds")
    synthetic["confirmation_seeds"] = seeds
    real = protocol["gates"]["real_data_replay"]
    real["unseen_origins_reserved_for_confirmation"] = list(registry["confirmation_sources"])
    if len({source["provider"] for source in registry["confirmation_sources"].values()}) < real["independent_collection_origins_required"]:
        raise ValueError("not enough independent real confirmation providers")
    return protocol


def configuration(registry):
    cfg = load_config(ROOT / registry["synthetic_config"])
    settings = registry["candidate"]
    return remap_history(cfg, settings["window_days"], settings["min_history"])


def fingerprint(registry):
    candidate = configuration(registry)
    paths = {
        REGISTRY, ROOT / registry["base_protocol"], ROOT / registry["synthetic_config"],
        ROOT / registry["candidate"]["alert_policy"], ROOT / "configs/datasets/registry.json",
        ROOT / "tools/prepare_s8_confirmation.py", ROOT / "tools/validate_s8_confirmation.py",
        ROOT / "tools/validate_s7.py", ROOT / "tools/summarize_s7_gates.py", ROOT / "tools/check_s8_coverage.py",
        ROOT / "tools/check_s6.py", ROOT / "pyproject.toml", ROOT / "uv.lock",
    }
    sources = [registry["retrospective"], *registry["confirmation_sources"].values()]
    for source in sources:
        path = ROOT / source["config"]
        entered = load_config(path)
        if entered.baseline != candidate.baseline:
            raise ValueError(f"{path.name} does not match the registered candidate baseline")
        paths.update((path, entered.input_path))
        if "source_file" in source:
            paths.add(ROOT / source["source_file"])
    return {"version": registry["version"], "candidate": registry["candidate"],
            "package_source_sha256": code_state(ROOT)["package_source_sha256"],
            "files": {str(path.relative_to(ROOT)): source_digest(path) for path in sorted(paths)}}


def assert_frozen(registry):
    if fingerprint(registry) != read(FREEZE):
        raise ValueError("confirmation inputs differ from the frozen snapshot")


def synthetic_confirmation(registry, protocol, policy, condition):
    raw = configuration(registry)
    spec = protocol["synthetic"]
    candidate = replace(raw, dataset=replace(raw.dataset, dataset_id=spec["dataset_ids"][0], timezone="UTC",
                                            entities=tuple(spec["entity_ids"])),
                        metrics=(replace(raw.metrics[0], metric_id="volume"), raw.metrics[1]))
    simple = naive(candidate)
    modes = {name: {"totals": Counter(), "by_metric": defaultdict(Counter),
                    "by_kind_direction": defaultdict(Counter), "control_by_noise": defaultdict(Counter),
                    "delay_hours": defaultdict(list)} for name in MODES}
    attribution, duplicates, cases = Counter(), 0, 0
    previous = None
    simple_thresholds = robust_thresholds = None
    missing = registry["synthetic_missing_day_offsets"] if condition == "missing" else ()
    for case in iter_protocol_cases(protocol, "confirmation"):
        cases += 1
        if previous is not case.normal:
            simple_thresholds = robust_thresholds = None
            previous = case.normal
        plan = _scenario_plan(case, protocol)
        rows = with_missing_history(case.observations, case.normal.spec.start, missing) if missing else case.observations
        version = f"{registry['version']}:{condition}"
        scores, simple_thresholds = score_stream(simple, rows, plan=plan, data_version=version, frozen=simple_thresholds)
        robust = replay(candidate, rows, plan=plan, policy=policy, data_version=version, frozen=robust_thresholds)
        robust_thresholds = robust.calibration
        _group_statistics(modes[MODES[0]], case, scores, per_point_notices(scores, candidate.metrics, policy), protocol)
        _group_statistics(modes[MODES[1]], case, robust.scores,
                          per_point_notices(robust.scores, candidate.metrics, policy), protocol)
        notices = robust.events.notifications
        duplicates += len(notices) - len({notice.incident_id for notice in notices})
        matched = _group_statistics(modes[MODES[2]], case, robust.scores, projected_notices(notices), protocol)
        _attribution_case(attribution, case, robust, matched, robust.scores, candidate.metrics, notices)
    for state in modes.values():
        for group in state["by_kind_direction"].values():
            group["recall"] = group["matched"] / group["events"]
            group["timely_recall"] = group["timely"] / group["events"]
        state["median_additional_delay_hours"] = {group: median(values) for group, values in state.pop("delay_hours").items()}
    return {"split": "confirmation", "condition": condition, "seeds": spec["confirmation_seeds"], "cases": cases,
            "comparison": modes, "attribution": attribution, "duplicate_first_notifications": duplicates}


def confirmation_plan(registration, config):
    fit, calibration, start, end = (date.fromisoformat(registration[key]) for key in
                                    ("fit_start", "calibration_start", "confirmation_start", "confirmation_end"))
    cutoff = next_day_start(end, ZoneInfo(config.dataset.timezone))
    return ReplayPlan(cutoff, fit, calibration, start, start, end, "confirmation")


def real_confirmation(registry, policy):
    sources = list(registry["confirmation_sources"].items())
    legacy = registry["retrospective"]
    sources.append((legacy["dataset_id"], legacy))
    output = []
    for name, source in sources:
        config = load_config(ROOT / source["config"])
        if name != config.dataset.dataset_id:
            raise ValueError(f"{name} does not match its dataset configuration")
        historical = name == legacy["dataset_id"]
        plan = (registered_plan(ROOT, name, "retrospective_comparison") if historical else
                confirmation_plan(source, config))
        result = run(config, plan=plan, policy=policy, retail_dimension=("product", "StockCode") if historical else None)
        evaluation = read(result.output_path / "evaluation.json")
        output.append({"dataset": name, "split": plan.split, "plan": plan,
                       "run_path": result.output_path.relative_to(ROOT),
                       "input_sha256": result.manifest["source_sha256"],
                       "comparison": {"incident_policy": evaluation}})
    return output


def benchmark_candidate(registry, protocol, policy):
    limits = protocol["gates"]["cost"]
    cfg = configuration(registry)
    entities = tuple(f"bench-{index:03d}" for index in range(limits["benchmark_series"]))
    cfg = replace(cfg, dataset=replace(cfg.dataset, timezone="UTC", entities=entities), metrics=(cfg.metrics[0],))
    start = date(2020, 1, 1)
    eval_start = start + timedelta(days=168)
    points = limits["benchmark_days_per_series"]
    end = eval_start + timedelta(days=points - 1)
    plan = ReplayPlan(next_day_start(end, UTC), start, start + timedelta(days=112),
                      eval_start, eval_start, end, "benchmark")
    rows = tuple(row for entity in entities for row in generate_series(
        SeriesSpec(("demo", entity, cfg.metrics[0].metric_id), start, 168 + points, profile="weekly_seasonal"), 101,
    ).observations)
    with TemporaryDirectory(dir=CACHE, prefix="benchmark-") as folder:
        out = Path(folder) / "scores.parquet"
        started = perf_counter()
        result = replay(cfg, rows, plan=plan, policy=policy, data_version="benchmark-v1")
        coverage = evaluate(result, EvaluationLabels(), cfg, plan)["coverage"]
        write_scores(out, result.scores)
        elapsed = perf_counter() - started
        size = out.stat().st_size
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return {"evaluation_observations": len(result.scores), "input_observations": len(rows), "serialized_bytes": size,
            "wall_seconds": elapsed, "peak_rss_mib": rss / (1024 ** 2 if sys.platform == "darwin" else 1024),
            "coverage": coverage, "environment": environment()}


def summary(registry, protocol):
    real = read(CACHE / "real.json")
    limits = protocol["gates"]["cost"]
    benchmarks = [read(CACHE / f"benchmark-{i}.json") for i in range(1, limits["repetitions"] + 1)]
    tests = (CACHE / "tests.log").read_text(encoding="utf-8").strip().splitlines()[-1]
    suites = {condition: read(CACHE / f"synthetic-{condition}.json") for condition in registry["synthetic_conditions"]}
    checks = {condition: release_gates(protocol, synthetic, real, benchmarks, all_tests_passed=" passed" in tests)
              for condition, synthetic in suites.items()}
    passed = all(report["status"] == "release_gates_passed" for report in checks.values())
    return {"status": "release_gates_passed" if passed else "development_only",
            "freeze_sha256": source_digest(FREEZE), "version": registry["version"], "gate_reports": checks,
            "tests": tests, "synthetic": suites, "real": real, "benchmarks": benchmarks}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("freeze", "synthetic", "real", "benchmark", "summary"))
    parser.add_argument("--condition")
    args = parser.parse_args()
    registry = read(REGISTRY)
    protocol = protocol_for(registry)
    if args.command == "synthetic" and args.condition not in registry["synthetic_conditions"]:
        parser.error("synthetic requires a registered --condition")
    CACHE.mkdir(parents=True, exist_ok=True)
    if args.command == "freeze":
        output = fingerprint(registry)
        if FREEZE.exists():
            assert_frozen(registry)
        else:
            with FREEZE.open("x", encoding="utf-8") as stream:
                json.dump(output, stream, sort_keys=True, indent=2)
                stream.write("\n")
    else:
        assert_frozen(registry)
        policy = load_alert_policy(ROOT / registry["candidate"]["alert_policy"])
        if args.command == "synthetic":
            output = synthetic_confirmation(registry, protocol, policy, args.condition)
        elif args.command == "real":
            output = real_confirmation(registry, policy)
        elif args.command == "benchmark":
            output = benchmark_candidate(registry, protocol, policy)
        else:
            output = summary(registry, protocol)
    print(json.dumps(to_dict(output), indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
