"""Generate daily observations and independent, reproducible injection labels."""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from itertools import product
import json
from random import Random
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .contracts import (
    ChangeDirection, Observation, QualityStatus, enum_value, finite,
    nonempty, validate_observation_batch,
)
from .errors import ContractError, ErrorCode
from .truth import EventKind, EventTruth, PointKey, PointTruth, SCORABLE_QUALITY, Scope, validate_scope


GENERATOR_VERSION = "s2-v1.0"
WEEKLY_FACTORS = (1.0, 1.08, 1.12, 1.04, 1.16, 0.82, 0.72)


@dataclass(frozen=True, slots=True)
class SeriesSpec:
    scope: Scope
    start: date
    days: int
    timezone: str = "UTC"
    level: float = 100.0
    ratio_denominator: float | None = None
    profile: str = "constant"
    relative_noise_sigma: float = 0.0
    trading_weekdays: tuple[int, ...] = tuple(range(7))
    holidays: tuple[date, ...] = ()

    def __post_init__(self):
        validate_scope(self.scope, "series.scope")
        if type(self.start) is not date or type(self.days) is not int or self.days < 1:
            raise ContractError(ErrorCode.INVALID_CONFIG, "series", "expected a start date and a positive day count")
        _timezone(self.timezone)
        for name in ("level", "ratio_denominator", "relative_noise_sigma"):
            finite(getattr(self, name), f"series.{name}", optional=name == "ratio_denominator")
        if self.level <= 0 or (self.ratio_denominator is not None and self.ratio_denominator <= 0):
            raise ContractError(ErrorCode.INVALID_VALUE, "series", "level and ratio denominator must be positive")
        if self.profile not in ("constant", "weekly_seasonal") or self.relative_noise_sigma < 0:
            raise ContractError(ErrorCode.INVALID_CONFIG, "series", "expected constant or weekly_seasonal and nonnegative noise")
        weekdays, holidays = tuple(self.trading_weekdays), tuple(self.holidays)
        if not weekdays or any(type(day) is not int or not 0 <= day <= 6 for day in weekdays):
            raise ContractError(ErrorCode.INVALID_CONFIG, "series.trading_weekdays", "expected weekdays 0..6")
        if any(type(day) is not date for day in holidays):
            raise ContractError(ErrorCode.INVALID_CONFIG, "series.holidays", "expected local calendar dates")
        object.__setattr__(self, "trading_weekdays", tuple(sorted(set(weekdays))))
        object.__setattr__(self, "holidays", tuple(sorted(set(holidays))))


@dataclass(frozen=True, slots=True)
class GeneratedSeries:
    spec: SeriesSpec
    seed: int
    observations: tuple[Observation, ...]
    point_truth: tuple[PointTruth, ...]
    generator_version: str = GENERATOR_VERSION


def _timezone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
        raise ContractError(ErrorCode.INVALID_TIME, "timezone", "expected an IANA timezone") from exc


def _midnight(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time.min, tzinfo=zone)


def _components(value: float, denominator: float | None) -> tuple[float, float | None]:
    finite(value, "series.value")
    if denominator is None:
        represented, numerator = value, None
    else:
        numerator = value * denominator
        finite(numerator, "series.numerator")
        represented = numerator / denominator
        finite(represented, "series.ratio")
    if represented <= 0:
        raise ContractError(ErrorCode.INVALID_VALUE, "series.value", "synthetic values must remain positive")
    return represented, numerator


def generate_series(spec: SeriesSpec, seed: int) -> GeneratedSeries:
    """A complete local-day calendar. Noise is seeded per dataset/entity/metric."""
    if type(seed) is not int:
        raise ContractError(ErrorCode.INVALID_CONFIG, "series.seed", "expected an integer")
    seed_bytes = json.dumps([seed, spec.scope], ensure_ascii=False).encode()
    rng = Random(int.from_bytes(sha256(seed_bytes).digest()))
    zone = _timezone(spec.timezone)
    observations = []
    for offset in range(spec.days):
        day = spec.start + timedelta(days=offset)
        timestamp = _midnight(day, zone)
        available = _midnight(day + timedelta(days=1), zone)
        if day.weekday() not in spec.trading_weekdays or day in spec.holidays:
            observations.append(Observation(*spec.scope, timestamp, available, None, QualityStatus.NON_TRADING))
            continue
        factor = 1.0 if spec.profile == "constant" else WEEKLY_FACTORS[day.weekday()]
        noise = rng.gauss(0, spec.relative_noise_sigma) if spec.relative_noise_sigma else 0.0
        target = spec.level * factor * max(0.01, 1 + noise)
        value, numerator = _components(target, spec.ratio_denominator)
        observations.append(Observation(*spec.scope, timestamp, available, value, QualityStatus.OBSERVED,
                                        numerator=numerator, denominator=spec.ratio_denominator))
    rows = tuple(observations)
    return GeneratedSeries(spec, seed, rows, tuple(PointTruth(row) for row in rows))


@dataclass(frozen=True, slots=True)
class InjectionSpec:
    event_id: str
    scope: Scope
    kind: EventKind
    start: date
    duration_days: int
    relative_effect: float
    timezone: str = "UTC"
    affected_dimensions: tuple[tuple[str, str], ...] = ()

    def __post_init__(self):
        nonempty(self.event_id, "injection.event_id", ErrorCode.INVALID_VALUE)
        validate_scope(self.scope, self.event_id)
        object.__setattr__(self, "kind", enum_value(EventKind, self.kind, self.event_id))
        if type(self.start) is not date or type(self.duration_days) is not int or self.duration_days < 1:
            raise ContractError(ErrorCode.INVALID_CONFIG, self.event_id, "expected a start date and a positive duration")
        if self.kind is EventKind.PULSE and self.duration_days != 1:
            raise ContractError(ErrorCode.INVALID_CONFIG, self.event_id, "pulse duration must be one day")
        finite(self.relative_effect, self.event_id)
        if self.relative_effect == 0 or self.relative_effect <= -1:
            raise ContractError(ErrorCode.INVALID_VALUE, self.event_id, "effect must be greater than -1 and nonzero")
        _timezone(self.timezone)
        dimensions = tuple(tuple(pair) for pair in self.affected_dimensions)
        for pair in dimensions:
            if len(pair) != 2:
                raise ContractError(ErrorCode.INVALID_VALUE, self.event_id, "expected dimension/value pairs")
            for value in pair:
                nonempty(value, self.event_id, ErrorCode.INVALID_VALUE)
        if len(set(dimensions)) != len(dimensions):
            raise ContractError(ErrorCode.DUPLICATE_KEY, self.event_id, "duplicate dimension/value pair")
        object.__setattr__(self, "affected_dimensions", dimensions)


@dataclass(frozen=True, slots=True)
class PointChange:
    key: PointKey
    business_date: date
    day_offset: int
    original_value: float
    injected_value: float
    actual_delta: float
    original_numerator: float | None
    injected_numerator: float | None
    denominator: float | None


@dataclass(frozen=True, slots=True)
class EventInjection:
    truth: EventTruth
    parameters: InjectionSpec
    changes: tuple[PointChange, ...]
    skipped_non_trading: tuple[date, ...]


@dataclass(frozen=True, slots=True)
class InjectionResult:
    observations: tuple[Observation, ...]
    point_truth: tuple[PointTruth, ...]
    events: tuple[EventInjection, ...]


def inject_events(observations: Sequence[Observation], events: Sequence[InjectionSpec]) -> InjectionResult:
    """Modify eligible observations using local calendar offsets and return separate labels."""
    original = validate_observation_batch(observations)
    rows = {row.key: row for row in original}
    directions = {}
    windows: set[PointKey] = set()
    event_ids: set[str] = set()
    results = []
    for event in events:
        if event.event_id in event_ids:
            raise ContractError(ErrorCode.DUPLICATE_KEY, event.event_id, "duplicate event ID")
        event_ids.add(event.event_id)
        zone = _timezone(event.timezone)
        direction = ChangeDirection.UP if event.relative_effect > 0 else ChangeDirection.DOWN
        changes, skipped = [], []
        first_available_at, last_row = None, None
        for offset in range(event.duration_days):
            day = event.start + timedelta(days=offset)
            timestamp = _midnight(day, zone)
            key = (*event.scope, timestamp)
            row = rows.get(key)
            if row is None:
                raise ContractError(ErrorCode.INVALID_OBSERVATION, event.event_id, f"no daily record on {day} for {event.scope}")
            if row.key in windows:
                raise ContractError(ErrorCode.DUPLICATE_KEY, event.event_id, "overlapping event windows for the same series")
            windows.add(row.key)
            last_row = row
            if row.quality is QualityStatus.NON_TRADING:
                skipped.append(day)
                continue
            if row.quality not in SCORABLE_QUALITY or row.value <= 0:
                raise ContractError(ErrorCode.INVALID_QUALITY, event.event_id, f"requires positive eligible baseline on {day}")
            if (row.denominator is None) != (row.numerator is None) or (row.denominator is not None and row.denominator <= 0):
                raise ContractError(ErrorCode.INVALID_DENOMINATOR, event.event_id, f"invalid ratio components on {day}")
            factor = 1 + event.relative_effect
            if event.kind is EventKind.TREND:
                try:
                    factor **= offset + 1
                except OverflowError as exc:
                    raise ContractError(ErrorCode.INVALID_VALUE, event.event_id, f"trend overflow on {day}") from exc
            value, numerator = _components(row.value * factor, row.denominator)
            updated = replace(row, value=value, numerator=numerator)
            delta = updated.value - row.value
            if delta == 0 or (delta > 0) != (direction is ChangeDirection.UP):
                raise ContractError(ErrorCode.INVALID_VALUE, event.event_id, f"effect is not representable on {day}")
            first_available_at = min(first_available_at, row.available_at) if first_available_at else row.available_at
            changes.append(PointChange(row.key, day, offset, row.value, updated.value, delta,
                                       row.numerator, updated.numerator, row.denominator))
            rows[row.key] = updated
            directions[row.key] = direction
        if not changes:
            raise ContractError(ErrorCode.INVALID_QUALITY, event.event_id, "event contains no eligible trading days")
        truth = EventTruth(event.event_id, event.scope, event.kind, direction,
                           _midnight(event.start, zone), last_row.timestamp,
                           first_available_at, last_row.available_at, event.timezone)
        results.append(EventInjection(truth, event, tuple(changes), tuple(skipped)))
    output = tuple(rows[row.key] for row in original)
    labels = tuple(PointTruth(row, directions.get(row.key, ChangeDirection.FLAT)) for row in output)
    return InjectionResult(output, labels, tuple(results))


@dataclass(frozen=True, slots=True)
class SyntheticCase:
    scenario_id: str
    split: str
    evaluation_start: date
    evaluation_end: date
    normal: GeneratedSeries
    injection: InjectionResult | None

    @property
    def observations(self) -> tuple[Observation, ...]:
        return self.injection.observations if self.injection else self.normal.observations

    @property
    def point_truth(self) -> tuple[PointTruth, ...]:
        return self.injection.point_truth if self.injection else self.normal.point_truth


def iter_protocol_cases(
    protocol: Mapping, split: str, *, start: date = date(2024, 1, 1), timezone: str = "UTC",
) -> Iterator[SyntheticCase]:
    """Expand the frozen S0 design lazily. Run each scenario in its own replay."""
    if split not in ("development", "confirmation"):
        raise ContractError(ErrorCode.INVALID_CONFIG, "synthetic.split", "expected development or confirmation")
    settings = protocol["synthetic"]
    first_day, last_day = settings["split_day_offsets_inclusive"][split]
    # Event starts after the preregistered 56-day prefix of each evaluation split.
    injection_day = first_day + 56
    evaluation_start, evaluation_end = (start + timedelta(days=offset) for offset in (first_day, last_day))
    event_start = start + timedelta(days=injection_day)
    # Zero-noise controls have their own cases and are never pooled implicitly.
    sigmas = (0.0, *settings["relative_noise_sigma"])
    families = tuple(
        (kind, spec["duration_days"], spec["relative_effects" if kind != "trend" else "daily_growth_rates"])
        for group in ("gated_events", "exploratory_events")
        for kind, spec in settings[group].items()
    )
    for kind, duration, _ in families:
        if injection_day + duration - 1 > last_day:
            raise ContractError(ErrorCode.INVALID_CONFIG, kind, "event extends outside the evaluation split")

    conditions = product(settings[f"{split}_seeds"], settings["dataset_ids"], settings["entity_ids"],
                         settings["metric_ids"], settings["normal_profiles"], sigmas)
    for seed, dataset, entity, metric, profile, sigma in conditions:
        spec = SeriesSpec((dataset, entity, metric), start, settings["days_per_series"],
                          timezone=timezone, profile=profile, relative_noise_sigma=sigma,
                          level=12.0 if metric == "avg_ticket" else 100.0,
                          ratio_denominator=20.0 if metric == "avg_ticket" else None)
        normal = generate_series(spec, seed)
        case_key = f"{split}/{seed}/{dataset}/{entity}/{metric}/{profile}/{sigma:g}"
        yield SyntheticCase(case_key + "/control", split, evaluation_start, evaluation_end, normal, None)
        for kind, duration, effects in families:
            for effect in effects:
                scenario = f"{case_key}/{kind}/{effect:+g}"
                event = InjectionSpec(scenario, spec.scope, kind, event_start, duration, effect,
                                      timezone=timezone)
                injection = inject_events(normal.observations, (event,))
                yield SyntheticCase(scenario, split, evaluation_start, evaluation_end, normal, injection)
