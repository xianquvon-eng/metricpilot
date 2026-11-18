"""Business-day calendars, point-in-time revision selection and quality reporting."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
import math
from zoneinfo import ZoneInfo

from .contracts import (
    Aggregation, DatasetSpec, MetricSpec, Observation, QualityStatus, aware,
    nonempty, validate_metric_value, validate_observation_batch,
)
from .errors import ContractError, ErrorCode


ELIGIBLE = frozenset((QualityStatus.OBSERVED, QualityStatus.TRUE_ZERO))
DAY = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class QualityIssue:
    code: str
    key: str
    detail: str
    line: int | None = None


@dataclass(frozen=True, slots=True)
class QualityReport:
    dataset_id: str
    as_of: datetime
    start: date | None
    end: date | None
    availability_policy: str
    visible_source_rows: int
    observation_count: int
    quality_counts: dict[str, int]
    issue_counts: dict[str, int]
    issue_examples: tuple[QualityIssue, ...]


@dataclass(frozen=True, slots=True)
class LoadResult:
    observations: tuple[Observation, ...]
    quality_report: QualityReport


class QualityLog:
    """Capture full counts and a bounded number of examples for each issue."""

    def __init__(self):
        self.counts: Counter[str] = Counter()
        self.examples: list[QualityIssue] = []
        self.visible_rows = 0

    def add(self, code: str, key: str, detail: str, line: int | None = None) -> None:
        code = str(code)
        self.counts[code] += 1
        if self.counts[code] <= 20:
            self.examples.append(QualityIssue(code, key, detail, line))


def localize(value: datetime, zone: ZoneInfo, key: str) -> datetime:
    """Resolve a configured local time and reject ambiguous or invalid wall times."""
    if value.tzinfo is not None:
        return aware(value, key)
    candidates = {
        candidate
        for fold in (0, 1)
        if (candidate := value.replace(tzinfo=zone, fold=fold).astimezone(UTC))
        .astimezone(zone).replace(tzinfo=None) == value
    }
    if len(candidates) != 1:
        raise ContractError(ErrorCode.INVALID_TIME, key, "local time is ambiguous or nonexistent; provide UTC offset")
    return candidates.pop()


def day_start(day: date, zone: ZoneInfo) -> datetime:
    return localize(datetime.combine(day, time.min), zone, str(day))


def next_day_start(day: date, zone: ZoneInfo) -> datetime:
    return day_start(day + DAY, zone)


def is_trading_day(day: date, dataset: DatasetSpec) -> bool:
    return day.weekday() in dataset.trading_weekdays and day not in dataset.holidays


def validate_date_range(start: date | None, end: date | None) -> None:
    if any(value is not None and type(value) is not date for value in (start, end)):
        raise ContractError(ErrorCode.INVALID_TIME, "calendar", "start and end must be business dates")
    if start is not None and end is not None and end < start:
        raise ContractError(ErrorCode.INVALID_TIME, "calendar", "end precedes start")


def build_calendar(dataset: DatasetSpec, start: date, end: date) -> tuple[tuple[date, bool], ...]:
    """Build an inclusive local calendar with an explicit trading-day flag."""
    validate_date_range(start, end)
    dates = (start + i * DAY for i in range((end - start).days + 1))
    return tuple((day, is_trading_day(day, dataset)) for day in dates)


def invalid_observation(
    dataset_id: str, entity_id: str, metric_id: str, timestamp: datetime,
    available_at: datetime, code: ErrorCode, *, revision_id: str | None = None,
    numerator: float | None = None, denominator: float | None = None,
) -> Observation:
    return Observation(dataset_id, entity_id, metric_id, timestamp, available_at,
                       None, QualityStatus.INVALID, numerator, denominator, revision_id, code)


def _select_visible(rows: Iterable[Observation], as_of: datetime, log: QualityLog) -> dict[tuple, Observation]:
    candidates = defaultdict(list)
    for row in rows:
        if row.available_at <= as_of:
            candidates[row.key].append(row)
    result = {}
    for key, versions in candidates.items():
        unique = tuple(dict.fromkeys(versions))
        if len(unique) < len(versions):
            for _ in range(len(versions) - len(unique)):
                log.add("EXACT_REPLAY", str(key), "identical source observation replayed")
        latest_at = max(row.available_at for row in unique)
        latest = [row for row in unique if row.available_at == latest_at]
        revision_ids = [row.revision_id for row in unique]
        if len(unique) == 1 or (
            len(latest) == 1 and None not in revision_ids and len(set(revision_ids)) == len(revision_ids)
        ):
            result[key] = latest[0]
        else:
            log.add(ErrorCode.DUPLICATE_KEY, str(key),
                    "conflicting records need distinct revision IDs and an unambiguous latest availability time")
            result[key] = invalid_observation(*key, latest_at, ErrorCode.DUPLICATE_KEY)
    return result


def validate_observations(
    rows: Iterable[Observation], dataset: DatasetSpec, metrics: Sequence[MetricSpec], as_of: datetime,
    *, start: date | None = None, end: date | None = None, log: QualityLog | None = None,
) -> LoadResult:
    """Validate visible points on a local calendar and emit quality placeholders for gaps."""
    cutoff = aware(as_of, "as_of")
    validate_date_range(start, end)
    zone = ZoneInfo(dataset.timezone)
    today = cutoff.astimezone(zone).date()
    log = log if log is not None else QualityLog()
    scoped = []
    for row in rows:
        if row.available_at > cutoff:
            continue
        day = row.timestamp.astimezone(zone).date()
        if day <= today and (start is None or day >= start) and (end is None or day <= end):
            scoped.append(row)
    selected = _select_visible(scoped, cutoff, log)
    metric_map = {metric.metric_id: metric for metric in metrics}
    candidates = {}
    for row in selected.values():
        day = row.timestamp.astimezone(zone).date()
        if row.dataset_id != dataset.dataset_id or row.entity_id not in dataset.entities or row.metric_id not in metric_map:
            log.add(ErrorCode.INVALID_OBSERVATION, str(row.key), "undeclared dataset, entity or metric")
            continue
        if row.timestamp != day_start(day, zone):
            log.add(ErrorCode.UNSUPPORTED_FREQUENCY, str(row.key), "daily labels must align with local midnight")
            continue
        candidates[row.key] = row
    dates = [row.timestamp.astimezone(zone).date() for row in candidates.values()]
    first = start if start is not None else (min(dates) if dates else end)
    last = end if end is not None else (max(dates) if dates else start)
    if last is not None:
        last = min(last, today)
    calendar = build_calendar(dataset, first, last) if first is not None and last is not None and first <= last else ()
    output = []
    for day, trading in calendar:
        timestamp, due_at = day_start(day, zone), next_day_start(day, zone)
        for entity in dataset.entities:
            for metric in metrics:
                key = (dataset.dataset_id, entity, metric.metric_id, timestamp)
                row = candidates.get(key)
                if row is None:
                    if not trading:
                        status = QualityStatus.NON_TRADING
                    elif cutoff < due_at:
                        status = QualityStatus.PARTIAL
                        log.add("AWAITING_DAILY_CLOSE", str(key), "business day has not closed")
                    else:
                        status = QualityStatus.MISSING
                        log.add("MISSING_DAY", str(key), "no observation received for an expected trading day")
                    row = Observation(*key, min(cutoff, due_at), None, status)
                elif row.quality is not QualityStatus.INVALID:
                    row = validate_daily_observation(row, metric, trading, due_at, log)
                output.append(row)
    output = validate_observation_batch(sorted(output, key=lambda row: (row.timestamp, *row.key[:3])))
    counts = Counter(row.quality.value for row in output)
    report = QualityReport(dataset.dataset_id, cutoff, calendar[0][0] if calendar else None,
                           calendar[-1][0] if calendar else None, dataset.availability,
                           log.visible_rows, len(output), dict(sorted(counts.items())),
                           dict(sorted(log.counts.items())), tuple(log.examples))
    return LoadResult(output, report)


def validate_daily_observation(row: Observation, metric: MetricSpec, trading: bool, due_at: datetime, log: QualityLog) -> Observation:
    try:
        if not trading and row.quality in (*ELIGIBLE, QualityStatus.PARTIAL):
            raise ContractError(ErrorCode.INVALID_QUALITY, str(row.key), "source observation conflicts with non-trading calendar")
        if row.quality in ELIGIBLE and row.available_at < due_at:
            raise ContractError(ErrorCode.INVALID_TIME, str(row.key), "a complete daily observation cannot precede local day close")
        validate_metric_value(row, metric)
    except ContractError as exc:
        log.add(exc.code, str(row.key), exc.reason)
        return invalid_observation(*row.key, row.available_at, exc.code, revision_id=row.revision_id,
                                   numerator=row.numerator, denominator=row.denominator)
    if row.quality is QualityStatus.OBSERVED and row.value == 0:
        return replace(row, quality=QualityStatus.TRUE_ZERO)
    return row


def aggregate_observations(
    observations: Sequence[Observation], metric: MetricSpec, *, entity_id: str,
) -> Observation:
    """Aggregate a declared disjoint, same-day group of pre-aggregated observations."""
    rows = validate_observation_batch(observations)
    nonempty(entity_id, "aggregate.entity_id")
    if not rows:
        raise ContractError(ErrorCode.INVALID_OBSERVATION, metric.metric_id, "aggregate requires at least one observation")
    if metric.aggregation not in (Aggregation.SUM, Aggregation.RATIO_OF_SUMS):
        raise ContractError(ErrorCode.UNSUPPORTED_METRIC, metric.metric_id, "aggregate this metric from raw keys")
    first = rows[0]
    for row in rows:
        if (row.dataset_id, row.metric_id, row.timestamp) != (first.dataset_id, metric.metric_id, first.timestamp):
            raise ContractError(ErrorCode.INVALID_OBSERVATION, metric.metric_id, "aggregate members must share dataset, metric and business day")
        validate_metric_value(row, metric)
    key = (first.dataset_id, entity_id, metric.metric_id, first.timestamp)
    available_at = max(row.available_at for row in rows)
    if any(row.quality not in ELIGIBLE for row in rows):
        status = QualityStatus.NON_TRADING if all(row.quality is QualityStatus.NON_TRADING for row in rows) else QualityStatus.PARTIAL
        return Observation(*key, available_at, None, status)
    numerator = denominator = None
    if metric.aggregation is Aggregation.RATIO_OF_SUMS:
        numerator = math.fsum(row.numerator for row in rows)
        denominator = math.fsum(row.denominator for row in rows)
        value = numerator / denominator
    else:
        value = math.fsum(row.value for row in rows)
    status = QualityStatus.TRUE_ZERO if value == 0 else QualityStatus.OBSERVED
    result = Observation(*key, available_at, value, status, numerator, denominator)
    validate_metric_value(result, metric)
    return result
