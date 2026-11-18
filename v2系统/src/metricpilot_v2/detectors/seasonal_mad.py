"""Causal daily seasonal median and MAD for additive, count and ratio metrics."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from math import isfinite
from statistics import median
from zoneinfo import ZoneInfo

from ..config import BaselineSpec
from ..contracts import (
    ChangeDirection, DatasetSpec, HistoryUpdate, MetricKind, MetricSpec, Observation, ScoreResult,
    Versions, aware, enum_value, validate_metric_value,
)
from ..errors import ContractError, ErrorCode
from ..quality import ELIGIBLE, day_start, is_trading_day, next_day_start
from .base import (
    BaselineEvidence, DetectionResult, DetectorCapabilities, visible_observations,
)


METHOD_VERSION = "seasonal-mad-v1"
MAD_FACTOR = 1.4826
WEEK = timedelta(days=7)


@dataclass(frozen=True, slots=True)
class _HistoryEntry:
    row: Observation
    visible_at: datetime
    eligible: bool


class SeasonalMAD:
    """One dataset with independent history for each entity and metric."""

    def __init__(
        self, dataset: DatasetSpec, metrics: Sequence[MetricSpec], baseline: BaselineSpec, *,
        data_version: str, config_version: str,
        history_update: HistoryUpdate | None = None,
    ):
        self.dataset = dataset
        self.metrics = {metric.metric_id: metric for metric in metrics}
        if not self.metrics or len(self.metrics) != len(metrics):
            raise ContractError(ErrorCode.INVALID_CONFIG, "detector.metrics", "provide distinct metric IDs")
        self.baseline = baseline
        self.zone = ZoneInfo(dataset.timezone)
        self.entities = frozenset(dataset.entities)
        self.versions = Versions(data_version, config_version, METHOD_VERSION, "uncalibrated")
        policy = baseline.history_update if history_update is None else history_update
        self.history_update = enum_value(HistoryUpdate, policy, "detector.history_update")
        self._history: dict[tuple[str, str, str, datetime], list[_HistoryEntry]] = {}

    @property
    def capabilities(self) -> DetectorCapabilities:
        return DetectorCapabilities(
            "1D", (MetricKind.ADDITIVE, MetricKind.DISTINCT_COUNT, MetricKind.RATIO),
            self.baseline.min_history, self.baseline.window_days,
            "quality-eligible visible observations on matching local weekdays",
        )

    def _scope(self, row: Observation) -> tuple[MetricSpec, date]:
        if row.dataset_id != self.dataset.dataset_id or row.entity_id not in self.entities or row.metric_id not in self.metrics:
            raise ContractError(ErrorCode.INVALID_OBSERVATION, str(row.key), "unknown dataset, entity or metric")
        day = row.timestamp.astimezone(self.zone).date()
        if row.timestamp != day_start(day, self.zone):
            raise ContractError(ErrorCode.UNSUPPORTED_FREQUENCY, str(row.key), "expected a local daily timestamp")
        return self.metrics[row.metric_id], day

    def _issue(self, row: Observation, metric: MetricSpec, day: date) -> ErrorCode | None:
        if row.quality not in ELIGIBLE:
            return row.reason or ErrorCode.INVALID_QUALITY
        if not is_trading_day(day, self.dataset):
            return ErrorCode.INVALID_QUALITY
        if row.available_at < next_day_start(day, self.zone):
            return ErrorCode.INVALID_TIME
        try:
            validate_metric_value(row, metric)
        except ContractError as exc:
            return exc.code
        return None

    def fit(self, history: Iterable[Observation], *, as_of: datetime) -> None:
        """Replace state with the visible seed history. No scores are generated."""
        seed = {}
        for row in visible_observations(history, as_of=as_of):
            metric, day = self._scope(row)
            seed.setdefault(row.key, []).append(_HistoryEntry(row, row.available_at, self._issue(row, metric, day) is None))
        self._history = seed

    def _sample(self, row: Observation, day: date, window_start: date, cutoff: datetime):
        previous_day = day - WEEK
        sample = []
        while previous_day >= window_start:
            key = (*row.key[:3], day_start(previous_day, self.zone))
            # A known but invalid/excluded revision supersedes older values at this key.
            for entry in reversed(self._history.get(key, ())):
                if entry.visible_at <= cutoff:
                    if entry.eligible:
                        sample.append((previous_day, entry))
                    break
            previous_day -= WEEK
        return sample

    def score(self, observation: Observation, *, as_of: datetime | None = None) -> DetectionResult:
        metric, day = self._scope(observation)
        cutoff = observation.available_at if as_of is None else aware(as_of, "as_of")
        if cutoff < observation.available_at:
            raise ContractError(ErrorCode.INVALID_TIME, str(observation.key), "cannot score before observation availability")
        window_start = day - timedelta(days=self.baseline.window_days)
        evidence = BaselineEvidence(day, window_start)
        issue = self._issue(observation, metric, day)
        if issue is not None:
            return self._result(observation, cutoff, metric, evidence, reason=issue)

        sample = self._sample(observation, day, window_start, cutoff)
        if sample:
            newest, oldest = sample[0][0], sample[-1][0]
            evidence = replace(evidence, sample_count=len(sample), oldest_day=oldest, newest_day=newest,
                               history_span_days=(newest - oldest).days,
                               reference_observations=tuple(item.row for _, item in reversed(sample)),
                               reference_visible_at=tuple(item.visible_at for _, item in reversed(sample)))
        if len(sample) < self.baseline.min_history:
            return self._result(observation, cutoff, metric, evidence, reason=ErrorCode.INSUFFICIENT_HISTORY)

        history = [entry.row for _, entry in sample]
        values = [float(entry.value) for entry in history]
        center = _median(values)
        mad = _median([abs(value - center) for value in values])
        baseline = center
        if metric.kind is MetricKind.RATIO:
            numerator = _median([float(entry.numerator) for entry in history])
            denominator = _median([float(entry.denominator) for entry in history])
            baseline = numerator / denominator
            evidence = replace(evidence, numerator_reference=numerator, denominator_reference=denominator)

        scale = max(mad * MAD_FACTOR, self.baseline.absolute_scale_floor,
                    self.baseline.relative_scale_floor * abs(baseline))
        deviation = float(observation.value) - baseline
        if not all(isfinite(value) for value in (baseline, mad, scale, deviation)):
            return self._result(observation, cutoff, metric, evidence, reason=ErrorCode.INVALID_VALUE)
        relative = deviation / abs(baseline) if baseline else None
        if relative is not None and not isfinite(relative):
            relative = None
        evidence = replace(evidence, raw_mad=mad, signed_delta=deviation, relative_delta=relative)
        if scale == 0:
            return self._result(observation, cutoff, metric, evidence, baseline=baseline, reason=ErrorCode.DEGENERATE_SCALE)
        score = abs(deviation) / scale
        if not isfinite(score):
            return self._result(observation, cutoff, metric, evidence, baseline=baseline, scale=scale,
                                reason=ErrorCode.INVALID_VALUE)
        direction = ChangeDirection.FLAT
        if deviation != 0:
            direction = ChangeDirection.UP if deviation > 0 else ChangeDirection.DOWN
        return self._result(observation, cutoff, metric, evidence, score=score, baseline=baseline,
                            scale=scale, direction=direction)

    def _result(self, row, cutoff, metric, evidence, *, reason=None, **fields) -> DetectionResult:
        result = ScoreResult(row, cutoff, self.versions, valid=reason is None, reason=reason, **fields)
        return DetectionResult(result, evidence, metric.monitor_direction, self.history_update)

    def update(self, detection: DetectionResult) -> None:
        """Teach the scored arrival. Unscorable warm-up points can seed later history."""
        result = detection.result
        row = result.observation
        metric, day = self._scope(row)
        if (result.versions.data, result.versions.config, result.versions.detector) != (
            self.versions.data, self.versions.config, self.versions.detector
        ) or detection.history_update is not self.history_update:
            raise ContractError(ErrorCode.INVALID_RESULT, str(row.key), "score has different detector provenance")
        if self.history_update is HistoryUpdate.EXCLUDE_CANDIDATES and result.valid and result.versions.calibration == "uncalibrated":
            raise ContractError(ErrorCode.INVALID_RESULT, str(row.key), "apply frozen thresholds before this history update")
        eligible = self._issue(row, metric, day) is None
        if self.history_update is HistoryUpdate.EXCLUDE_CANDIDATES:
            eligible = eligible and detection.candidate is not True
        entries = self._history.setdefault(row.key, [])
        if entries:
            latest = entries[-1]
            if row == latest.row:
                return
            if result.scored_at < latest.visible_at or row.available_at <= latest.row.available_at:
                raise ContractError(ErrorCode.INVALID_TIME, str(row.key), "update must follow revision arrival order")
            if row.revision_id is None or any(entry.row.revision_id in (None, row.revision_id) for entry in entries):
                raise ContractError(ErrorCode.DUPLICATE_KEY, str(row.key), "revisions need distinct explicit IDs")
        entries.append(_HistoryEntry(row, result.scored_at, eligible))


def _median(values: list[float]) -> float:
    """Avoid overflow averaging the two central finite values of the same sign."""
    if len(values) % 2:
        return median(values)
    ordered = sorted(values)
    left, right = ordered[len(ordered) // 2 - 1:len(ordered) // 2 + 1]
    if left == right:
        return left
    if (left >= 0) == (right >= 0):
        return left + (right - left) / 2
    return (left + right) / 2
