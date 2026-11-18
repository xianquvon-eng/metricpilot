"""Run the v2 stages against one point-in-time source and persist its results."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from hashlib import file_digest
import json
from pathlib import Path
from time import perf_counter
from zoneinfo import ZoneInfo

from .adapters import csv_series, retail
from .adapters.retail_dimensions import load_retail_partitions
from .attribution import AttributionWindow, decompose_additive, decompose_ratio, explain_notification
from .calibration import CalibrationSpec, FrozenThresholds, fit_calibration
from .config import EngineConfig
from .contracts import ChangeDirection, HistoryUpdate, InputType, MetricKind, Observation, aware, to_dict
from .detectors.base import DetectionResult, replay_observations
from .detectors.seasonal_mad import SeasonalMAD
from .errors import ContractError, ErrorCode
from .evaluation import EventNotification, PointPrediction, evaluate_events, evaluate_points
from .incidents import IncidentMachine, IncidentReplay, evidence_id, replay_incidents
from .policies import AlertPolicy, evaluate_rule
from .quality import ELIGIBLE, day_start, validate_date_range
from .truth import EventKind, EventTruth, PointTruth


@dataclass(frozen=True, slots=True)
class ReplayPlan:
    as_of: datetime
    fit_start: date | None = None
    calibration_start: date | None = None
    calibration_end: date | None = None  # Exclusive.
    evaluation_start: date | None = None
    evaluation_end: date | None = None  # Inclusive.
    split: str = "custom"

    def __post_init__(self):
        object.__setattr__(self, "as_of", aware(self.as_of, "replay.as_of"))
        validate_date_range(self.fit_start, self.evaluation_end)
        validate_date_range(self.evaluation_start, self.evaluation_end)
        validate_date_range(self.fit_start, self.evaluation_start)
        validate_date_range(self.calibration_start, self.calibration_end)
        if (self.calibration_start is None) != (self.calibration_end is None):
            raise ContractError(ErrorCode.INVALID_CONFIG, "replay.calibration", "calibration needs both bounds")
        if self.calibration_start is not None:
            if self.calibration_start == self.calibration_end:
                raise ContractError(ErrorCode.INVALID_TIME, "replay.calibration", "calibration interval is empty")
            if self.fit_start is not None and self.fit_start > self.calibration_start:
                raise ContractError(ErrorCode.INVALID_TIME, "replay.fit_start", "fit period starts after calibration")
            if self.evaluation_start is None:
                object.__setattr__(self, "evaluation_start", self.calibration_end)
            if self.evaluation_start < self.calibration_end:
                raise ContractError(ErrorCode.INVALID_TIME, "replay.evaluation_start", "evaluation overlaps calibration")
            validate_date_range(self.evaluation_start, self.evaluation_end)


@dataclass(frozen=True, slots=True)
class EvaluationLabels:
    events: tuple[EventTruth, ...] | None = None
    points: tuple[PointTruth, ...] | None = None
    complete: bool = True
    grace_calendar_days: int = 0
    seed: int | None = None


@dataclass(frozen=True, slots=True)
class ReplayResult:
    scores: tuple[DetectionResult, ...]
    calibration: FrozenThresholds | None
    events: IncidentReplay


@dataclass(frozen=True, slots=True)
class RunResult:
    output_path: Path
    manifest: dict


def source_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def registered_plan(root: Path, dataset_id: str, split: str) -> ReplayPlan:
    registry = json.loads((root / "configs/datasets/registry.json").read_text(encoding="utf-8"))
    source = next((item for item in registry["datasets"] if item["dataset_id"] == dataset_id), None)
    if source is None or split not in ("development", "confirmation", "retrospective_comparison"):
        raise ContractError(ErrorCode.INVALID_CONFIG, "replay.split", "expected a registered dataset and evaluation split")
    periods = source["split_dates_inclusive"]
    if split not in periods:
        raise ContractError(ErrorCode.INVALID_CONFIG, "replay.split", f"{dataset_id} does not have a {split} split")
    evaluation_start, evaluation_end = map(date.fromisoformat, periods[split])
    calibration_start, calibration_last = map(date.fromisoformat, periods["calibration"])
    return ReplayPlan(
        day_start(evaluation_end + timedelta(days=1), ZoneInfo(source["business_timezone"])),
        fit_start=date.fromisoformat(periods["fit"][0]), calibration_start=calibration_start,
        calibration_end=calibration_last + timedelta(days=1),
        evaluation_start=evaluation_start, evaluation_end=evaluation_end, split=split,
    )


def score_stream(
    config: EngineConfig, rows: Iterable[Observation], *, plan: ReplayPlan, data_version: str,
    calibration_spec: CalibrationSpec = CalibrationSpec(),
    frozen: FrozenThresholds | None = None,
) -> tuple[tuple[DetectionResult, ...], FrozenThresholds | None]:
    """Warm up and score arrivals once, with independent business-date and visibility bounds."""
    zone = ZoneInfo(config.dataset.timezone)
    low = day_start(plan.fit_start, zone) if plan.fit_start is not None else None
    high = day_start(plan.evaluation_end + timedelta(days=1), zone) if plan.evaluation_end is not None else None
    visible = tuple(row for row in rows if row.available_at <= plan.as_of
                    and (low is None or row.timestamp >= low) and (high is None or row.timestamp < high))
    policy = config.baseline.history_update
    if plan.calibration_end is None:
        if frozen is not None or policy is HistoryUpdate.EXCLUDE_CANDIDATES:
            raise ContractError(ErrorCode.INVALID_CONFIG, "replay.calibration", "candidate exclusion or frozen thresholds require calibration bounds")
        detector = SeasonalMAD(config.dataset, config.metrics, config.baseline,
                               data_version=data_version, config_version=config.config_version)
        return _evaluation_scores(replay_observations(detector, visible, as_of=plan.as_of), plan), None

    freeze_at = day_start(plan.calibration_end, zone)
    if plan.as_of < freeze_at:
        raise ContractError(ErrorCode.INVALID_TIME, "replay.as_of", "cutoff precedes threshold freeze")
    prefix = tuple(row for row in visible if row.available_at <= freeze_at)
    suffix = (row for row in visible if row.available_at > freeze_at)
    baseline = SeasonalMAD(config.dataset, config.metrics, config.baseline,
                           data_version=data_version, config_version=config.config_version,
                           history_update=HistoryUpdate.ALL_ELIGIBLE)
    if frozen is None:
        native = replay_observations(baseline, prefix, as_of=freeze_at)
        frozen = fit_calibration(native, start=plan.calibration_start, end=plan.calibration_end,
                                 frozen_at=freeze_at, timezone=config.dataset.timezone, spec=calibration_spec)
    elif (frozen.start, frozen.end, frozen.frozen_at, frozen.timezone) != (
        plan.calibration_start, plan.calibration_end, freeze_at, config.dataset.timezone
    ):
        raise ContractError(ErrorCode.INVALID_CONFIG, "replay.calibration", "frozen model does not match the replay period")
    # At freeze, only provisional points can exist on the first evaluation day.
    # Include their exact arrivals in the output without pretending they were complete.
    at_boundary = _evaluation_scores(
        replay_observations(
            SeasonalMAD(config.dataset, config.metrics, config.baseline, data_version=data_version,
                        config_version=config.config_version, history_update=HistoryUpdate.ALL_ELIGIBLE),
            (row for row in prefix if row.timestamp >= freeze_at), as_of=freeze_at,
        ), plan,
    )
    baseline = SeasonalMAD(config.dataset, config.metrics, config.baseline,
                           data_version=data_version, config_version=config.config_version)
    baseline.fit(prefix, as_of=freeze_at)
    detected = replay_observations(baseline, suffix, as_of=plan.as_of, calibration=frozen)
    return at_boundary + _evaluation_scores(detected, plan), frozen


def _evaluation_scores(scores, plan):
    return tuple(item for item in scores if (
        (plan.evaluation_start is None or item.evidence.business_date >= plan.evaluation_start)
        and (plan.evaluation_end is None or item.evidence.business_date <= plan.evaluation_end)
    ))


def replay(
    config: EngineConfig, rows: Iterable[Observation], *, plan: ReplayPlan, policy: AlertPolicy,
    data_version: str, calibration_spec: CalibrationSpec = CalibrationSpec(),
    frozen: FrozenThresholds | None = None,
) -> ReplayResult:
    scores, model = score_stream(config, rows, plan=plan, data_version=data_version,
                                 calibration_spec=calibration_spec, frozen=frozen)
    events = replay_incidents(IncidentMachine(config.metrics, policy), scores, as_of=plan.as_of)
    return ReplayResult(scores, model, events)


def projected_notices(reports) -> tuple[EventNotification, ...]:
    return tuple(EventNotification(
        item.notification_id, item.incident_id, item.scope, item.direction,
        item.evidence_timestamp, item.evidence_available_at, item.notified_at,
    ) for item in reports)


def per_point_notices(scores, metrics, policy):
    index = {metric.metric_id: metric for metric in metrics}
    output = []
    seen = set()
    for item in scores:
        row = item.result.observation
        rule = policy.metric_rules.get(row.metric_id, policy.rule)
        decision = evaluate_rule(item, index[row.metric_id], rule)
        if decision.verdict != "candidate" or row.key in seen:
            continue
        seen.add(row.key)
        ident = evidence_id(item)
        output.append(EventNotification(ident, ident, row.key[:3], decision.direction,
                                        row.timestamp, row.available_at, item.result.scored_at))
    return tuple(output)


def _latest_scores(scores):
    # Replay is already sorted by actual availability and scoring time.
    return {item.result.observation.key: item for item in scores}


def evaluate(result: ReplayResult, labels: EvaluationLabels, config: EngineConfig, plan: ReplayPlan) -> dict:
    notices = projected_notices(result.events.notifications)
    detected = _latest_scores(result.scores)
    zone = ZoneInfo(config.dataset.timezone)
    metrics = {metric.metric_id: metric for metric in config.metrics}

    def in_scope(scope, timestamp):
        day = timestamp.astimezone(zone).date()
        return (scope[0] == config.dataset.dataset_id and scope[1] in config.dataset.entities and scope[2] in metrics
                and (plan.evaluation_start is None or day >= plan.evaluation_start)
                and (plan.evaluation_end is None or day <= plan.evaluation_end))

    event_truth = None if labels.events is None else tuple(
        item for item in labels.events if in_scope(item.scope, item.start) and item.end_available_at <= plan.as_of
    )
    point_truth = None if labels.points is None else tuple(
        label for label in labels.points if in_scope(label.observation.key[:3], label.observation.timestamp)
        and label.observation.available_at <= plan.as_of
    )
    point_results = []
    for key, row in detected.items() if point_truth is not None else ():
        if row.candidate is None:
            point_results.append(PointPrediction(key, None, row.result.reason or row.calibration_reason
                                                 or ErrorCode.INSUFFICIENT_CALIBRATION))
        else:
            point_results.append(PointPrediction(key, row.result.direction if row.candidate else ChangeDirection.FLAT))
    point_report = evaluate_points(point_truth, point_results, complete_labels=labels.complete)
    event_report = evaluate_events(event_truth, notices, complete_labels=labels.complete,
                                   grace_calendar_days=labels.grace_calendar_days,
                                   timely_limits={EventKind.PULSE: timedelta(0), EventKind.STEP: timedelta(days=2)})
    coverage = defaultdict(Counter)
    for key, row in detected.items():
        quality = row.result.observation.quality
        group = coverage[key[:3]]
        group["points"] += 1
        group[f"quality:{quality.value}"] += 1
        group["eligible"] += quality in ELIGIBLE
        group["scored"] += row.result.valid
        group["classified"] += row.candidate is not None
        if row.result.reason is not None:
            group[f"unscored:{row.result.reason.value}"] += 1
        if row.calibration_reason is not None:
            group[f"calibration:{row.calibration_reason.value}"] += 1
    for alert in notices:
        coverage[alert.scope]["first_notifications"] += 1
    total = Counter()
    for values in coverage.values():
        total.update(values)
    return {
        "point_metrics": point_report, "event_metrics": event_report,
        "coverage": _rates(total),
        "by_series": [{"scope": key, "kind": metrics[key[2]].kind.value, **_rates(values)}
                      for key, values in sorted(coverage.items())],
    }


def _rates(counts):
    return {
        "counts": dict(counts),
        "scorable_coverage_on_quality_eligible": counts["scored"] / counts["eligible"] if counts["eligible"] else None,
        "scorable_coverage_all_days": counts["scored"] / counts["points"] if counts["points"] else None,
        "first_notifications_per_100_scorable_series_days":
            100 * counts["first_notifications"] / counts["scored"] if counts["scored"] else None,
    }


def _explanations(config: EngineConfig, result: ReplayResult, policy: AlertPolicy, dimension, cutoff):
    by_id = {evidence_id(item): item for item in result.scores}
    incidents = {item.incident_id: item for item in result.events.incidents}
    metrics = {metric.metric_id: metric for metric in config.metrics}
    zone = ZoneInfo(config.dataset.timezone)
    contexts = []
    for notice in result.events.notifications:
        incident, metric = incidents[notice.incident_id], metrics[notice.scope[2]]
        members = [by_id[ident] for ident in incident.member_alert_ids]
        members = [item for item in members if item.result.scored_at <= notice.notified_at]
        trigger = by_id[notice.evidence_id]
        onset = next(item for item in members if item.result.observation.timestamp == incident.started_at)
        contexts.append((notice, incident, metric, members, trigger, onset))

    indexed = defaultdict(list)
    if dimension is not None:
        name, column = dimension
        required = (row for _, _, metric, members, _, onset in contexts if metric.kind is MetricKind.ADDITIVE
                    for row in (*onset.evidence.reference_observations, *(item.result.observation for item in members)))
        for part in load_retail_partitions(config, required, dimension=name, column=column,
                                           partition_version=f"retail-{column}-v1", as_of=cutoff):
            indexed[part.observation.key[:3]].append(part)

    for notice, incident, metric, members, trigger, onset in contexts:
        attempted = dimension is not None and metric.kind is MetricKind.ADDITIVE
        basic = explain_notification(incident, notice, metric, members, policy=policy, dimension_data_available=False)
        attributed, reason = None, None
        point = trigger.result.observation.timestamp
        try:
            if metric.kind is MetricKind.RATIO:
                window = AttributionWindow(day_start(trigger.evidence.window_start, zone), point, point, point, notice.notified_at)
                attributed = decompose_ratio(incident, metric, trigger, window=window)
            elif attempted:
                name, column = dimension
                window = AttributionWindow(day_start(onset.evidence.window_start, zone), incident.started_at,
                                           incident.started_at, point, notice.notified_at)
                attributed = decompose_additive(incident, metric, members, window=window, partitions=indexed[notice.scope],
                                                dimension=name, partition_version=f"retail-{column}-v1", top_k=10)
                basic = explain_notification(incident, notice, metric, members, policy=policy, dimension_data_available=True)
        except ContractError as exc:
            reason = {"code": exc.code.value, "reason": exc.reason}
        yield {"explanation": basic, "attribution": attributed, "attribution_reason": reason}


def run(
    config: EngineConfig, *, plan: ReplayPlan, policy: AlertPolicy, labels: EvaluationLabels = EvaluationLabels(),
    calibration_spec: CalibrationSpec = CalibrationSpec(), retail_dimension: tuple[str, str] | None = None,
) -> RunResult:
    """Adapt, replay, explain, evaluate and atomically publish one run."""
    from .artifacts import publish

    if retail_dimension is not None and config.dataset.input_type is not InputType.RETAIL_TRANSACTIONS:
        raise ContractError(ErrorCode.INVALID_CONFIG, "retail_dimension", "requires a retail transaction source")
    begin = perf_counter()
    source = config.input_path
    data_version = source_digest(source)
    options = {"start": plan.fit_start, "end": plan.evaluation_end}
    if config.dataset.input_type is InputType.RETAIL_TRANSACTIONS:
        imported = retail.load_observations(config, plan.as_of, **options)
        stream = imported.observations
    else:
        imported, stream = csv_series.load_replay(config, plan.as_of, **options)
    result = replay(config, stream, plan=plan, policy=policy, data_version=data_version, calibration_spec=calibration_spec)
    evaluation = evaluate(result, labels, config, plan)
    explanations = tuple(_explanations(config, result, policy, retail_dimension, plan.as_of))
    if source_digest(source) != data_version:
        raise ContractError(ErrorCode.INVALID_OBSERVATION, config.dataset.source, "source changed during replay")
    return publish(config, plan, policy, data_version, imported.quality_report, result, evaluation,
                   explanations, elapsed_since=begin, seed=labels.seed, calibration_spec=calibration_spec,
                   retail_dimension=retail_dimension)
