"""Evaluate explicit labels and predictions without invoking a detector."""

from collections import Counter, defaultdict, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .contracts import ChangeDirection, aware, enum_value, nonempty
from .errors import ContractError, ErrorCode
from .truth import EventKind, EventTruth, PointKey, PointTruth, SCORABLE_QUALITY, Scope, validate_scope


@dataclass(frozen=True, slots=True)
class MetricValue:
    value: float | None
    reason: str | None = None


def _rate(numerator: int, denominator: int, reason: str) -> MetricValue:
    return MetricValue(numerator / denominator) if denominator else MetricValue(None, reason)


@dataclass(frozen=True, slots=True)
class PointPrediction:
    key: PointKey
    direction: ChangeDirection | None
    reason: ErrorCode | None = None

    def __post_init__(self):
        if not isinstance(self.key, tuple) or len(self.key) != 4:
            raise ContractError(ErrorCode.INVALID_VALUE, "point_prediction.key", "expected a logical observation key")
        validate_scope(self.key[:3], "point_prediction.key")
        object.__setattr__(self, "key", (*self.key[:3], aware(self.key[3], "point_prediction.timestamp")))
        if self.direction is None:
            object.__setattr__(self, "reason", enum_value(ErrorCode, self.reason, "point_prediction.reason"))
        elif self.reason is not None:
            raise ContractError(ErrorCode.INVALID_RESULT, str(self.key), "a scored point cannot have an unscorable reason")
        else:
            object.__setattr__(self, "direction", enum_value(ChangeDirection, self.direction, "point_prediction.direction"))


@dataclass(frozen=True, slots=True)
class PointEvaluation:
    status: str
    reason: str | None
    tp: int | None
    fp: int | None
    fn: int | None
    precision: MetricValue
    recall: MetricValue
    scorable_coverage: MetricValue
    labeled_points: int
    quality_eligible_points: int
    scored_points: int
    unadjudicated_predictions: int
    excluded_quality: dict[str, int]
    unscorable_reasons: dict[str, int]
    unscorable_miss_reasons: dict[str, int]


def evaluate_points(
    truth: Sequence[PointTruth] | None,
    predictions: Sequence[PointPrediction],
    *,
    complete_labels: bool = True,
) -> PointEvaluation:
    """A wrong direction is both an incorrect detection and a missed true direction."""
    predicted = {}
    for prediction in predictions:
        if prediction.key in predicted:
            raise ContractError(ErrorCode.DUPLICATE_KEY, str(prediction.key), "duplicate point prediction")
        predicted[prediction.key] = prediction
    seen = set()
    exclusions: Counter[str] = Counter()
    unscorable: Counter[str] = Counter()
    missed_unscorable: Counter[str] = Counter()
    tp = fp = fn = eligible = scored = 0
    for label in truth or ():
        row = label.observation
        if row.key in seen:
            raise ContractError(ErrorCode.DUPLICATE_KEY, str(row.key), "duplicate point truth")
        seen.add(row.key)
        if row.quality not in SCORABLE_QUALITY:
            exclusions[row.quality.value] += 1
            continue
        eligible += 1
        expected = label.direction
        prediction = predicted.get(row.key)
        detected = prediction.direction if prediction else None
        if detected is None:
            reason = prediction.reason.value if prediction else "NO_PREDICTION"
            unscorable[reason] += 1
            if expected is not ChangeDirection.FLAT:
                fn += 1
                missed_unscorable[reason] += 1
            continue
        scored += 1
        if detected is expected and expected is not ChangeDirection.FLAT:
            tp += 1
        elif detected is not expected:
            fp += detected is not ChangeDirection.FLAT
            fn += expected is not ChangeDirection.FLAT
    unknown = sum(key not in seen and p.direction not in (None, ChangeDirection.FLAT)
                  for key, p in predicted.items())
    reason = "no_labels" if not truth else None
    if reason is None and not complete_labels:
        reason = "incomplete_labels"
    if reason:
        fp_result = None
        precision = recall = MetricValue(None, reason)
    else:
        fp_result = fp
        precision = _rate(tp, tp + fp, "no_positive_predictions_in_labeled_scope")
        recall = _rate(tp, tp + fn, "no_positive_truth")
    return PointEvaluation("not_evaluable" if reason else "ok", reason,
                           tp if truth else None, fp_result, fn if truth else None,
                           precision, recall, _rate(scored, eligible, "no_quality_eligible_labeled_points"),
                           len(seen), eligible, scored, unknown, dict(exclusions), dict(unscorable),
                           dict(missed_unscorable))


@dataclass(frozen=True, slots=True)
class EventNotification:
    prediction_id: str
    incident_id: str
    scope: Scope
    direction: ChangeDirection
    evidence_timestamp: datetime
    evidence_available_at: datetime
    notified_at: datetime

    def __post_init__(self):
        for field in ("prediction_id", "incident_id"):
            nonempty(getattr(self, field), f"notification.{field}", ErrorCode.INVALID_RESULT)
        validate_scope(self.scope, self.prediction_id)
        direction = enum_value(ChangeDirection, self.direction, self.prediction_id)
        if direction is ChangeDirection.FLAT:
            raise ContractError(ErrorCode.INVALID_RESULT, self.prediction_id, "notifications need up or down direction")
        object.__setattr__(self, "direction", direction)
        for field in ("evidence_timestamp", "evidence_available_at", "notified_at"):
            object.__setattr__(self, field, aware(getattr(self, field), f"{self.prediction_id}.{field}"))
        if not self.evidence_timestamp <= self.evidence_available_at <= self.notified_at:
            raise ContractError(ErrorCode.INVALID_TIME, self.prediction_id, "notification precedes available evidence")


@dataclass(frozen=True, slots=True)
class EventMatch:
    truth_id: str
    prediction_id: str
    total_delay_seconds: float
    additional_delay_seconds: float


@dataclass(frozen=True, slots=True)
class Matching:
    matches: tuple[EventMatch, ...]
    missed_truth_ids: tuple[str, ...]
    unmatched_prediction_ids: tuple[str, ...]
    duplicate_prediction_ids: tuple[str, ...]


@dataclass(slots=True)
class _Edge:
    target: int
    reverse: int
    cost: tuple[int, int]
    available: bool = True


def _add_edge(graph: list[list[_Edge]], source: int, target: int, cost: tuple[int, int]) -> _Edge:
    edge = _Edge(target, len(graph[target]), cost)
    graph[target].append(_Edge(source, len(graph[source]), (-cost[0], -cost[1]), False))
    graph[source].append(edge)
    return edge


def _augment(graph: list[list[_Edge]], sink: int) -> bool:
    """Push one unit along the cheapest residual path, allowing earlier pairs to move."""
    distances = [None] * len(graph)
    parents = [None] * len(graph)
    distances[0] = (0, 0)
    queue = deque([0])
    queued = {0}
    while queue:
        source = queue.popleft()
        queued.remove(source)
        delay, order = distances[source]
        for edge in graph[source]:
            if not edge.available:
                continue
            cost = (delay + edge.cost[0], order + edge.cost[1])
            if distances[edge.target] is None or cost < distances[edge.target]:
                distances[edge.target] = cost
                parents[edge.target] = (source, edge)
                if edge.target not in queued:
                    queue.append(edge.target)
                    queued.add(edge.target)
    if parents[sink] is None:
        return False
    while sink:
        source, edge = parents[sink]
        edge.available = False
        graph[sink][edge.reverse].available = True
        sink = source
    return True


def _microseconds(delay: timedelta) -> int:
    return (delay.days * 86400 + delay.seconds) * 1_000_000 + delay.microseconds


def _assign(
    labels: Sequence[EventTruth], predictions: Sequence[EventNotification], grace: int,
) -> tuple[list[tuple[EventTruth, EventNotification]], set[str]]:
    candidates = []
    for ti, label in enumerate(labels):
        deadline = label.deadline(grace)
        zone = ZoneInfo(label.timezone)
        first_day = label.start.astimezone(zone).date()
        last_day = label.end.astimezone(zone).date()
        for pi, prediction in enumerate(predictions):
            if not label.first_available_at <= prediction.notified_at <= deadline:
                continue
            evidence_day = prediction.evidence_timestamp.astimezone(zone).date()
            if first_day <= evidence_day <= last_day:
                candidates.append((ti, pi))
    if not candidates:
        return [], set()
    prediction_start = 1 + len(labels)
    sink = prediction_start + len(predictions)
    graph = [[] for _ in range(sink + 1)]
    for ti in range(len(labels)):
        _add_edge(graph, 0, 1 + ti, (0, 0))
    for pi in range(len(predictions)):
        _add_edge(graph, prediction_start + pi, sink, (0, 0))
    edges = []
    for rank, (ti, pi) in enumerate(candidates):
        label, prediction = labels[ti], predictions[pi]
        delay = _microseconds(prediction.notified_at - label.start)
        # Exact lexicographic preference for sorted (truth ID, prediction ID) pairs.
        preference = -(1 << (len(candidates) - rank - 1))
        edge = _add_edge(graph, 1 + ti, prediction_start + pi, (delay, preference))
        edges.append((label, prediction, edge))
    while _augment(graph, sink):
        pass
    return ([(label, prediction) for label, prediction, edge in edges if not edge.available],
            {prediction.prediction_id for _, prediction, _ in edges})


def match_events(
    truth: Sequence[EventTruth],
    notifications: Sequence[EventNotification],
    *,
    grace_calendar_days: int = 0,
) -> Matching:
    """Maximize match count, minimize total delay, then break ties by IDs."""
    if type(grace_calendar_days) is not int or grace_calendar_days < 0:
        raise ContractError(ErrorCode.INVALID_CONFIG, "grace_calendar_days", "expected a nonnegative integer")
    truth_ids, prediction_ids = set(), set()
    labels_by_scope, predictions_by_scope = defaultdict(list), defaultdict(list)
    for label in sorted(truth, key=lambda row: row.event_id):
        if label.event_id in truth_ids:
            raise ContractError(ErrorCode.DUPLICATE_KEY, label.event_id, "duplicate event truth ID")
        truth_ids.add(label.event_id)
        labels_by_scope[(*label.scope, label.direction)].append(label)
    incidents, duplicate_ids = set(), set()
    for prediction in sorted(notifications, key=lambda row: (row.notified_at, row.prediction_id)):
        if prediction.prediction_id in prediction_ids:
            raise ContractError(ErrorCode.DUPLICATE_KEY, prediction.prediction_id, "duplicate notification ID")
        prediction_ids.add(prediction.prediction_id)
        incident_key = (prediction.scope, prediction.incident_id)
        if incident_key in incidents:
            duplicate_ids.add(prediction.prediction_id)
            continue
        incidents.add(incident_key)
        predictions_by_scope[(*prediction.scope, prediction.direction)].append(prediction)
    chosen = []
    candidate_ids = set()
    for scope, labels in labels_by_scope.items():
        predictions = sorted(predictions_by_scope[scope], key=lambda row: row.prediction_id)
        pairs, candidates = _assign(labels, predictions, grace_calendar_days)
        chosen.extend(pairs)
        candidate_ids.update(candidates)
    matched_truth = {label.event_id for label, _ in chosen}
    matched_prediction = {prediction.prediction_id for _, prediction in chosen}
    # An additional candidate for an already matched event is a redundant notification,
    # even when the caller assigned a different incident ID.
    duplicate_ids.update(candidate_ids - matched_prediction)
    matches = tuple(EventMatch(
        label.event_id, prediction.prediction_id,
        (prediction.notified_at - label.start).total_seconds(),
        (prediction.notified_at - label.first_available_at).total_seconds(),
    ) for label, prediction in sorted(chosen, key=lambda pair: pair[0].event_id))
    return Matching(matches, tuple(sorted(truth_ids - matched_truth)),
                    tuple(sorted(prediction_ids - matched_prediction)), tuple(sorted(duplicate_ids)))


@dataclass(frozen=True, slots=True)
class EventGroup:
    kind: EventKind
    direction: ChangeDirection
    truth_count: int
    detected: int
    recall: MetricValue
    timely_recall: MetricValue


@dataclass(frozen=True, slots=True)
class EventEvaluation:
    status: str
    reason: str | None
    tp: int | None
    fp: int | None
    fn: int | None
    notification_count: int
    precision: MetricValue
    recall: MetricValue
    duplicate_rate: MetricValue
    by_kind_direction: tuple[EventGroup, ...]
    unadjudicated_prediction_ids: tuple[str, ...]
    matching: Matching


def evaluate_events(
    truth: Sequence[EventTruth] | None,
    notifications: Sequence[EventNotification],
    *,
    complete_labels: bool = True,
    grace_calendar_days: int = 0,
    timely_limits: Mapping[EventKind, timedelta] | None = None,
) -> EventEvaluation:
    """Negative labels are implied only for a declared completely labeled replay."""
    labels = truth or ()
    matching = match_events(labels, notifications, grace_calendar_days=grace_calendar_days)
    limits = timely_limits or {}
    if any(not isinstance(limit, timedelta) or limit < timedelta(0) for limit in limits.values()):
        raise ContractError(ErrorCode.INVALID_CONFIG, "timely_limits", "expected nonnegative timedeltas")
    reason = None
    if truth is None or (not labels and not complete_labels):
        reason = "no_labels"
    elif not complete_labels:
        reason = "incomplete_labels"
    tp, fn = len(matching.matches), len(matching.missed_truth_ids)
    fp = len(matching.unmatched_prediction_ids)
    groups = defaultdict(list)
    by_truth_id = {match.truth_id: match for match in matching.matches}
    for label in labels:
        groups[(label.kind, label.direction)].append(by_truth_id.get(label.event_id))
    grouped = []
    for (kind, direction), group in sorted(groups.items()):
        detected = sum(match is not None for match in group)
        limit = limits.get(kind)
        timely = MetricValue(None, reason or "no_timeliness_limit")
        if reason is None and limit is not None:
            count = sum(match is not None and match.additional_delay_seconds <= limit.total_seconds()
                        for match in group)
            timely = _rate(count, len(group), "no_positive_truth")
        grouped.append(EventGroup(kind, direction, len(group), detected,
                                  MetricValue(None, reason) if reason else _rate(detected, len(group), "no_positive_truth"),
                                  timely))
    return EventEvaluation(
        "not_evaluable" if reason else "ok", reason,
        tp if truth is not None else None, fp if reason is None else None, fn if truth is not None else None,
        len(notifications),
        MetricValue(None, reason) if reason else _rate(tp, tp + fp, "no_notifications"),
        MetricValue(None, reason) if reason else _rate(tp, tp + fn, "no_positive_truth"),
        _rate(len(matching.duplicate_prediction_ids), len(notifications), "no_notifications"),
        tuple(grouped), matching.unmatched_prediction_ids if reason else (), matching,
    )
