"""Labels and scope shared by the synthetic generator and evaluator."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .contracts import ChangeDirection, Observation, QualityStatus, aware, enum_value, nonempty
from .errors import ContractError, ErrorCode


Scope = tuple[str, str, str]
PointKey = tuple[str, str, str, datetime]
SCORABLE_QUALITY = frozenset((QualityStatus.OBSERVED, QualityStatus.TRUE_ZERO))


class EventKind(StrEnum):
    PULSE = "pulse"
    STEP = "step"
    TREND = "trend"


def validate_scope(scope: Scope, key: str) -> None:
    if not isinstance(scope, tuple) or len(scope) != 3:
        raise ContractError(ErrorCode.INVALID_VALUE, key, "expected (dataset_id, entity_id, metric_id)")
    for value in scope:
        nonempty(value, key, ErrorCode.INVALID_VALUE)


@dataclass(frozen=True, slots=True)
class PointTruth:
    observation: Observation
    direction: ChangeDirection = ChangeDirection.FLAT

    def __post_init__(self):
        object.__setattr__(self, "direction", enum_value(ChangeDirection, self.direction, "point_truth.direction"))
        if self.direction is not ChangeDirection.FLAT and self.observation.quality not in SCORABLE_QUALITY:
            raise ContractError(ErrorCode.INVALID_QUALITY, str(self.observation.key), "positive truth requires an eligible observation")


@dataclass(frozen=True, slots=True)
class EventTruth:
    event_id: str
    scope: Scope
    kind: EventKind
    direction: ChangeDirection
    start: datetime
    end: datetime
    first_available_at: datetime
    end_available_at: datetime
    timezone: str = "UTC"

    def __post_init__(self):
        nonempty(self.event_id, "event_truth.event_id", ErrorCode.INVALID_VALUE)
        validate_scope(self.scope, self.event_id)
        object.__setattr__(self, "kind", enum_value(EventKind, self.kind, self.event_id))
        object.__setattr__(self, "direction", enum_value(ChangeDirection, self.direction, self.event_id))
        if self.direction is ChangeDirection.FLAT:
            raise ContractError(ErrorCode.INVALID_VALUE, self.event_id, "event truth needs up or down direction")
        try:
            ZoneInfo(self.timezone)
        except (ValueError, TypeError, ZoneInfoNotFoundError) as exc:
            raise ContractError(ErrorCode.INVALID_TIME, self.event_id, "expected an IANA timezone") from exc
        for name in ("start", "end", "first_available_at", "end_available_at"):
            object.__setattr__(self, name, aware(getattr(self, name), f"{self.event_id}.{name}"))
        if not (self.start <= self.end <= self.end_available_at
                and self.start <= self.first_available_at <= self.end_available_at):
            raise ContractError(ErrorCode.INVALID_TIME, self.event_id, "inconsistent event or availability bounds")

    def deadline(self, grace_calendar_days: int) -> datetime:
        if grace_calendar_days == 0:
            return self.end_available_at
        # Calendar grace follows local dates across daylight saving changes.
        local_end = self.end_available_at.astimezone(ZoneInfo(self.timezone))
        return aware(local_end + timedelta(days=grace_calendar_days), self.event_id)
