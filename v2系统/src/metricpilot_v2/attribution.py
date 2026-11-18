"""Explain incidents and reconcile decompositions with their original scores."""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from math import fsum, isclose
from types import MappingProxyType

from .contracts import (
    AttributionResult, Incident, MetricKind, MetricSpec, Observation, aware, finite, nonempty, validate_metric_value,
)
from .detectors.base import DetectionResult
from .errors import ContractError, ErrorCode
from .incidents import AlertNotification, evidence_id
from .policies import AlertPolicy, AlertRule, Confirmation
from .quality import ELIGIBLE


RTOL = ATOL = 1e-9
Scope = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class AttributionWindow:
    reference_start: datetime
    reference_end: datetime
    event_start: datetime
    event_end: datetime
    evidence_cutoff: datetime

    def __post_init__(self):
        for name in ("reference_start", "reference_end", "event_start", "event_end", "evidence_cutoff"):
            object.__setattr__(self, name, aware(getattr(self, name), f"attribution.{name}"))
        if not self.reference_start < self.reference_end <= self.event_start <= self.event_end <= self.evidence_cutoff:
            raise ContractError(ErrorCode.INVALID_TIME, "attribution.window", "expected a prior half-open reference and a visible inclusive event window")


@dataclass(frozen=True, slots=True)
class EventExplanation:
    incident_id: str
    notification_id: str
    scope: Scope
    unit: str
    impact: str
    severity_at_first_report: str
    channel: str
    policy_version: str
    rule: AlertRule | None
    confirmation: Confirmation | None
    onset_estimate: datetime
    first_reported_at: datetime
    evidence_cutoff: datetime
    retrospective: bool
    resolved_at: datetime | None
    visible_evidence_count: int
    observed_span_hours: float
    actual: float
    baseline: float
    signed_delta: float
    absolute_delta: float
    relative_delta: float | None
    direction: str
    quality: str
    delay_to_first_report_hours: float
    trigger: DetectionResult
    limitations: tuple[str, ...]


def incident_scope(incident: Incident) -> Scope:
    return incident.dataset_id, incident.entity_id, incident.metric_id


def _validate_member(incident: Incident, detection: DetectionResult) -> None:
    score = detection.result
    row = score.observation
    if row.key[:3] != incident_scope(incident):
        raise ContractError(ErrorCode.INVALID_RESULT, incident.incident_id, "score belongs to another dataset, entity or metric")
    if not score.valid or score.direction != incident.direction or evidence_id(detection) not in incident.member_alert_ids:
        raise ContractError(ErrorCode.INVALID_RESULT, incident.incident_id, "expected a valid scoring member of this incident")
    if row.timestamp < incident.started_at or score.scored_at > incident.last_evidence_at:
        raise ContractError(ErrorCode.INVALID_TIME, incident.incident_id, "score lies outside the incident evidence bounds")


def _visible_members(incident: Incident, scores: Iterable[DetectionResult], cutoff: datetime) -> tuple[DetectionResult, ...]:
    allowed = set(incident.member_alert_ids)
    found = {}
    for item in scores:
        if item.result.scored_at > cutoff:
            continue
        ident = evidence_id(item)
        if ident not in allowed:
            continue
        _validate_member(incident, item)
        if ident in found and found[ident] != item:
            raise ContractError(ErrorCode.DUPLICATE_KEY, ident, "conflicting scoring evidence")
        found[ident] = item
    return tuple(sorted(found.values(), key=lambda item: item.result.observation.timestamp))


def explain_notification(
    incident: Incident, notification: AlertNotification, metric: MetricSpec, scores: Iterable[DetectionResult],
    *, as_of: datetime | None = None, policy: AlertPolicy | None = None, dimension_data_available: bool | None = False,
) -> EventExplanation:
    """Explain the primary trigger using the scoring snapshot at first report by default."""
    cutoff = aware(as_of, "explanation.as_of") if as_of is not None else notification.notified_at
    if (notification.incident_id != incident.incident_id or notification.scope != incident_scope(incident)
            or notification.direction != incident.direction or notification.notified_at != incident.first_reported_at
            or metric.metric_id != incident.metric_id):
        raise ContractError(ErrorCode.INVALID_RESULT, incident.incident_id, "notification or metric does not belong to the incident")
    if cutoff < notification.notified_at:
        raise ContractError(ErrorCode.INVALID_TIME, incident.incident_id, "notification was not yet visible")
    if policy is not None and policy.version != notification.policy_version:
        raise ContractError(ErrorCode.INVALID_CONFIG, "explanation.policy", "policy version differs from the original first report")
    visible = _visible_members(incident, scores, cutoff)
    trigger = next((row for row in visible if evidence_id(row) == notification.evidence_id), None)
    if trigger is None:
        raise ContractError(ErrorCode.INSUFFICIENT_ATTRIBUTION_EVIDENCE, incident.incident_id, "first-report score is missing")
    score = trigger.result
    if (score.scored_at, score.observation.timestamp, score.observation.available_at) != (
        notification.notified_at, notification.evidence_timestamp, notification.evidence_available_at
    ):
        raise ContractError(ErrorCode.INVALID_RESULT, notification.notification_id, "notification times differ from scoring evidence")
    observed_through = visible[-1].result.observation.timestamp
    resolved = incident.resolved_at if incident.resolved_at is not None and incident.resolved_at <= cutoff else None
    limitations = ()
    if dimension_data_available is False:
        limitations = ("dimension_data_unavailable",)
    elif dimension_data_available is None:
        limitations = ("dimension_details_not_loaded",)
    if score.baseline is None or trigger.evidence.signed_delta is None:
        raise ContractError(ErrorCode.INSUFFICIENT_ATTRIBUTION_EVIDENCE, incident.incident_id, "original baseline or deviation is missing")
    signed_delta = trigger.evidence.signed_delta
    if not isclose(signed_delta, score.observation.value - score.baseline, rel_tol=RTOL, abs_tol=ATOL):
        raise ContractError(ErrorCode.INVALID_RESULT, incident.incident_id, "signed deviation differs from the scored actual and baseline")
    return EventExplanation(
        incident_id=incident.incident_id, notification_id=notification.notification_id, scope=notification.scope,
        unit=metric.unit, impact=notification.impact.value, severity_at_first_report=notification.severity,
        channel=notification.channel, policy_version=notification.policy_version,
        rule=policy.metric_rules.get(metric.metric_id, policy.rule) if policy is not None else None,
        confirmation=policy.confirmation if policy is not None else None,
        onset_estimate=incident.started_at, first_reported_at=notification.notified_at, evidence_cutoff=cutoff,
        retrospective=cutoff > notification.notified_at, resolved_at=resolved, visible_evidence_count=len(visible),
        observed_span_hours=(observed_through - incident.started_at).total_seconds() / 3600,
        actual=score.observation.value, baseline=score.baseline, signed_delta=signed_delta,
        absolute_delta=abs(signed_delta), relative_delta=trigger.evidence.relative_delta,
        direction=score.direction.value, quality=score.observation.quality.value,
        delay_to_first_report_hours=(notification.notified_at - incident.started_at).total_seconds() / 3600,
        trigger=trigger, limitations=limitations,
    )


@dataclass(frozen=True, slots=True)
class DimensionSlice:
    """A complete, declared disjoint breakdown of one exact observation revision."""

    observation: Observation
    dimension: str
    partition_version: str
    available_at: datetime
    values: Mapping[str, float]

    def __post_init__(self):
        row = self.observation
        nonempty(self.dimension, "dimension")
        nonempty(self.partition_version, "partition_version")
        object.__setattr__(self, "available_at", aware(self.available_at, "partition.available_at"))
        if row.quality not in ELIGIBLE or self.available_at < row.available_at:
            raise ContractError(ErrorCode.INVALID_OBSERVATION, str(row.key), "partition needs a visible quality-eligible total")
        if not isinstance(self.values, Mapping) or not self.values:
            raise ContractError(ErrorCode.INVALID_VALUE, str(row.key), "expected a nonempty partition mapping")
        groups = dict(self.values)
        for key, value in groups.items():
            nonempty(key, "partition.group")
            finite(value, f"partition.{key}")
        if not isclose(_sum(groups.values(), str(row.key)), row.value, rel_tol=RTOL, abs_tol=ATOL):
            raise ContractError(ErrorCode.INVALID_VALUE, str(row.key), "partition does not reconcile to the observed total")
        object.__setattr__(self, "values", MappingProxyType(groups))


@dataclass(frozen=True, slots=True)
class AdditiveAttribution:
    result: AttributionResult
    partition_version: str
    evidence_ids: tuple[str, ...]
    reference_sample_count: int
    historical_shares: Mapping[str, float]
    actual_by_group: Mapping[str, float]
    expected_by_group: Mapping[str, float]
    scored_actual: float
    scored_baseline: float
    total_delta: float
    residual: float


@dataclass(frozen=True, slots=True)
class RatioAttribution:
    result: AttributionResult
    evidence_id: str
    unit: str
    reference_numerator: float
    reference_denominator: float
    actual_numerator: float
    actual_denominator: float
    total_delta: float
    residual: float


def _sum(values, key: str) -> float:
    try:
        return fsum(values)
    except (OverflowError, ValueError) as exc:
        raise ContractError(ErrorCode.INVALID_VALUE, key, "numeric range exceeded during attribution") from exc


def _report(incident, version, window, method, dimension, contributions, limitations) -> AttributionResult:
    return AttributionResult(
        incident.incident_id, *incident_scope(incident), version,
        window.reference_start, window.reference_end, window.event_start, window.event_end, window.evidence_cutoff,
        method, dimension, contributions, {"conserved": True}, limitations,
    )


def _check_window(incident, window):
    if incident.first_reported_at is None or window.evidence_cutoff < incident.first_reported_at:
        raise ContractError(ErrorCode.INVALID_TIME, incident.incident_id, "attribution requires a visible report")
    if window.event_start < incident.started_at:
        raise ContractError(ErrorCode.INVALID_TIME, incident.incident_id, "event evidence starts before incident onset")


def _reference_samples(detection):
    evidence = detection.evidence
    observations = evidence.reference_observations
    visibility = evidence.reference_visible_at or tuple(row.available_at for row in observations)
    if len(observations) != len(visibility) or any(
        not row.available_at <= at <= detection.result.scored_at for row, at in zip(observations, visibility)
    ):
        raise ContractError(ErrorCode.INVALID_TIME, str(detection.result.observation.key), "invalid reference sample availability")
    return zip(observations, visibility)


def _latest_partition(index, row, cutoff):
    matching = [item for item in index[row.key] if item.observation == row and item.available_at <= cutoff]
    if not matching:
        raise ContractError(ErrorCode.INSUFFICIENT_ATTRIBUTION_EVIDENCE, str(row.key), "complete partition for the scored observation version is unavailable")
    latest_at = max(item.available_at for item in matching)
    latest = [item for item in matching if item.available_at == latest_at]
    if any(item.values != latest[0].values for item in latest[1:]):
        raise ContractError(ErrorCode.DUPLICATE_KEY, str(row.key), "conflicting dimension partitions at the same availability time")
    return latest[0].values


def decompose_additive(
    incident: Incident, metric: MetricSpec, scores: Iterable[DetectionResult], *, window: AttributionWindow,
    partitions: Iterable[DimensionSlice], dimension: str, partition_version: str, top_k: int | None = None,
    other_label: str = "__other__",
) -> AdditiveAttribution:
    """Explain scored deltas using a single prior mix, applied to the exact S4 baselines."""
    _check_window(incident, window)
    if window.reference_end > incident.started_at:
        raise ContractError(ErrorCode.INVALID_TIME, incident.incident_id, "attribution mix must be fixed by incident onset")
    if metric.kind is not MetricKind.ADDITIVE or metric.metric_id != incident.metric_id:
        raise ContractError(ErrorCode.UNSUPPORTED_METRIC, metric.metric_id, "additive attribution requires a matching additive metric")
    nonempty(dimension, "dimension")
    nonempty(partition_version, "partition_version")
    nonempty(other_label, "other_label")
    if top_k is not None and (type(top_k) is not int or top_k < 1):
        raise ContractError(ErrorCode.INVALID_CONFIG, "top_k", "expected a positive integer or null")
    visible = _visible_members(incident, scores, window.evidence_cutoff)
    selected = [item for item in visible if window.event_start <= item.result.observation.timestamp <= window.event_end]
    if not selected or selected[0].result.observation.timestamp != window.event_start or selected[-1].result.observation.timestamp != window.event_end:
        raise ContractError(ErrorCode.INSUFFICIENT_ATTRIBUTION_EVIDENCE, incident.incident_id, "event bounds must correspond to visible scored members")
    index = defaultdict(list)
    for part in partitions:
        if (part.observation.key[:3] == incident_scope(incident) and part.dimension == dimension
                and part.partition_version == partition_version and part.available_at <= window.evidence_cutoff):
            index[part.observation.key].append(part)

    # The onset score is the stable anchor even if a later interval is explained.
    onset = next((item for item in visible if item.result.observation.timestamp == incident.started_at), None)
    if onset is None:
        raise ContractError(ErrorCode.INSUFFICIENT_ATTRIBUTION_EVIDENCE, incident.incident_id, "onset score is missing")
    if any(item.result.versions != onset.result.versions for item in selected):
        raise ContractError(ErrorCode.INVALID_RESULT, incident.incident_id, "event scores have different source versions")
    reference = {}
    for row, available_at in _reference_samples(onset):
        if row.key[:3] != incident_scope(incident):
            raise ContractError(ErrorCode.INVALID_RESULT, str(row.key), "reference sample belongs to another series")
        if window.reference_start <= row.timestamp < window.reference_end and available_at <= incident.started_at:
            if row.key in reference and reference[row.key] != row:
                raise ContractError(ErrorCode.DUPLICATE_KEY, str(row.key), "conflicting historical observation versions")
            reference[row.key] = row
    if not reference:
        raise ContractError(ErrorCode.INSUFFICIENT_ATTRIBUTION_EVIDENCE, incident.incident_id, "no original S4 reference samples in the fixed prior interval")
    reference_values = defaultdict(list)
    for row in reference.values():
        for name, value in _latest_partition(index, row, incident.started_at).items():
            if name == other_label or value < 0:
                raise ContractError(ErrorCode.INVALID_VALUE, name, "historical shares require nonnegative values and a reserved other label")
            reference_values[name].append(value)
    reference_totals = {name: _sum(values, name) for name, values in reference_values.items()}
    reference_total = _sum(reference_totals.values(), dimension)
    if reference_total <= 0:
        raise ContractError(ErrorCode.INSUFFICIENT_ATTRIBUTION_EVIDENCE, dimension, "reference total must be positive for historical shares")
    ranked = sorted(reference_totals, key=lambda name: (-reference_totals[name], name))
    kept = frozenset(ranked[:top_k])

    actuals = defaultdict(list)
    baselines = []
    for item in selected:
        score = item.result
        if score.baseline is None:
            raise ContractError(ErrorCode.INVALID_RESULT, str(score.observation.key), "scored baseline is unavailable")
        baselines.append(score.baseline)
        for name, value in _latest_partition(index, score.observation, window.evidence_cutoff).items():
            if name == other_label:
                raise ContractError(ErrorCode.INVALID_VALUE, name, "other label is reserved")
            actuals[name if name in kept else other_label].append(value)
    groups = (*sorted(kept), other_label)
    shares = {name: reference_totals.get(name, 0) / reference_total for name in groups}
    shares[other_label] = _sum((value for name, value in reference_totals.items() if name not in kept), dimension) / reference_total
    actual_by_group = {name: _sum(actuals[name], name) for name in groups}
    actual = _sum((item.result.observation.value for item in selected), dimension)
    baseline = _sum(baselines, dimension)
    expected = {name: baseline * share for name, share in shares.items()}
    contributions = {name: actual_by_group[name] - expected[name] for name in groups}
    delta = actual - baseline
    summed = _sum(contributions.values(), dimension)
    if not isclose(summed, delta, rel_tol=RTOL, abs_tol=ATOL):
        raise ContractError(ErrorCode.INVALID_RESULT, dimension, "dimension contributions do not conserve scored delta")
    report = _report(incident, selected[0].result.versions, window, "historical-share-v1", dimension,
                     contributions, ("one_dimension_only", "scored_member_days_only"))
    return AdditiveAttribution(report, partition_version, tuple(evidence_id(item) for item in selected),
                               len(reference), MappingProxyType(shares), MappingProxyType(actual_by_group),
                               MappingProxyType(expected), actual, baseline, delta, summed - delta)


def decompose_ratio(
    incident: Incident, metric: MetricSpec, detection: DetectionResult, *, window: AttributionWindow,
) -> RatioAttribution:
    """Split one scored ratio point in its original unit with the S4 component references."""
    _check_window(incident, window)
    _validate_member(incident, detection)
    score, evidence = detection.result, detection.evidence
    row = score.observation
    if metric.kind is not MetricKind.RATIO or metric.metric_id != incident.metric_id:
        raise ContractError(ErrorCode.UNSUPPORTED_METRIC, metric.metric_id, "ratio attribution requires a matching ratio metric")
    if not window.event_start == window.event_end == row.timestamp or score.scored_at > window.evidence_cutoff:
        raise ContractError(ErrorCode.INVALID_TIME, str(row.key), "ratio decomposition requires one visible scored point")
    if not evidence.reference_observations or any(
        hist.key[:3] != row.key[:3] or not window.reference_start <= hist.timestamp < window.reference_end
        for hist, _ in _reference_samples(detection)
    ):
        raise ContractError(ErrorCode.INSUFFICIENT_ATTRIBUTION_EVIDENCE, str(row.key), "the declared reference must contain the exact visible S4 ratio sample")
    n0, d0, n1, d1 = evidence.numerator_reference, evidence.denominator_reference, row.numerator, row.denominator
    if d0 is None or d1 is None or d0 <= 0 or d1 <= 0:
        raise ContractError(ErrorCode.INVALID_DENOMINATOR, str(row.key), "reference and actual denominators must be positive")
    if n0 is None or n1 is None or score.baseline is None:
        raise ContractError(ErrorCode.INSUFFICIENT_ATTRIBUTION_EVIDENCE, str(row.key), "score did not supply the ratio components and baseline")
    for component in (n0, d0, n1, d1):
        finite(component, "ratio.component")
    validate_metric_value(row, metric)
    if not isclose(n0 / d0, score.baseline, rel_tol=RTOL, abs_tol=ATOL):
        raise ContractError(ErrorCode.INVALID_RESULT, str(row.key), "ratio reference does not reconcile to the scored baseline")
    contributions = {
        "numerator": ((n1 - n0) / 2) * (1 / d0 + 1 / d1),
        "denominator": (n0 / 2 + n1 / 2) * (1 / d1 - 1 / d0),
    }
    for value in contributions.values():
        finite(value, "ratio.contribution")
    total = row.value - score.baseline
    summed = _sum(contributions.values(), str(row.key))
    if not isclose(total, summed, rel_tol=RTOL, abs_tol=ATOL):
        raise ContractError(ErrorCode.INVALID_RESULT, str(row.key), "ratio components do not conserve scored delta")
    report = _report(incident, score.versions, window, "symmetric-ratio-v1", None, contributions, ())
    return RatioAttribution(report, evidence_id(detection), metric.unit, n0, d0, n1, d1, total, summed - total)
