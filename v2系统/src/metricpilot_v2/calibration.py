"""Fit and freeze per-series empirical thresholds using historical scores."""

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime
from hashlib import sha256
import json
from math import ceil
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .contracts import ChangeDirection, MonitorDirection, Versions, aware, finite, to_dict
from .detectors.base import DetectionResult
from .errors import ContractError, ErrorCode
from .quality import day_start, validate_date_range


METHOD = "nearest-rank-v1"


@dataclass(frozen=True, slots=True)
class CalibrationSpec:
    quantile: float = 0.99
    min_scores: int = 30

    def __post_init__(self):
        finite(self.quantile, "calibration.quantile")
        if not 0 < self.quantile <= 1 or type(self.min_scores) is not int or self.min_scores < 1:
            raise ContractError(ErrorCode.INVALID_CONFIG, "calibration", "expected quantile in (0,1] and positive minimum sample size")


@dataclass(frozen=True, slots=True)
class SeriesThreshold:
    scope: tuple[str, str, str]
    sample_count: int
    threshold: float | None


@dataclass(frozen=True, slots=True)
class FrozenThresholds:
    start: date
    end: date
    frozen_at: datetime
    timezone: str
    spec: CalibrationSpec
    source_versions: Versions | None
    entries: tuple[SeriesThreshold, ...]
    version: str
    method: str = METHOD

    def threshold_for(self, scope: tuple[str, str, str]) -> SeriesThreshold | None:
        index = bisect_left(self.entries, scope, key=lambda entry: entry.scope)
        if index < len(self.entries) and self.entries[index].scope == scope:
            return self.entries[index]
        return None

    def apply(self, detection: DetectionResult) -> DetectionResult:
        """Classify a visible score using the already frozen threshold."""
        row = detection.result
        day = row.observation.timestamp.astimezone(ZoneInfo(self.timezone)).date()
        if day != detection.evidence.business_date:
            raise ContractError(ErrorCode.INVALID_TIME, str(row.observation.key), "calibration business date differs from the detector")
        if row.scored_at < self.frozen_at:
            raise ContractError(ErrorCode.INVALID_TIME, str(row.observation.key), "threshold was not yet frozen")
        if self.source_versions is not None and (row.versions.config, row.versions.detector) != (
            self.source_versions.config, self.source_versions.detector
        ):
            raise ContractError(ErrorCode.INVALID_RESULT, str(row.observation.key), "threshold config and detector provenance differ")
        if row.versions.calibration not in ("uncalibrated", self.version):
            raise ContractError(ErrorCode.INVALID_RESULT, str(row.observation.key), "score already has a different calibration")

        result = replace(row, versions=replace(row.versions, calibration=self.version))
        if day < self.end:
            # Late historical revisions may update history without using a later threshold.
            return replace(detection, result=result, threshold=None, candidate=None,
                           calibration_reason=ErrorCode.OUTSIDE_CALIBRATION_USE)
        entry = self.threshold_for(row.observation.key[:3])
        threshold = entry.threshold if entry else None
        if threshold is None:
            return replace(detection, result=result, threshold=None, candidate=None,
                           calibration_reason=ErrorCode.INSUFFICIENT_CALIBRATION)
        candidate = None
        if row.valid:
            direction_allowed = row.direction in (ChangeDirection.UP, ChangeDirection.DOWN) and (
                detection.monitor_direction is MonitorDirection.BOTH
                or row.direction.value == detection.monitor_direction.value
            )
            candidate = direction_allowed and row.score > threshold
        return replace(detection, result=result, threshold=threshold, candidate=candidate, calibration_reason=None)


def fit_calibration(
    detections: Iterable[DetectionResult], *, start: date, end: date, frozen_at: datetime,
    timezone: str, spec: CalibrationSpec = CalibrationSpec(),
) -> FrozenThresholds:
    """Use visible scores in the half-open calibration interval [start, end)."""
    validate_date_range(start, end)
    try:
        zone = ZoneInfo(timezone)
    except (ValueError, TypeError, ZoneInfoNotFoundError) as exc:
        raise ContractError(ErrorCode.INVALID_TIME, "calibration.timezone", "unknown IANA timezone") from exc
    freeze = aware(frozen_at, "calibration.frozen_at")
    if start >= end or freeze < day_start(end, zone):
        raise ContractError(ErrorCode.INVALID_TIME, "calibration", "freeze must follow a nonempty calibration period")
    grouped = defaultdict(list)
    newest = {}
    source_versions = None
    for detection in detections:
        result = detection.result
        day = result.observation.timestamp.astimezone(zone).date()
        if day < start or day >= end or result.scored_at > freeze:
            continue
        if detection.evidence.business_date != day:
            raise ContractError(ErrorCode.INVALID_TIME, str(result.observation.key), "calibration business date differs from the detector")
        if result.versions.calibration != "uncalibrated":
            raise ContractError(ErrorCode.INVALID_RESULT, str(result.observation.key), "calibration requires native uncalibrated scores")
        if source_versions is None:
            source_versions = result.versions
        elif result.versions != source_versions:
            raise ContractError(ErrorCode.INVALID_RESULT, str(result.observation.key), "calibration scores must share source provenance")
        key = result.observation.key
        previous = newest.get(key)
        if previous is None or previous.scored_at < result.scored_at:
            newest[key] = result
        elif previous.scored_at == result.scored_at and previous != result:
            raise ContractError(ErrorCode.DUPLICATE_KEY, str(key), "conflicting calibration scores at the same time")
    for key, result in newest.items():
        values = grouped[key[:3]]
        if result.valid:
            values.append(result.score)

    entries = []
    for scope, values in sorted(grouped.items()):
        threshold = None
        if len(values) >= spec.min_scores:
            threshold = sorted(values)[ceil(spec.quantile * len(values)) - 1]
        entries.append(SeriesThreshold(scope, len(values), threshold))
    model = FrozenThresholds(start, end, freeze, timezone, spec, source_versions, tuple(entries), "")
    payload = to_dict(model)
    payload.pop("version")
    digest = sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()
    return replace(model, version=f"{METHOD}:{digest}")
