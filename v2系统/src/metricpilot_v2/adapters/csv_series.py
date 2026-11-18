"""Read daily CSV values through explicit long or wide column mappings."""

from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime
from itertools import groupby
from zoneinfo import ZoneInfo

from ..config import EngineConfig
from ..contracts import InputType, MetricKind, MetricSpec, Observation, QualityStatus, aware, enum_value, finite
from ..errors import ContractError, ErrorCode
from ..quality import (
    ELIGIBLE, LoadResult, QualityLog, day_start, invalid_observation, localize,
    is_trading_day, next_day_start, validate_daily_observation, validate_date_range, validate_observations,
)
from ._csv import cell, csv_rows, parse_number, parse_time


def load_observations(
    spec: EngineConfig, as_of: datetime, *, start: date | None = None, end: date | None = None,
) -> LoadResult:
    """Load a daily CSV at a point in time and return observations and a quality report."""
    rows, log = _read_rows(spec, as_of, start, end)
    return validate_observations(rows, spec.dataset, spec.metrics, as_of, start=start, end=end, log=log)


def load_replay(
    spec: EngineConfig, as_of: datetime, *, start: date | None = None, end: date | None = None,
) -> tuple[LoadResult, tuple[Observation, ...]]:
    """Return the cutoff snapshot plus quality-screened arrivals for causal replay."""
    rows, log = _read_rows(spec, as_of, start, end)
    snapshot = validate_observations(rows, spec.dataset, spec.metrics, as_of, start=start, end=end, log=log)
    if spec.dataset.availability == "next_local_day" and "revision_id" not in spec.dataset.field_mapping:
        return snapshot, snapshot.observations

    by_key = defaultdict(list)
    for row in rows:
        by_key[row.key].append(row)
    metrics = {metric.metric_id: metric for metric in spec.metrics}
    zone = ZoneInfo(spec.dataset.timezone)
    revisions = []
    replay_log = QualityLog()
    for point in snapshot.observations:
        arrivals = by_key[point.key]
        if not arrivals:
            revisions.append(point)
            continue
        day = point.timestamp.astimezone(zone).date()
        close = next_day_start(day, zone)
        trading = is_trading_day(day, spec.dataset)
        ordered = sorted(arrivals, key=lambda row: row.available_at)
        if ordered[0].available_at > close:
            quality = QualityStatus.MISSING if trading else QualityStatus.NON_TRADING
            revisions.append(Observation(*point.key, close, None, quality, revision_id="calendar-close"))
        revisions.extend(_replay_versions(ordered, metrics[point.metric_id], close, trading, replay_log))
    return snapshot, tuple(revisions)


def _replay_versions(ordered, metric, close, trading, log):
    known_ids = set()
    ambiguous = False
    for arrival, group in groupby(ordered, key=lambda item: item.available_at):
        distinct = tuple(dict.fromkeys(group))
        raw_ids = [row.revision_id for row in distinct]
        if known_ids and (None in raw_ids or None in known_ids or any(ident in known_ids for ident in raw_ids)):
            ambiguous = True
        known_ids.update(raw_ids)
        # Allocate an identity from this arrival alone, so adding a future row
        # cannot change the identity of an earlier replayed point.
        replay_id = "csv@" + arrival.isoformat()
        if ambiguous or len(distinct) != 1:
            yield invalid_observation(*distinct[0].key, arrival, ErrorCode.DUPLICATE_KEY, revision_id=replay_id)
            continue
        row = replace(distinct[0], revision_id=replay_id)
        yield row if row.quality is QualityStatus.INVALID else validate_daily_observation(row, metric, trading, close, log)


def _read_rows(spec, as_of, start, end):
    if spec.dataset.input_type is not InputType.AGGREGATED_CSV:
        raise ContractError(ErrorCode.INVALID_CONFIG, "dataset.input_type", "expected aggregated_csv")
    cutoff = aware(as_of, "as_of")
    validate_date_range(start, end)
    dataset, options = spec.dataset, spec.csv_options
    zone = ZoneInfo(dataset.timezone)
    mapping = dataset.field_mapping
    metrics = {metric.metric_id: metric for metric in spec.metrics}
    rows = []
    log = QualityLog()
    today = cutoff.astimezone(zone).date()
    with csv_rows(spec) as reader:
        for row in reader:
            line = reader.line_num
            row_key = f"line {line}"
            try:
                if dataset.availability == "recorded":
                    available_at = localize(parse_time(cell(row, mapping, "available_at"), row_key), zone, row_key)
                    if available_at > cutoff:
                        continue
                timestamp = localize(parse_time(cell(row, mapping, "timestamp"), row_key, options.date_format), zone, row_key)
                day = timestamp.astimezone(zone).date()
                if day > today or (start is not None and day < start) or (end is not None and day > end):
                    continue
                if dataset.availability == "next_local_day":
                    available_at = next_day_start(day, zone)
                    if available_at > cutoff:
                        continue
                log.visible_rows += 1
                if timestamp != day_start(day, zone):
                    raise ContractError(ErrorCode.UNSUPPORTED_FREQUENCY, row_key, "expected a business date or local midnight")
                dataset_id = cell(row, mapping, "dataset_id") if "dataset_id" in mapping else dataset.dataset_id
                entity = cell(row, mapping, "entity_id") if "entity_id" in mapping else dataset.entities[0]
                if dataset_id != dataset.dataset_id or entity not in dataset.entities:
                    raise ContractError(ErrorCode.INVALID_OBSERVATION, row_key, "undeclared dataset or entity")
                if options.layout == "long":
                    metric_id = cell(row, mapping, "metric_id")
                    if metric_id not in metrics:
                        raise ContractError(ErrorCode.INVALID_OBSERVATION, row_key, f"undeclared metric: {metric_id}")
                    selected = (metrics[metric_id],)
                else:
                    selected = spec.metrics
                revision_id = cell(row, mapping, "revision_id") or None
                if available_at < timestamp:
                    raise ContractError(ErrorCode.INVALID_TIME, row_key, "available_at precedes the business date")
                for metric in selected:
                    key = (dataset_id, entity, metric.metric_id, timestamp)
                    rows.append(_read_metric(row, spec, metric, key, available_at, revision_id, line, log))
            except ContractError as exc:
                log.add(exc.code, row_key, exc.reason, line)
    return rows, log


def _read_metric(
    row: dict, spec: EngineConfig, metric: MetricSpec, key: tuple, available_at: datetime,
    revision_id: str | None, line: int, log: QualityLog,
) -> Observation:
    mapping, options = spec.dataset.field_mapping, spec.csv_options
    numerator = denominator = None
    try:
        if None in row or any(value is None for value in row.values()):
            raise ContractError(ErrorCode.INVALID_OBSERVATION, str(key), "row column count differs from header")
        value_field = metric.metric_id if options.layout == "wide" else "value"
        value = _number(cell(row, mapping, value_field), spec, value_field)
        quality = cell(row, mapping, "quality")
        status = enum_value(QualityStatus, quality, "quality", ErrorCode.INVALID_QUALITY) if quality else None
        if metric.kind is MetricKind.RATIO:
            numerator = _number(cell(row, mapping, metric.numerator), spec, metric.numerator)
            denominator = _number(cell(row, mapping, metric.denominator), spec, metric.denominator)
            if status is None or status in ELIGIBLE:
                if any(item is not None for item in (numerator, denominator, value)):
                    if denominator is None or denominator <= 0:
                        raise ContractError(ErrorCode.INVALID_DENOMINATOR, str(key), "ratio needs a positive denominator")
                    if numerator is None:
                        raise ContractError(ErrorCode.INVALID_VALUE, str(key), "ratio needs a numerator")
                    if value is None:
                        value = numerator / denominator
        if status is None:
            if value is None:
                status = QualityStatus.MISSING
            else:
                status = QualityStatus.TRUE_ZERO if value == 0 else QualityStatus.OBSERVED
        if status is QualityStatus.INVALID:
            raise ContractError(ErrorCode.INVALID_QUALITY, str(key), "source marked the observation invalid")
        return Observation(*key, available_at, value, status, numerator, denominator, revision_id)
    except ContractError as exc:
        log.add(exc.code, str(key), exc.reason, line)
        return invalid_observation(*key, available_at, exc.code, revision_id=revision_id,
                                   numerator=numerator, denominator=denominator)


def _number(raw: str, spec: EngineConfig, name: str) -> float | None:
    number = parse_number(raw, spec.csv_options, name)
    value = float(number) if number is not None else None
    finite(value, name, optional=True)
    return value
