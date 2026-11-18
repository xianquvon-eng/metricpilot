"""Point scoring, history and threshold interfaces used during replay."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol

from ..contracts import HistoryUpdate, MetricKind, MonitorDirection, Observation, ScoreResult, aware
from ..errors import ContractError, ErrorCode


@dataclass(frozen=True, slots=True)
class DetectorCapabilities:
    frequency: str
    metric_kinds: tuple[MetricKind, ...]
    minimum_history: int
    history_window_days: int
    training_condition: str


@dataclass(frozen=True, slots=True)
class BaselineEvidence:
    business_date: date
    window_start: date
    sample_count: int = 0
    oldest_day: date | None = None
    newest_day: date | None = None
    history_span_days: int | None = None
    raw_mad: float | None = None
    numerator_reference: float | None = None
    denominator_reference: float | None = None
    signed_delta: float | None = None
    relative_delta: float | None = None
    reference_observations: tuple[Observation, ...] = ()
    reference_visible_at: tuple[datetime, ...] = ()


@dataclass(frozen=True, slots=True)
class DetectionResult:
    result: ScoreResult
    evidence: BaselineEvidence
    monitor_direction: MonitorDirection
    history_update: HistoryUpdate
    threshold: float | None = None
    candidate: bool | None = None
    calibration_reason: ErrorCode | None = None


class Detector(Protocol):
    @property
    def capabilities(self) -> DetectorCapabilities: ...

    def fit(self, history: Iterable[Observation], *, as_of: datetime) -> None: ...
    def score(self, observation: Observation, *, as_of: datetime | None = None) -> DetectionResult: ...
    def update(self, detection: DetectionResult) -> None: ...


class Thresholds(Protocol):
    def apply(self, detection: DetectionResult) -> DetectionResult: ...


def visible_observations(
    observations: Iterable[Observation], *, as_of: datetime,
) -> tuple[Observation, ...]:
    """A stable stream in arrival order. Same-arrival earlier business days go first."""
    cutoff = aware(as_of, "as_of")
    arrivals = {}
    revisions = {}
    ordered = sorted((row for row in observations if row.available_at <= cutoff),
                     key=lambda row: (row.available_at, row.timestamp, row.key[:3]))
    for row in ordered:
        arrival_key = (row.key, row.available_at)
        old = arrivals.get(arrival_key)
        if old is not None:
            if old != row:
                raise ContractError(ErrorCode.DUPLICATE_KEY, str(row.key), "conflicting same-time arrivals")
            continue
        known = revisions.setdefault(row.key, set())
        if known and (row.revision_id is None or None in known or row.revision_id in known):
            raise ContractError(ErrorCode.DUPLICATE_KEY, str(row.key), "revisions need distinct explicit IDs")
        known.add(row.revision_id)
        arrivals[arrival_key] = row
    return tuple(arrivals.values())


def replay_observations(
    detector: Detector, observations: Iterable[Observation], *, as_of: datetime,
    calibration: Thresholds | None = None,
) -> tuple[DetectionResult, ...]:
    """Score each visible arrival once, apply any frozen thresholds, then update."""
    results = []
    for row in visible_observations(observations, as_of=as_of):
        detection = detector.score(row)
        if calibration is not None:
            detection = calibration.apply(detection)
        detector.update(detection)
        results.append(detection)
    return tuple(results)
