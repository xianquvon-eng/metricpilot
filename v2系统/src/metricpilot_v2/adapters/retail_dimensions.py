"""Read complete additive partitions for specific scored retail observations."""

from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from ..attribution import DimensionSlice
from ..config import EngineConfig
from ..contracts import InputType, Observation, aware, nonempty
from ..errors import ContractError, ErrorCode
from ..quality import ELIGIBLE, next_day_start
from ._csv import cell, csv_rows, parse_time
from .retail import RETAIL_ADDITIVE_METRICS, _line_values, line_additives


def load_retail_partitions(
    config: EngineConfig, observations: Iterable[Observation], *, dimension: str, column: str,
    partition_version: str, as_of: datetime,
) -> tuple[DimensionSlice, ...]:
    """Assign each raw line to one group and bind subtotals to exact S3 values."""
    if config.dataset.input_type is not InputType.RETAIL_TRANSACTIONS:
        raise ContractError(ErrorCode.INVALID_CONFIG, "dataset.input_type", "expected retail_transactions")
    for name, value in (("dimension", dimension), ("column", column), ("partition_version", partition_version)):
        nonempty(value, name)
    config_ids = {metric.metric_id for metric in config.metrics}
    metric_index = {metric_id: i for i, metric_id in enumerate(RETAIL_ADDITIVE_METRICS)}
    cutoff = aware(as_of, "partition.as_of")
    zone = ZoneInfo(config.dataset.timezone)
    wanted = defaultdict(list)
    known = {}
    for row in observations:
        if row.available_at > cutoff:
            continue
        if row.dataset_id != config.dataset.dataset_id or row.entity_id not in config.dataset.entities:
            raise ContractError(ErrorCode.INVALID_OBSERVATION, str(row.key), "partition request is outside the dataset scope")
        if row.metric_id not in metric_index or row.metric_id not in config_ids:
            raise ContractError(ErrorCode.UNSUPPORTED_METRIC, row.metric_id, "retail partitions require a configured additive retail metric")
        if row.quality not in ELIGIBLE or row.revision_id is not None:
            raise ContractError(ErrorCode.INVALID_OBSERVATION, str(row.key), "retail partition requires an eligible static observation")
        day = row.timestamp.astimezone(zone).date()
        if row.available_at != next_day_start(day, zone):
            raise ContractError(ErrorCode.INVALID_TIME, str(row.key), "not the static retail availability time")
        if row.key in known:
            if known[row.key] != row:
                raise ContractError(ErrorCode.DUPLICATE_KEY, str(row.key), "conflicting requested retail observations")
            continue
        known[row.key] = row
        wanted[day].append(row)
    if not known:
        return ()

    parts = defaultdict(lambda: defaultdict(Decimal))
    mapping = config.dataset.field_mapping
    options = config.csv_options
    dimension_mapping = {dimension: column}
    with csv_rows(config) as reader:
        if column not in reader.fieldnames:
            raise ContractError(ErrorCode.INVALID_CONFIG, column, "dimension column is absent from the retail CSV")
        for line in reader:
            key = f"line {reader.line_num}"
            try:
                timestamp = parse_time(cell(line, mapping, "timestamp"), key, options.date_format)
            except ContractError:
                continue
            day = timestamp.astimezone(zone).date() if timestamp.tzinfo else timestamp.date()
            targets = wanted.get(day)
            if not targets:
                continue
            country = cell(line, mapping, "country")
            targets = [row for row in targets if row.entity_id in (country, config.retail.all_entity)]
            if not targets:
                continue
            quantity, price, _ = _line_values(line, config, options, country, key)
            values = line_additives(quantity, price)
            label = cell(line, dimension_mapping, dimension) or "__unclassified__"
            for target in targets:
                parts[target.key][label] += values[metric_index[target.metric_id]]

    result = []
    for row in sorted(known.values(), key=lambda item: item.key):
        groups = parts[row.key]
        if not groups:
            raise ContractError(ErrorCode.INSUFFICIENT_ATTRIBUTION_EVIDENCE, str(row.key), "no matching retail rows for the partition")
        result.append(DimensionSlice(row, dimension, partition_version, row.available_at,
                                     {name: float(value) for name, value in groups.items()}))
    return tuple(result)
