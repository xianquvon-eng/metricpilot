"""Evaluate the preregistered gates from saved, immutable S7 replay summaries."""

import argparse
import json
from pathlib import Path

from metricpilot_v2.config import project_root


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def release_gates(protocol, synthetic, real, benchmarks, *, all_tests_passed):
    gates = protocol["gates"]
    first = synthetic["comparison"]["incident_policy"]
    comparisons = []

    def check(name, actual, expected, operation, sufficient=True):
        status = "insufficient" if actual is None or not sufficient else (
            "pass" if operation(actual, expected) else "fail"
        )
        comparisons.append({"gate": name, "actual": actual, "target": expected, "status": status})

    def minimum(name, actual, expected, sufficient=True):
        check(name, actual, expected, lambda a, b: a >= b, sufficient)

    def maximum(name, actual, expected, sufficient=True):
        check(name, actual, expected, lambda a, b: a <= b, sufficient)

    def divide(numerator, denominator):
        return numerator / denominator if denominator else None

    minimum("correctness_test_suite", int(all_tests_passed), 1)
    s = gates["synthetic_complete_labels"]
    t = first["totals"]
    seed_set_matches = synthetic["split"] == "confirmation" and sorted(synthetic["seeds"]) == sorted(
        protocol["synthetic"]["confirmation_seeds"],
    )
    minimum("all_preregistered_confirmation_seeds", int(seed_set_matches), 1)
    for kind in ("pulse", "step"):
        for direction in ("down", "up"):
            group = first["by_kind_direction"].get(f"{kind}/{direction}", {})
            prefix = f"synthetic/{kind}/{direction}"
            n = group.get("events", 0)
            sufficient = n >= s["minimum_truth_events_per_gated_family_and_direction"]
            minimum(prefix + "/sample_count", n, s["minimum_truth_events_per_gated_family_and_direction"])
            minimum(prefix + "/event_recall", group.get("recall"), s["event_recall_min_per_gated_family_and_direction"], sufficient)
            limit = ("pulse_first_available_evaluation_recall_min" if kind == "pulse"
                     else "step_recall_within_2_days_after_first_availability_min")
            minimum(prefix + "/timely_recall", group.get("timely_recall"), s[limit], sufficient)
    minimum("synthetic/event_notification_precision", divide(t["matched"], t["notifications"]),
            s["event_notification_precision_min"])
    minimum("synthetic/scorable_coverage", divide(t["scorable"], t["eligible"]),
            s["scorable_coverage_min_after_warmup_on_quality_eligible_days"])
    controls = first["control_by_noise"]
    noisy = [row for sigma, row in controls.items() if float(sigma) > 0]
    control_samples = sum(values["scorable"] for values in noisy)
    control_limit = s["minimum_postwarmup_normal_control_observations"]
    minimum("synthetic/noisy_normal_sample_count", control_samples, control_limit)
    maximum("synthetic/noisy_normal_first_reports_per_1000",
            divide(1000 * sum(values["notifications"] for values in noisy), control_samples),
            s["normal_control_notifications_max_per_1000_scorable_observations"], control_samples >= control_limit)
    maximum("synthetic/noiseless_first_reports", controls.get("0.0", {}).get("notifications"),
            s["noiseless_no_event_control_notifications_max"])
    maximum("synthetic/duplicate_first_notifications", synthetic["duplicate_first_notifications"],
            s["duplicate_first_notifications_per_incident_max"])

    r = gates["real_data_replay"]
    expected = {"uci_online_retail": "retrospective_comparison",
                **dict.fromkeys(r["unseen_origins_reserved_for_confirmation"], "confirmation")}
    observed = {row["dataset"]: row["split"] for row in real}
    minimum("real/independent_origins", len(observed), r["independent_collection_origins_required"])
    minimum("real/preregistered_sources_and_splits", int(observed == expected and len(real) == len(expected)), 1)
    for row in real:
        summary = row["comparison"]["incident_policy"]
        coverage = summary["coverage"]
        minimum(f"real/{row['dataset']}/scorable_coverage", coverage["scorable_coverage_on_quality_eligible"],
                r["scorable_coverage_min_after_warmup_on_quality_eligible_days"])
        maximum(f"real/{row['dataset']}/first_reports_per_100_scorable_days",
                coverage["first_notifications_per_100_scorable_series_days"],
                r["background_first_notifications_max_per_100_scorable_series_days"])
    a = gates["attribution"]
    attribution = synthetic["attribution"]
    attributed = attribution.get("attributed", 0)
    minimum("attribution/supported_event_count", attributed, a["minimum_supported_dimension_injection_events"])
    minimum("attribution/top1_hit_rate", divide(attribution.get("top1", 0), attributed),
            a["top1_hit_rate_min_on_supported_dimension_injections"], attributed >= a["minimum_supported_dimension_injection_events"])
    minimum("attribution/additive_conservation", divide(attribution.get("conserved", 0), attributed), 1.0)

    c = gates["cost"]
    valid_cost = len(benchmarks) == c["repetitions"] and all(row["evaluation_observations"] == c["benchmark_observations"]
                                                          for row in benchmarks)
    minimum("cost/benchmark_repetitions", len(benchmarks), c["repetitions"], valid_cost)
    maximum("cost/maximum_wall_seconds", max((row["wall_seconds"] for row in benchmarks), default=None),
            c["single_process_wall_seconds_max"], valid_cost)
    maximum("cost/maximum_rss_mib", max((row["peak_rss_mib"] for row in benchmarks), default=None),
            c["single_process_peak_rss_mib_max"], valid_cost)
    failed = [item for item in comparisons if item["status"] != "pass"]
    return {"status": "development_only" if failed else "release_gates_passed",
            "passed": len(comparisons) - len(failed), "total": len(comparisons),
            "failed_or_insufficient": failed, "checks": comparisons}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, default=project_root() / ".cache/s7")
    args = parser.parse_args()
    root = args.evidence
    protocol = read(project_root() / "configs/s0_protocol.json")
    tests_passed = (root / "tests.log").read_text().strip().splitlines()[-1].split()[1:2] == ["passed"]
    output = release_gates(protocol, read(root / "synthetic_confirmation.json"),
                           read(root / "real_confirmation.json"),
                           [read(path) for path in sorted(root.glob("benchmark-?.json"))],
                           all_tests_passed=tests_passed)
    print(json.dumps(output, indent=2, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
