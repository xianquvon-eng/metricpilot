"""Immutable data and result contracts; no file I/O or detector implementation.

Times are timezone-aware and normalized to UTC; DatasetSpec retains the business
timezone. Incoming revisions must be selected at as_of before unique-key checks.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from datetime import UTC, date, datetime
from enum import Enum, StrEnum
import math
from pathlib import Path
from types import MappingProxyType
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import ContractError, ErrorCode


JOURNAL_KEY = ("company_id", "ledger_id", "journal_id")
JOURNAL_REVIEW_TARGETS = {"confirmed_issue": 1, "reviewed_normal": 0, "pending": None, "unreviewed": None}


class QualityStatus(StrEnum):
    OBSERVED = "observed"
    TRUE_ZERO = "true_zero"
    MISSING = "missing"
    NON_TRADING = "non_trading"
    PARTIAL = "partial"
    INVALID = "invalid"


class MetricKind(StrEnum):
    ADDITIVE = "additive"
    RATIO = "ratio"
    DISTINCT_COUNT = "distinct_count"


class Aggregation(StrEnum):
    SUM = "sum"
    RATIO_OF_SUMS = "ratio_of_sums"
    RATIO_OF_COMPONENTS = "ratio_of_components"
    DISTINCT_COUNT = "distinct_count"


class MonitorDirection(StrEnum):
    UP = "up"
    DOWN = "down"
    BOTH = "both"


class BusinessImpact(StrEnum):
    HIGHER_IS_BETTER = "higher_is_better"
    HIGHER_IS_WORSE = "higher_is_worse"
    NEUTRAL = "neutral"


class HistoryUpdate(StrEnum):
    ALL_ELIGIBLE = "all_eligible"
    EXCLUDE_CANDIDATES = "exclude_candidates"


class ChangeDirection(StrEnum):
    UP = "up"
    DOWN = "down"
    FLAT = "flat"


class InputType(StrEnum):
    AGGREGATED_CSV = "aggregated_csv"
    RETAIL_TRANSACTIONS = "retail_transactions"


class IncidentState(StrEnum):
    PENDING = "pending"
    FIRING = "firing"
    RESOLVED = "resolved"


def nonempty(value, key: str, code=ErrorCode.INVALID_CONFIG) -> None:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ContractError(code, key, "expected a nonempty string without surrounding whitespace")


def finite(value, key: str, *, optional=False) -> None:
    if optional and value is None:
        return
    try:
        valid = not isinstance(value, bool) and isinstance(value, (float, int)) and math.isfinite(value)
    except OverflowError:
        valid = False
    if not valid:
        raise ContractError(ErrorCode.INVALID_VALUE, key, "expected a finite number")


def aware(value, key: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ContractError(ErrorCode.INVALID_TIME, key, "expected a timezone-aware datetime")
    return value.astimezone(UTC)


def enum_value(cls, value, key: str, code=ErrorCode.INVALID_CONFIG):
    try:
        return cls(value)
    except (TypeError, ValueError):
        raise ContractError(code, key, f"expected one of {[v.value for v in cls]}") from None


def identifiers(values, key: str, code=ErrorCode.INVALID_CONFIG) -> tuple[str, ...]:
    if isinstance(values, str) or not isinstance(values, (tuple, list)):
        raise ContractError(code, key, "expected a list of identifiers")
    result = tuple(values)
    for value in result:
        nonempty(value, key, code)
    if len(set(result)) != len(result):
        raise ContractError(code, key, "duplicate identifiers")
    return result


@dataclass(frozen=True, slots=True)
class DatasetSpec:
    dataset_id: str
    source: str
    timezone: str
    frequency: str
    input_type: InputType
    field_mapping: Mapping[str, str]
    entities: tuple[str, ...]
    trading_weekdays: tuple[int, ...] = (0, 1, 2, 3, 4, 5, 6)
    holidays: tuple[date, ...] = ()
    availability: str = "recorded"

    def __post_init__(self):
        for name in ("dataset_id", "source", "timezone"):
            nonempty(getattr(self, name), "dataset." + name)
        try:
            ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ContractError(ErrorCode.INVALID_TIME, "dataset.timezone", "unknown IANA timezone") from None
        if self.frequency != "1D":
            raise ContractError(ErrorCode.UNSUPPORTED_FREQUENCY, "dataset.frequency", "expected daily frequency '1D'")
        object.__setattr__(self, "input_type", enum_value(InputType, self.input_type, "dataset.input_type"))
        if not isinstance(self.field_mapping, Mapping):
            raise ContractError(ErrorCode.INVALID_CONFIG, "dataset.field_mapping", "expected a mapping")
        mapping = dict(self.field_mapping)
        for key, value in mapping.items():
            nonempty(key, "dataset.field_mapping")
            nonempty(value, "dataset.field_mapping." + key)
        object.__setattr__(self, "field_mapping", MappingProxyType(mapping))
        entities = identifiers(self.entities, "dataset.entities")
        if not entities:
            raise ContractError(ErrorCode.INVALID_CONFIG, "dataset.entities", "declare at least one entity")
        object.__setattr__(self, "entities", entities)
        if not isinstance(self.trading_weekdays, (tuple, list)) or not self.trading_weekdays:
            raise ContractError(ErrorCode.INVALID_CONFIG, "dataset.trading_weekdays", "expected nonempty Python weekdays, Monday=0")
        weekdays = tuple(self.trading_weekdays)
        if any(type(d) is not int or not 0 <= d <= 6 for d in weekdays) or len(set(weekdays)) != len(weekdays):
            raise ContractError(ErrorCode.INVALID_CONFIG, "dataset.trading_weekdays", "unique weekdays must be in 0..6, Monday=0")
        object.__setattr__(self, "trading_weekdays", weekdays)
        if not isinstance(self.holidays, (tuple, list)) or any(type(d) is not date for d in self.holidays):
            raise ContractError(ErrorCode.INVALID_CONFIG, "dataset.holidays", "expected local calendar dates")
        if len(set(self.holidays)) != len(self.holidays):
            raise ContractError(ErrorCode.INVALID_CONFIG, "dataset.holidays", "duplicate dates")
        object.__setattr__(self, "holidays", tuple(self.holidays))
        if self.availability not in ("recorded", "next_local_day"):
            raise ContractError(ErrorCode.INVALID_CONFIG, "dataset.availability", "expected recorded or explicit next_local_day assumption")


@dataclass(frozen=True, slots=True)
class MetricSpec:
    metric_id: str
    unit: str
    kind: MetricKind
    aggregation: Aggregation
    monitor_direction: MonitorDirection
    business_impact: BusinessImpact
    numerator: str | None = None
    denominator: str | None = None
    minimum: float | None = None
    maximum: float | None = None
    dimensions: tuple[str, ...] = ()

    def __post_init__(self):
        nonempty(self.metric_id, "metric.metric_id")
        nonempty(self.unit, "metric.unit")
        for name, cls in (("kind", MetricKind), ("aggregation", Aggregation),
                          ("monitor_direction", MonitorDirection), ("business_impact", BusinessImpact)):
            if name == "kind" and self.kind not in tuple(MetricKind):
                raise ContractError(ErrorCode.UNSUPPORTED_METRIC, self.metric_id, "expected additive, ratio or adapter-backed distinct_count")
            object.__setattr__(self, name, enum_value(cls, getattr(self, name), "metric." + name))
        if self.kind is MetricKind.RATIO:
            if self.aggregation not in (Aggregation.RATIO_OF_SUMS, Aggregation.RATIO_OF_COMPONENTS):
                raise ContractError(ErrorCode.INVALID_CONFIG, self.metric_id, "ratios require a ratio aggregation")
            nonempty(self.numerator, self.metric_id + ".numerator")
            nonempty(self.denominator, self.metric_id + ".denominator")
            if self.numerator == self.denominator:
                raise ContractError(ErrorCode.INVALID_CONFIG, self.metric_id, "numerator and denominator must name distinct components")
        else:
            expected = Aggregation.SUM if self.kind is MetricKind.ADDITIVE else Aggregation.DISTINCT_COUNT
            if self.aggregation is not expected or self.numerator is not None or self.denominator is not None:
                raise ContractError(ErrorCode.INVALID_CONFIG, self.metric_id, f"{self.kind} requires {expected} and no ratio components")
        finite(self.minimum, self.metric_id + ".minimum", optional=True)
        finite(self.maximum, self.metric_id + ".maximum", optional=True)
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ContractError(ErrorCode.INVALID_CONFIG, self.metric_id, "minimum exceeds maximum")
        object.__setattr__(self, "dimensions", identifiers(self.dimensions, self.metric_id + ".dimensions"))


@dataclass(frozen=True, slots=True)
class Observation:
    dataset_id: str
    entity_id: str
    metric_id: str
    timestamp: datetime
    available_at: datetime
    value: float | None
    quality: QualityStatus
    numerator: float | None = None
    denominator: float | None = None
    revision_id: str | None = None
    reason: ErrorCode | None = None

    def __post_init__(self):
        for name in ("dataset_id", "entity_id", "metric_id"):
            nonempty(getattr(self, name), "observation." + name, ErrorCode.INVALID_OBSERVATION)
        for name in ("timestamp", "available_at"):
            object.__setattr__(self, name, aware(getattr(self, name), "observation." + name))
        if self.available_at < self.timestamp:
            raise ContractError(ErrorCode.INVALID_TIME, str(self.key), "available_at precedes the business timestamp")
        object.__setattr__(self, "quality", enum_value(QualityStatus, self.quality, "observation.quality", ErrorCode.INVALID_QUALITY))
        if self.reason is not None:
            object.__setattr__(self, "reason", enum_value(ErrorCode, self.reason, "observation.reason", ErrorCode.INVALID_OBSERVATION))
        for name in ("value", "numerator", "denominator"):
            finite(getattr(self, name), "observation." + name, optional=True)
        if self.quality in (QualityStatus.OBSERVED, QualityStatus.TRUE_ZERO):
            if self.value is None or self.reason is not None:
                raise ContractError(ErrorCode.INVALID_OBSERVATION, str(self.key), "observed data needs a value and no failure reason")
        if self.quality is QualityStatus.TRUE_ZERO and self.value != 0:
            raise ContractError(ErrorCode.INVALID_OBSERVATION, str(self.key), "true_zero requires value=0")
        if self.quality in (QualityStatus.MISSING, QualityStatus.NON_TRADING, QualityStatus.INVALID):
            if self.value is not None:
                raise ContractError(ErrorCode.INVALID_OBSERVATION, str(self.key), "unavailable/invalid observations must not carry a fabricated value")
        if self.quality is QualityStatus.INVALID and self.reason is None:
            raise ContractError(ErrorCode.INVALID_OBSERVATION, str(self.key), "invalid observations need a reason")
        if self.revision_id is not None:
            nonempty(self.revision_id, "observation.revision_id", ErrorCode.INVALID_OBSERVATION)

    @property
    def key(self) -> tuple[str, str, str, datetime]:
        return self.dataset_id, self.entity_id, self.metric_id, self.timestamp


def validate_observation_batch(observations: Sequence[Observation]) -> tuple[Observation, ...]:
    """Check logical uniqueness AFTER the adapter selects visible revisions."""
    result = tuple(observations)
    seen = set()
    for observation in result:
        if not isinstance(observation, Observation):
            raise ContractError(ErrorCode.INVALID_OBSERVATION, "observations", "expected Observation objects")
        if observation.key in seen:
            raise ContractError(ErrorCode.DUPLICATE_KEY, str(observation.key), "duplicate logical observation; select revisions at as_of first")
        seen.add(observation.key)
    return result


def validate_metric_value(observation: Observation, metric: MetricSpec) -> None:
    """Validate a typed record; S3 adapters will turn row failures into quality results."""
    if observation.metric_id != metric.metric_id:
        raise ContractError(ErrorCode.INVALID_OBSERVATION, str(observation.key), "metric reference does not match")
    if observation.quality not in (QualityStatus.OBSERVED, QualityStatus.TRUE_ZERO):
        return
    value = observation.value
    if metric.kind is MetricKind.RATIO:
        if observation.denominator is None or observation.denominator <= 0:
            raise ContractError(ErrorCode.INVALID_DENOMINATOR, str(observation.key), "ratio denominator must be positive")
        if observation.numerator is None:
            raise ContractError(ErrorCode.INVALID_OBSERVATION, str(observation.key), "ratio numerator is missing")
        if not math.isclose(value, observation.numerator / observation.denominator, rel_tol=1e-9, abs_tol=1e-9):
            raise ContractError(ErrorCode.INVALID_VALUE, str(observation.key), "value differs from numerator/denominator")
    elif observation.numerator is not None or observation.denominator is not None:
        raise ContractError(ErrorCode.INVALID_OBSERVATION, str(observation.key), "additive observation has ratio components")
    if metric.kind is MetricKind.DISTINCT_COUNT and (value < 0 or value % 1):
        raise ContractError(ErrorCode.INVALID_VALUE, str(observation.key), "distinct count must be a nonnegative integer")
    if (metric.minimum is not None and value < metric.minimum) or (metric.maximum is not None and value > metric.maximum):
        raise ContractError(ErrorCode.INVALID_VALUE, str(observation.key),
                            f"value outside the metric's declared range (value={value}, min={metric.minimum}, max={metric.maximum})")


@dataclass(frozen=True, slots=True)
class Versions:
    data: str
    config: str
    detector: str
    calibration: str

    def __post_init__(self):
        for field in fields(self):
            nonempty(getattr(self, field.name), "versions." + field.name, ErrorCode.INVALID_RESULT)


@dataclass(frozen=True, slots=True)
class ScoreResult:
    observation: Observation
    scored_at: datetime
    versions: Versions
    valid: bool
    score: float | None = None
    baseline: float | None = None
    scale: float | None = None
    direction: ChangeDirection | None = None
    reason: ErrorCode | None = None

    def __post_init__(self):
        if not isinstance(self.observation, Observation) or not isinstance(self.versions, Versions) or type(self.valid) is not bool:
            raise ContractError(ErrorCode.INVALID_RESULT, "score", "typed observation, versions and boolean validity required")
        object.__setattr__(self, "scored_at", aware(self.scored_at, "score.scored_at"))
        if self.scored_at < self.observation.available_at:
            raise ContractError(ErrorCode.INVALID_TIME, "score.scored_at", "data was not yet available")
        for name in ("score", "baseline", "scale"):
            finite(getattr(self, name), "score." + name, optional=True)
        if self.direction is not None:
            object.__setattr__(self, "direction", enum_value(ChangeDirection, self.direction, "score.direction", ErrorCode.INVALID_RESULT))
        if self.reason is not None:
            object.__setattr__(self, "reason", enum_value(ErrorCode, self.reason, "score.reason", ErrorCode.INVALID_RESULT))
        if self.scale is not None and self.scale <= 0:
            raise ContractError(ErrorCode.INVALID_RESULT, "score.scale", "scale must be positive when provided")
        if self.valid:
            if self.score is None or self.score < 0 or self.reason is not None or self.direction is None:
                raise ContractError(ErrorCode.INVALID_RESULT, "score", "valid results need nonnegative score, direction and no failure reason")
            if self.observation.quality not in (QualityStatus.OBSERVED, QualityStatus.TRUE_ZERO):
                raise ContractError(ErrorCode.INVALID_QUALITY, "score", "cannot score missing, partial, non-trading or invalid data")
        elif self.score is not None or self.reason is None or self.direction is not None:
            raise ContractError(ErrorCode.INVALID_RESULT, "score", "unscorable results need null score/direction and a reason")


@dataclass(frozen=True, slots=True)
class Incident:
    incident_id: str
    dataset_id: str
    entity_id: str
    metric_id: str
    direction: ChangeDirection
    started_at: datetime
    last_evidence_at: datetime
    state: IncidentState
    severity: str
    versions: Versions
    member_alert_ids: tuple[str, ...] = ()
    first_reported_at: datetime | None = None
    resolved_at: datetime | None = None

    def __post_init__(self):
        if not isinstance(self.versions, Versions):
            raise ContractError(ErrorCode.INVALID_RESULT, "incident.versions", "typed versions required")
        for name in ("incident_id", "dataset_id", "entity_id", "metric_id", "severity"):
            nonempty(getattr(self, name), "incident." + name, ErrorCode.INVALID_RESULT)
        for name, cls in (("direction", ChangeDirection), ("state", IncidentState)):
            object.__setattr__(self, name, enum_value(cls, getattr(self, name), "incident." + name, ErrorCode.INVALID_RESULT))
        if self.direction is ChangeDirection.FLAT:
            raise ContractError(ErrorCode.INVALID_RESULT, "incident.direction", "incidents must have an up or down direction")
        for name in ("started_at", "last_evidence_at"):
            object.__setattr__(self, name, aware(getattr(self, name), "incident." + name))
        for name in ("first_reported_at", "resolved_at"):
            if getattr(self, name) is not None:
                object.__setattr__(self, name, aware(getattr(self, name), "incident." + name))
        if self.last_evidence_at < self.started_at:
            raise ContractError(ErrorCode.INVALID_TIME, "incident", "last evidence precedes start")
        if self.first_reported_at is not None and not self.started_at <= self.first_reported_at <= self.last_evidence_at:
            raise ContractError(ErrorCode.INVALID_TIME, "incident", "first report must lie between start and last evidence")
        if self.state is IncidentState.PENDING and self.first_reported_at is not None:
            raise ContractError(ErrorCode.INVALID_RESULT, "incident", "pending incidents have not been reported")
        if self.state is not IncidentState.PENDING and self.first_reported_at is None:
            raise ContractError(ErrorCode.INVALID_RESULT, "incident", "firing/resolved incidents require first report time")
        if self.state is IncidentState.RESOLVED:
            if self.resolved_at is None or self.resolved_at < self.last_evidence_at:
                raise ContractError(ErrorCode.INVALID_TIME, "incident", "resolved state requires recovery time at/after last evidence")
        elif self.resolved_at is not None:
            raise ContractError(ErrorCode.INVALID_RESULT, "incident", "only resolved incidents carry recovery time")
        object.__setattr__(self, "member_alert_ids", identifiers(self.member_alert_ids, "incident.member_alert_ids", ErrorCode.INVALID_RESULT))


@dataclass(frozen=True, slots=True)
class AttributionResult:
    incident_id: str
    dataset_id: str
    entity_id: str
    metric_id: str
    versions: Versions
    reference_start: datetime
    reference_end: datetime
    event_start: datetime
    event_end: datetime
    evidence_cutoff: datetime
    method: str
    dimension: str | None
    contributions: Mapping[str, float]
    checks: Mapping[str, bool]
    limitations: tuple[str, ...] = ()
    diagnostic_ranking: tuple[str, ...] = ()

    def __post_init__(self):
        for name in ("incident_id", "dataset_id", "entity_id", "metric_id"):
            nonempty(getattr(self, name), "attribution." + name, ErrorCode.INVALID_RESULT)
        if not isinstance(self.versions, Versions):
            raise ContractError(ErrorCode.INVALID_RESULT, "attribution.versions", "typed versions required")
        nonempty(self.method, "attribution.method", ErrorCode.INVALID_RESULT)
        if self.dimension is not None:
            nonempty(self.dimension, "attribution.dimension", ErrorCode.INVALID_RESULT)
        for name in ("reference_start", "reference_end", "event_start", "event_end", "evidence_cutoff"):
            object.__setattr__(self, name, aware(getattr(self, name), "attribution." + name))
        if not self.reference_start < self.reference_end <= self.event_start <= self.event_end <= self.evidence_cutoff:
            raise ContractError(ErrorCode.INVALID_TIME, "attribution", "reference is [start,end); event bounds inclusive; evidence cannot precede event end")
        for name in ("contributions", "checks"):
            if not isinstance(getattr(self, name), Mapping):
                raise ContractError(ErrorCode.INVALID_RESULT, "attribution." + name, "expected a mapping")
            value = dict(getattr(self, name))
            for key, item in value.items():
                nonempty(key, "attribution." + name, ErrorCode.INVALID_RESULT)
                if name == "contributions":
                    finite(item, "attribution.contributions." + key)
                elif type(item) is not bool:
                    raise ContractError(ErrorCode.INVALID_RESULT, "attribution.checks." + key, "expected boolean")
            object.__setattr__(self, name, MappingProxyType(value))
        object.__setattr__(self, "limitations", identifiers(self.limitations, "attribution.limitations", ErrorCode.INVALID_RESULT))
        object.__setattr__(self, "diagnostic_ranking", identifiers(self.diagnostic_ranking, "attribution.diagnostic_ranking", ErrorCode.INVALID_RESULT))


def to_dict(value):
    """Convert contracts to JSON-compatible values without mutating their state."""
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: to_dict(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {key: to_dict(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [to_dict(item) for item in value]
    return value
