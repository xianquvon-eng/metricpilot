"""Compare S5 incident notifications with one notification per candidate point."""

import argparse
from collections import Counter, defaultdict
from datetime import timedelta
import json
from pathlib import Path
from statistics import median

from check_s4 import development_scoring, retail_scoring
from metricpilot_v2.config import project_root
from metricpilot_v2.contracts import ChangeDirection, HistoryUpdate, to_dict
from metricpilot_v2.errors import ContractError
from metricpilot_v2.evaluation import EventNotification, evaluate_events
from metricpilot_v2.incidents import IncidentMachine, evidence_id, replay_incidents
from metricpilot_v2.policies import Verdict, evaluate_rule, load_alert_policy
from metricpilot_v2.truth import EventKind


TIMELY_LIMITS = {EventKind.PULSE: timedelta(0), EventKind.STEP: timedelta(days=2)}


def per_point_notifications(scores, metrics, policy):
    by_metric = {metric.metric_id: metric for metric in metrics}
    notices = []
    for item in scores:
        score = item.result
        row = score.observation
        decision = evaluate_rule(item, by_metric[row.metric_id], policy.metric_rules.get(row.metric_id, policy.rule))
        if decision.verdict is Verdict.CANDIDATE:
            ident = evidence_id(item)
            notices.append(EventNotification(
                ident, ident, row.key[:3], decision.direction, row.timestamp, row.available_at, score.scored_at,
            ))
    return tuple(notices)


def projected_reports(notifications):
    return tuple(EventNotification(
        entry.notification_id, entry.incident_id, entry.scope, entry.direction,
        entry.evidence_timestamp, entry.evidence_available_at, entry.notified_at,
    ) for entry in notifications)


def summarize_case(summary, notices, case, grace):
    truth = [entry.truth for entry in case.injection.events] if case.injection else []
    result = evaluate_events(truth, notices, grace_calendar_days=grace, timely_limits=TIMELY_LIMITS)
    per_scope = summary["totals"]
    per_scope.update(notifications=result.notification_count, matched=result.tp, missed=result.fn,
                     unmatched=result.fp, repeated=len(result.matching.duplicate_prediction_ids))
    if not truth:
        summary["control_by_noise"][str(case.normal.spec.relative_noise_sigma)].update(
            cases=1, notifications=result.notification_count,
        )
        return result
    event = truth[0]
    group = f"{event.kind.value}/{event.direction.value}"
    bucket = summary["by_kind_direction"][group]
    normal = {label.observation.key for label in case.point_truth if label.direction is ChangeDirection.FLAT}
    background = sum((*item.scope, item.evidence_timestamp) in normal for item in notices)
    bucket.update(events=1, matched=result.tp, missed=result.fn,
                  notifications=result.notification_count, background_notifications=background)
    if result.matching.matches:
        match = result.matching.matches[0]
        summary["delays"][group].append((match.total_delay_seconds, match.additional_delay_seconds))
        if event.kind in TIMELY_LIMITS:
            bucket["timely"] += match.additional_delay_seconds <= TIMELY_LIMITS[event.kind].total_seconds()
    return result


def summarize_missed(case, scores, metrics, policy):
    truth = case.injection.events[0].truth
    metric = next(item for item in metrics if item.metric_id == truth.scope[2])
    rule = policy.metric_rules.get(metric.metric_id, policy.rule)
    evidence = []
    for item in scores:
        row = item.result.observation
        if row.key[:3] != truth.scope or not truth.start <= row.timestamp <= truth.end:
            continue
        decision = evaluate_rule(item, metric, rule)
        evidence.append({
            "evidence_date": item.evidence.business_date, "score": item.result.score, "threshold": item.threshold,
            "relative_change": item.evidence.relative_delta, "verdict": decision.verdict, "immediate": decision.immediate,
        })
    return {"scenario": case.scenario_id, "kind": truth.kind, "direction": truth.direction, "evidence": evidence}


def synthetic_report(root, protocol, seed, policy):
    records = {mode: {
        "totals": Counter(), "control_by_noise": defaultdict(Counter),
        "by_kind_direction": defaultdict(Counter), "delays": defaultdict(list),
    } for mode in ("per_point", "incident_policy")}
    start = None
    cases = 0
    channels = Counter()
    transitions = Counter()
    missed = []
    policy_version = policy.version
    grace = protocol["matching"]["grace_calendar_days"]
    for case, metrics, scoring in development_scoring(root, protocol, seed, (HistoryUpdate.ALL_ELIGIBLE,)):
        scores = scoring[HistoryUpdate.ALL_ELIGIBLE]
        cases += 1
        start = case.evaluation_start
        replay = replay_incidents(IncidentMachine(metrics, policy), scores, as_of=scores[-1].result.scored_at)
        channels.update(entry.channel for entry in replay.notifications)
        transitions.update(entry.reason for entry in replay.transitions)
        summarize_case(records["per_point"], per_point_notifications(scores, metrics, policy), case, grace)
        result = summarize_case(records["incident_policy"], projected_reports(replay.notifications), case, grace)
        if result.fn:
            missed.append(summarize_missed(case, scores, metrics, policy))
    for record in records.values():
        delays = record.pop("delays")
        for group, stats in record["by_kind_direction"].items():
            stats["event_recall"] = stats["matched"] / stats["events"]
            if group.startswith(("step/", "pulse/")):
                stats["timely_recall"] = stats["timely"] / stats["events"]
            if delays[group]:
                total, additional = zip(*delays[group])
                stats["median_total_delay_hours"] = median(total) / 3600
                stats["median_additional_delay_hours"] = median(additional) / 3600
    baseline = records["per_point"]["totals"]
    grouped = records["incident_policy"]["totals"]
    reduction = (baseline["notifications"] - grouped["notifications"]) / baseline["notifications"] if baseline["notifications"] else None
    return {
        "stage": "S5", "dataset": "synthetic", "split": "development",
        "seed": seed, "cases": cases, "development_start": start,
        "policy": to_dict(policy), "policy_version": policy_version,
        "comparison": records, "notification_reduction": reduction,
        "incident_notification_channels": channels, "incident_transition_reasons": transitions,
        "missed_cases": missed,
    }


def retail_report(root, policy):
    config, adapted, _, scores = retail_scoring(root)
    replay = replay_incidents(IncidentMachine(config.metrics, policy), scores,
                              as_of=adapted.quality_report.as_of)
    return {
        "stage": "S5", "dataset": config.dataset.dataset_id, "split": "retrospective",
        "policy_version": policy.version, "candidate_points": sum(row.candidate is True for row in scores),
        "per_point_notifications": len(per_point_notifications(scores, config.metrics, policy)),
        "incident_notifications": len(replay.notifications),
        "incident_status_counts": Counter(item.state.value for item in replay.incidents),
        "notification_channels": Counter(item.channel for item in replay.notifications),
        "notifications": replay.notifications, "ignored": replay.ignored,
        "label_status": "Incomplete anomaly labels; results describe notification volume.",
    }


def main():
    root = project_root()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", type=Path, default=root / "configs/s5_alerts.yml")
    parser.add_argument("--retail", action="store_true")
    parser.add_argument("--seed", type=int, default=101)
    args = parser.parse_args()
    try:
        policy = load_alert_policy(args.policy, root=root)
        with (root / "configs/s0_protocol.json").open(encoding="utf-8") as stream:
            protocol = json.load(stream)
        if args.retail:
            report = retail_report(root, policy)
        else:
            if args.seed not in protocol["synthetic"]["development_seeds"]:
                parser.error("seed must be a registered development seed")
            report = synthetic_report(root, protocol, args.seed, policy)
    except ContractError as exc:
        parser.exit(2, f"{exc}\n")
    print(json.dumps(to_dict(report), indent=2, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
