"""Run S6 attribution checks on known dimension injections or frozen retail."""

import argparse
from collections import Counter, defaultdict
from datetime import timedelta
import json
from zoneinfo import ZoneInfo

from check_s4 import development_scoring, retail_scoring
from check_s5 import projected_reports
from metricpilot_v2.adapters.retail_dimensions import load_retail_partitions
from metricpilot_v2.attribution import (
    AttributionWindow, DimensionSlice, decompose_additive, decompose_ratio, explain_notification,
)
from metricpilot_v2.config import project_root
from metricpilot_v2.contracts import HistoryUpdate, MetricKind, to_dict
from metricpilot_v2.diagnostics import DiagnosticWindow, diagnose_onset
from metricpilot_v2.errors import ContractError
from metricpilot_v2.evaluation import match_events
from metricpilot_v2.incidents import IncidentMachine, evidence_id, replay_incidents
from metricpilot_v2.policies import load_alert_policy
from metricpilot_v2.quality import day_start
from metricpilot_v2.truth import EventKind


def attribution_context(incident, notice, scores, zone, *, ratio=False):
    members = set(incident.member_alert_ids)
    visible = [row for row in scores if row.result.scored_at <= notice.notified_at and evidence_id(row) in members]
    onset = next(row for row in visible if row.result.observation.timestamp == incident.started_at)
    trigger = next(row for row in visible if evidence_id(row) == notice.evidence_id)
    anchor = trigger if ratio else onset
    start = trigger.result.observation.timestamp if ratio else incident.started_at
    window = AttributionWindow(
        day_start(anchor.evidence.window_start, zone), start, start,
        trigger.result.observation.timestamp, notice.notified_at,
    )
    return trigger, anchor, window, visible


def synthetic_partitions(case, rows, target):
    # Construct disjoint synthetic source values before evaluation. Only the raw
    # sums pass into attribution; the target label stays with the fixture.
    normal = {item.key: item.value for item in case.normal.observations}
    other = "branch_b" if target == "branch_a" else "branch_a"
    output = []
    for row in {item.key: item for item in rows}.values():
        original = normal[row.key]
        target_part = original * 0.65 + (row.value - original)
        output.append(DimensionSlice(row, "branch", "fixture-branch-v1", row.available_at,
                                    {target: target_part, other: row.value - target_part}))
    return tuple(output)


def synthetic_report(root, protocol, policy, seed):
    counts = defaultdict(Counter)
    totals = Counter()
    example = None
    for case, metrics, scored in development_scoring(root, protocol, seed, (HistoryUpdate.ALL_ELIGIBLE,)):
        if case.injection is None:
            continue
        label = case.injection.events[0].truth
        if label.scope[2] != "volume" or label.kind not in (EventKind.PULSE, EventKind.STEP):
            continue
        group = f"{label.kind.value}/{label.direction.value}"
        counts[group]["injected"] += 1
        totals["injected"] += 1
        scores = scored[HistoryUpdate.ALL_ELIGIBLE]
        replay = replay_incidents(IncidentMachine(metrics, policy), scores, as_of=scores[-1].result.scored_at)
        match = match_events([label], projected_reports(replay.notifications),
                             grace_calendar_days=protocol["matching"]["grace_calendar_days"])
        if not match.matches:
            counts[group]["missed_by_alert_policy"] += 1
            totals["missed_by_alert_policy"] += 1
            continue
        notice = next(item for item in replay.notifications if item.notification_id == match.matches[0].prediction_id)
        incident = next(item for item in replay.incidents if item.incident_id == notice.incident_id)
        metric = next(item for item in metrics if item.metric_id == incident.metric_id)
        _, onset, window, visible = attribution_context(incident, notice, scores, ZoneInfo("UTC"))
        observations = (*onset.evidence.reference_observations, *(item.result.observation for item in visible))
        target = "branch_a" if incident.entity_id == "market_a" else "branch_b"
        dimensions = synthetic_partitions(case, observations, target)
        result = decompose_additive(incident, metric, scores, window=window, partitions=dimensions,
                                    dimension="branch", partition_version="fixture-branch-v1")
        predicted = min(result.result.contributions, key=lambda name: (-abs(result.result.contributions[name]), name))
        totals.update(attributed=1, top1_hits=int(predicted == target))
        counts[group].update(attributed=1, top1_hits=int(predicted == target))
        if example is None:
            example = {
                "fixture": case.scenario_id, "expected_top_group": target, "actual_top_group": predicted,
                "explanation": explain_notification(incident, notice, metric, scores, policy=policy,
                                                    dimension_data_available=True),
                "dimension_attribution": result,
            }
    return {
        "stage": "S6", "dataset": "synthetic", "split": "development", "seed": seed,
        "totals": totals, "attribution_coverage": totals["attributed"] / totals["injected"] if totals["injected"] else None,
        "top1_on_attributed": totals["top1_hits"] / totals["attributed"] if totals["attributed"] else None,
        "by_kind_direction": dict(counts), "example": example,
    }


def retail_report(root, policy):
    config, adapted, _, scores = retail_scoring(root)
    zone = ZoneInfo(config.dataset.timezone)
    replay = replay_incidents(IncidentMachine(config.metrics, policy), scores, as_of=adapted.quality_report.as_of)
    index = {item.incident_id: item for item in replay.incidents}
    metrics = {item.metric_id: item for item in config.metrics}
    evidence = {evidence_id(item): item for item in scores}
    ordered = sorted(replay.notifications, key=lambda item: (-evidence[item.evidence_id].result.score, item.notification_id))
    additive_notice = next(item for item in ordered if metrics[item.scope[2]].kind is MetricKind.ADDITIVE)
    ratio_notice = next(item for item in ordered if metrics[item.scope[2]].kind is MetricKind.RATIO)
    additive_incident, ratio_incident = index[additive_notice.incident_id], index[ratio_notice.incident_id]

    _, onset, window, visible = attribution_context(additive_incident, additive_notice, scores, zone)
    target_rows = (*onset.evidence.reference_observations, *(item.result.observation for item in visible))
    version = "retail-product-partition-v1"
    parts = load_retail_partitions(config, target_rows, dimension="product", column="StockCode",
                                   partition_version=version, as_of=window.evidence_cutoff)
    additive = decompose_additive(additive_incident, metrics[additive_incident.metric_id], scores, window=window,
                                  partitions=parts, dimension="product", partition_version=version, top_k=10)
    ratio_point, _, ratio_window, _ = attribution_context(ratio_incident, ratio_notice, scores, zone, ratio=True)
    ratio = decompose_ratio(ratio_incident, metrics[ratio_incident.metric_id], ratio_point, window=ratio_window)

    onset_day = additive_incident.started_at.astimezone(zone).date()
    diagnostics = DiagnosticWindow(
        onset_day - timedelta(days=28), onset_day - timedelta(days=1), onset_day,
        window_days=3, maximum_candidates=4,
    )
    diagnostic_as_of = min(day_start(onset_day + timedelta(days=5), zone), adapted.quality_report.as_of)
    return {
        "stage": "S6", "dataset": config.dataset.dataset_id, "split": "retrospective",
        "explanations": [
            explain_notification(index[item.incident_id], item, metrics[item.scope[2]], scores, policy=policy,
                                 dimension_data_available=True if item == additive_notice else None)
            for item in replay.notifications
        ],
        "product_attribution": additive, "ratio_attribution": ratio,
        "onset_diagnostics_at_first_report": diagnose_onset(additive_incident, scores, window=diagnostics,
                                                            timezone=config.dataset.timezone),
        "onset_diagnostics_retrospective": diagnose_onset(additive_incident, scores, window=diagnostics,
                                                          timezone=config.dataset.timezone, as_of=diagnostic_as_of),
        "label_status": "Real event labels are incomplete; the report describes observed evidence and reconciled subgroups.",
    }


def main():
    root = project_root()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--retail", action="store_true")
    parser.add_argument("--seed", type=int, default=101)
    args = parser.parse_args()
    try:
        policy = load_alert_policy(root / "configs/s5_alerts.yml")
        if args.retail:
            report = retail_report(root, policy)
        else:
            protocol = json.loads((root / "configs/s0_protocol.json").read_text(encoding="utf-8"))
            if args.seed not in protocol["synthetic"]["development_seeds"]:
                parser.error("seed must be a registered development seed")
            report = synthetic_report(root, protocol, policy, args.seed)
    except ContractError as exc:
        parser.exit(2, f"{exc}\n")
    print(json.dumps(to_dict(report), ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
