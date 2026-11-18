"""Point-in-time state machine and notifications for S5."""

from collections import Counter, deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from .contracts import ChangeDirection, Incident, IncidentState, MetricSpec, Observation, QualityStatus, aware
from .detectors.base import DetectionResult
from .errors import ContractError, ErrorCode
from .policies import (
    AlertPolicy, ConfirmationMode, GapAction, Impact, RuleDecision, Verdict, evaluate_rule, stable_id,
)


Scope = tuple[str, str, str]
DIRECTIONS = (ChangeDirection.UP, ChangeDirection.DOWN)


@dataclass(frozen=True, slots=True)
class AlertNotification:
    notification_id: str
    incident_id: str
    scope: Scope
    direction: ChangeDirection
    impact: Impact
    severity: str
    channel: str
    evidence_id: str
    evidence_timestamp: datetime
    evidence_available_at: datetime
    notified_at: datetime
    policy_version: str


@dataclass(frozen=True, slots=True)
class IncidentTransition:
    previous: str
    current: str
    at: datetime
    reason: str
    incident: Incident


@dataclass(frozen=True, slots=True)
class IncidentStep:
    decision: RuleDecision
    transitions: tuple[IncidentTransition, ...] = ()
    notifications: tuple[AlertNotification, ...] = ()
    ignored_reason: str | None = None


@dataclass(frozen=True, slots=True)
class IncidentReplay:
    incidents: tuple[Incident, ...]
    notifications: tuple[AlertNotification, ...]
    ignored: dict[str, int]
    transitions: tuple[IncidentTransition, ...] = ()


@dataclass(slots=True)
class _Pending:
    # Frequency mode keeps the most recent valid days, including non-hits.
    slots: deque[RuleDecision | None] = field(default_factory=deque)
    # Elapsed mode retains the start and the last evidence across paused days.
    elapsed_hits: list[RuleDecision] = field(default_factory=list)
    elapsed_seconds: float = 0
    anchor: RuleDecision | None = None

    def hits(self) -> list[RuleDecision]:
        return self.elapsed_hits if self.elapsed_hits else [point for point in self.slots if point is not None]


@dataclass(slots=True)
class _Track:
    pending: _Pending | None = None
    firing: Incident | None = None
    normal_run: int = 0
    last_resolution: datetime | None = None


@dataclass(slots=True)
class _Series:
    latest_clock: datetime | None = None
    latest_qualified_day: datetime | None = None
    tracks: dict[ChangeDirection, _Track] = field(default_factory=dict)


def evidence_id(detection: DetectionResult) -> str:
    row = detection.result.observation
    return stable_id("evidence", [*row.key[:3], row.timestamp.isoformat(),
                                  row.available_at.isoformat(), row.revision_id])


class IncidentMachine:
    """One independent state per dataset, entity, metric and change direction."""

    def __init__(self, metrics: Sequence[MetricSpec], policy: AlertPolicy):
        self.metrics = {metric.metric_id: metric for metric in metrics}
        if not self.metrics or len(self.metrics) != len(metrics):
            raise ContractError(ErrorCode.INVALID_CONFIG, "incident.metrics", "provide distinct metric IDs")
        unknown = policy.metric_rules.keys() - self.metrics.keys()
        if unknown:
            raise ContractError(ErrorCode.INVALID_CONFIG, "metric_rules", f"unknown metric IDs: {', '.join(sorted(unknown))}")
        self.policy = policy
        self.policy_version = policy.version
        self._series: dict[Scope, _Series] = {}
        self._arrivals: dict[tuple, Observation] = {}
        self._resolved: list[Incident] = []
        self.latest_scored_at: datetime | None = None

    @property
    def incidents(self) -> tuple[Incident, ...]:
        records = list(self._resolved)
        for series in self._series.values():
            for track in series.tracks.values():
                if track.firing:
                    records.append(track.firing)
                if track.pending:
                    records.append(self._pending_record(track.pending))
        return tuple(sorted(records, key=lambda item: (item.started_at, item.incident_id)))

    def process(self, detection: DetectionResult) -> IncidentStep:
        """Process a scored arrival. Replaying a consumed arrival produces no new report."""
        result = detection.result
        row = result.observation
        scope = row.key[:3]
        now = result.scored_at
        metric = self.metrics.get(row.metric_id)
        if metric is None:
            raise ContractError(ErrorCode.INVALID_CONFIG, row.metric_id, "metric has no alert policy")
        decision = evaluate_rule(detection, metric, self.policy.metric_rules.get(row.metric_id, self.policy.rule))
        previous = self._arrivals.get((row.key, row.available_at))
        if previous is not None:
            if previous != row:
                raise ContractError(ErrorCode.DUPLICATE_KEY, str(row.key), "conflicting incident input at the same availability time")
            return IncidentStep(decision, ignored_reason="replayed_arrival")

        series = self._series.setdefault(scope, _Series())
        if series.latest_clock is not None and now < series.latest_clock:
            raise ContractError(ErrorCode.INVALID_TIME, str(row.key), "incident inputs must follow scoring time")
        self._arrivals[(row.key, row.available_at)] = row
        series.latest_clock = now
        if self.latest_scored_at is None or now > self.latest_scored_at:
            self.latest_scored_at = now
        if series.latest_qualified_day is not None and row.timestamp <= series.latest_qualified_day:
            return IncidentStep(decision, ignored_reason="already_evaluated_or_older_business_day")

        is_gap = decision.verdict in (Verdict.UNKNOWN, Verdict.NON_TRADING)
        if not is_gap:
            series.latest_qualified_day = row.timestamp
        if decision.verdict is Verdict.CANDIDATE:
            series.tracks.setdefault(decision.direction, _Track())

        transitions: list[IncidentTransition] = []
        notifications: list[AlertNotification] = []
        for direction in DIRECTIONS:
            track = series.tracks.get(direction)
            if track is None:
                continue
            self._expire_pending(track, now, transitions)
            if is_gap:
                self._apply_gap(track, decision, now, transitions)
                continue

            hit = decision.verdict is Verdict.CANDIDATE and decision.direction is direction
            if track.firing:
                self._update_firing(track, decision, hit, now, transitions)
                continue
            if hit or track.pending:
                self._update_pending(track, decision, hit, now, transitions, notifications)
        return IncidentStep(decision, tuple(transitions), tuple(notifications))

    def _pending_record(self, pending: _Pending) -> Incident:
        hits = pending.hits()
        first, last = hits[0].detection.result, hits[-1].detection.result
        scope = first.observation.key[:3]
        direction = hits[0].direction
        incident_id = stable_id("incident", [*scope, direction.value,
                                            first.observation.timestamp.isoformat(), self.policy_version])
        return Incident(incident_id, *scope, direction, first.observation.timestamp, last.scored_at,
                        IncidentState.PENDING, "warning", first.versions,
                        member_alert_ids=tuple(evidence_id(hit.detection) for hit in hits))

    def _expire_pending(self, track, now, transitions) -> None:
        timeout = self.policy.pending_timeout_hours
        if track.pending is None or timeout is None:
            return
        last = track.pending.hits()[-1].detection.result.scored_at
        if (now - last).total_seconds() / 3600 >= timeout:
            self._drop_pending(track, now, "pending_timeout", transitions)

    def _apply_gap(self, track, decision, now, transitions) -> None:
        quality = decision.detection.result.observation.quality
        if quality is not QualityStatus.NON_TRADING:
            track.normal_run = 0
        pending = track.pending
        if pending is None:
            return
        if self.policy.gaps.action(quality) is GapAction.RESET_PENDING:
            self._drop_pending(track, now, f"gap_reset:{quality.value}", transitions)
        else:
            pending.anchor = None

    def _drop_pending(self, track, now, reason, transitions) -> None:
        record = self._pending_record(track.pending)
        track.pending = None
        transitions.append(IncidentTransition("pending", "normal", now, reason, record))

    def _update_firing(self, track, decision, hit, now, transitions) -> None:
        current = track.firing
        if hit:
            track.normal_run = 0
            severity = "critical" if decision.immediate else current.severity
            track.firing = replace(current, severity=severity, last_evidence_at=now,
                                   member_alert_ids=(*current.member_alert_ids, evidence_id(decision.detection)))
            return
        if decision.verdict is not Verdict.NORMAL:
            track.normal_run = 0
            return
        track.normal_run += 1
        if track.normal_run >= self.policy.recovery_observations:
            resolved = replace(current, state=IncidentState.RESOLVED, resolved_at=now)
            self._resolved.append(resolved)
            track.firing = None
            track.normal_run = 0
            track.last_resolution = now
            transitions.append(IncidentTransition("firing", "resolved", now, "normal_evidence", resolved))

    def _update_pending(self, track, decision, hit, now, transitions, notifications) -> None:
        before = track.pending
        window = self.policy.confirmation
        if window.mode is ConfirmationMode.ELAPSED and not hit:
            self._drop_pending(track, now, "interrupted_elapsed_evidence", transitions)
            return
        pending = before or _Pending()
        if window.mode is ConfirmationMode.FREQUENCY:
            pending.slots.append(decision if hit else None)
            if len(pending.slots) > window.window_observations:
                # Keep the last nonempty snapshot for the transition if the final hit ages out.
                if not any(item is not None for item in tuple(pending.slots)[1:]):
                    pending.slots.pop()
                    self._drop_pending(track, now, "frequency_window_expired", transitions)
                    return
                pending.slots.popleft()
            ready = len(pending.hits()) >= window.min_candidates
        else:
            anchor = pending.anchor
            if anchor is not None and decision.detection.evidence.business_date - anchor.detection.evidence.business_date == timedelta(days=1):
                elapsed = decision.detection.result.observation.timestamp - anchor.detection.result.observation.timestamp
                pending.elapsed_seconds += elapsed.total_seconds()
            pending.anchor = decision
            pending.elapsed_hits.append(decision)
            ready = pending.elapsed_seconds / 3600 >= window.min_elapsed_hours
        track.pending = pending
        current = self._pending_record(pending)
        if before is None:
            transitions.append(IncidentTransition("normal", "pending", now, "candidate", current))
        if not hit:
            return
        cooling = track.last_resolution is not None and (
            now - track.last_resolution
        ).total_seconds() / 3600 < self.policy.cooldown_hours
        if decision.immediate or (ready and not cooling):
            self._fire(track, current, decision, now, transitions, notifications)

    def _fire(self, track, pending, decision, now, transitions, notifications) -> None:
        row = decision.detection.result.observation
        severity, channel = ("critical", "immediate") if decision.immediate else ("warning", "confirmed")
        incident = replace(pending, state=IncidentState.FIRING, severity=severity, first_reported_at=now)
        track.pending = None
        track.firing = incident
        notice_id = stable_id("first-report", [incident.incident_id])
        transitions.append(IncidentTransition("pending", "firing", now, channel, incident))
        notifications.append(AlertNotification(
            notice_id, incident.incident_id, row.key[:3], incident.direction, decision.impact, severity, channel,
            evidence_id(decision.detection), row.timestamp, row.available_at, now, self.policy_version,
        ))


def replay_incidents(machine: IncidentMachine, scores: Iterable[DetectionResult], *, as_of: datetime) -> IncidentReplay:
    cutoff = aware(as_of, "as_of")
    if machine.latest_scored_at is not None and cutoff < machine.latest_scored_at:
        raise ContractError(ErrorCode.INVALID_TIME, "incident.as_of", "use a fresh machine to replay an earlier cutoff")
    ordered = sorted((item for item in scores if item.result.scored_at <= cutoff),
                     key=lambda item: (item.result.scored_at, item.result.observation.timestamp,
                                       item.result.observation.key[:3], item.result.observation.available_at))
    ignored: Counter[str] = Counter()
    notifications = []
    transitions = []
    for item in ordered:
        outcome = machine.process(item)
        notifications.extend(outcome.notifications)
        transitions.extend(outcome.transitions)
        if outcome.ignored_reason is not None:
            ignored[outcome.ignored_reason] += 1
    return IncidentReplay(machine.incidents, tuple(notifications), dict(ignored), tuple(transitions))
