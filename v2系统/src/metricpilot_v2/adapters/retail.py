"""Aggregate GBP retail line items with explicit return and distinct-key semantics."""

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
import math
import re
from zoneinfo import ZoneInfo

from ..config import CsvFormat, EngineConfig
from ..contracts import Aggregation, InputType, Observation, QualityStatus, aware
from ..errors import ContractError, ErrorCode
from ..quality import (
    LoadResult, QualityLog, day_start, invalid_observation, next_day_start,
    validate_date_range, validate_observations,
)
from ._csv import cell, csv_rows, parse_number, parse_time


# Metric IDs and components name the supported raw-data computations.
RETAIL_ADDITIVE_METRICS = ("positive_quantity_revenue_gbp", "units_sold", "units_returned")
RETAIL_METRICS = {
    "positive_quantity_revenue_gbp": (Aggregation.SUM, "GBP", None, None),
    "units_sold": (Aggregation.SUM, "unit", None, None),
    "units_returned": (Aggregation.SUM, "unit", None, None),
    "orders_distinct_invoice": (Aggregation.DISTINCT_COUNT, "invoice", None, None),
    "unique_known_customers": (Aggregation.DISTINCT_COUNT, "customer", None, None),
    "avg_ticket_ratio": (
        Aggregation.RATIO_OF_COMPONENTS, "GBP/invoice",
        "positive_quantity_revenue_gbp", "orders_distinct_invoice",
    ),
    "return_rate_ratio": (Aggregation.RATIO_OF_SUMS, "ratio", "units_returned", "total_units"),
}


def line_additives(quantity: int, price: Decimal) -> tuple[Decimal, int, int]:
    """Compute additive components in RETAIL_ADDITIVE_METRICS order."""
    return (quantity * price if quantity > 0 else Decimal(0), max(quantity, 0), max(-quantity, 0))


@dataclass(slots=True)
class _Bucket:
    revenue: Decimal = Decimal(0)
    sold: int = 0
    returned: int = 0
    invoices: set[str] = field(default_factory=set)
    customers: set[str] = field(default_factory=set)

    def add(self, quantity: int, price: Decimal, invoice_id: str, customer_id: str) -> None:
        revenue, sold, returned = line_additives(quantity, price)
        self.revenue += revenue
        self.sold += sold
        self.returned += returned
        self.invoices.add(invoice_id)
        if customer_id:
            self.customers.add(customer_id)

    def components(self) -> dict[str, float]:
        return {
            "positive_quantity_revenue_gbp": float(self.revenue),
            "units_sold": self.sold,
            "units_returned": self.returned,
            "orders_distinct_invoice": len(self.invoices),
            "unique_known_customers": len(self.customers),
            "total_units": self.sold + self.returned,
        }


def load_observations(
    spec: EngineConfig, as_of: datetime, *, start: date | None = None, end: date | None = None,
) -> LoadResult:
    """Read retail lines visible at as_of and aggregate by local date and entity."""
    if spec.dataset.input_type is not InputType.RETAIL_TRANSACTIONS:
        raise ContractError(ErrorCode.INVALID_CONFIG, "dataset.input_type", "expected retail_transactions")
    for metric in spec.metrics:
        actual = (metric.aggregation, metric.unit, metric.numerator, metric.denominator)
        if RETAIL_METRICS.get(metric.metric_id) != actual or metric.dimensions:
            raise ContractError(ErrorCode.UNSUPPORTED_METRIC, metric.metric_id, "expected a supported raw retail metric definition")
    cutoff = aware(as_of, "as_of")
    validate_date_range(start, end)
    dataset, retail, options = spec.dataset, spec.retail, spec.csv_options
    zone = ZoneInfo(dataset.timezone)
    mapping = dataset.field_mapping
    markets = set(dataset.entities) - {retail.all_entity}
    partial_dates = set(retail.partial_dates)
    buckets: dict[tuple[date, str], _Bucket] = {}
    tainted: set[tuple[date, str]] = set()
    due_dates = {}
    log = QualityLog()
    with csv_rows(spec) as reader:
        for row in reader:
            line = reader.line_num
            key = f"line {line}"
            try:
                timestamp = parse_time(cell(row, mapping, "timestamp"), key, options.date_format)
                day = timestamp.astimezone(zone).date() if timestamp.tzinfo else timestamp.date()
                if (start is not None and day < start) or (end is not None and day > end):
                    continue
                if day not in due_dates:
                    due_dates[day] = next_day_start(day, zone)
                if due_dates[day] > cutoff:
                    continue
            except ContractError as exc:
                log.add(exc.code, key, exc.reason, line)
                continue
            log.visible_rows += 1
            country = cell(row, mapping, "country")
            entity_ids = (retail.all_entity, country) if country in markets else (retail.all_entity,)
            customer = cell(row, mapping, "customer_id")
            if not customer:
                log.add("GUEST_LINE", str(day), "customer ID absent; excluded from customer distinct count", line)
            try:
                quantity, price, invoice = _line_values(row, spec, options, country, key)
            except ContractError as exc:
                log.add(exc.code, key, exc.reason, line)
                affected = dataset.entities if not country or country == retail.all_entity else entity_ids
                tainted.update((day, entity) for entity in affected)
                continue
            if quantity < 0:
                log.add("RETURN_LINE", str(day), "negative quantity retained as returned units", line)
            if price <= 0:
                log.add("NONPOSITIVE_UNIT_PRICE", str(day), "source price retained for positive-quantity revenue totals", line)
            customer = _customer_key(customer)
            for entity in entity_ids:
                group = (day, entity)
                if group not in buckets:
                    buckets[group] = _Bucket()
                buckets[group].add(quantity, price, invoice, customer)
    keys = buckets.keys() | tainted
    first = start if start is not None else min((day for day, _ in keys), default=end)
    last = end if end is not None else max((day for day, _ in keys), default=start)
    if first is not None and last is not None:
        for day in partial_dates:
            if first <= day <= last and next_day_start(day, zone) <= cutoff:
                keys.update((day, entity) for entity in dataset.entities)
    rows = []
    for day, entity in sorted(keys):
        bucket = buckets.get((day, entity))
        components = bucket.components() if bucket is not None else {}
        for metric in spec.metrics:
            observation_key = (dataset.dataset_id, entity, metric.metric_id, day_start(day, zone))
            available_at = next_day_start(day, zone)
            if (day, entity) in tainted:
                observation = invalid_observation(*observation_key, available_at, ErrorCode.INVALID_OBSERVATION)
            elif day in partial_dates:
                observation = Observation(*observation_key, available_at, None, QualityStatus.PARTIAL)
            else:
                observation = _to_observation(observation_key, available_at, metric, components, log)
            rows.append(observation)
    return validate_observations(rows, dataset, spec.metrics, cutoff, start=start, end=end, log=log)


def _line_values(
    row: dict, spec: EngineConfig, options: CsvFormat, country: str, key: str,
) -> tuple[int, Decimal, str]:
    mapping = spec.dataset.field_mapping
    invoice = cell(row, mapping, "invoice_id")
    if None in row or any(value is None for value in row.values()) or not invoice or not country or country == spec.retail.all_entity:
        raise ContractError(ErrorCode.INVALID_OBSERVATION, key, "row needs a valid invoice, country and column count")
    if "currency" in mapping and cell(row, mapping, "currency") != spec.retail.currency:
        raise ContractError(ErrorCode.INVALID_VALUE, key, "currency differs from the configured GBP")
    quantity = parse_number(cell(row, mapping, "quantity"), options, key)
    price = parse_number(cell(row, mapping, "unit_price"), options, key)
    if quantity is None or not -2**63 <= quantity < 2**63 or quantity != quantity.to_integral_value():
        raise ContractError(ErrorCode.INVALID_VALUE, key, "quantity must be a signed 64-bit integer")
    if price is None or price.copy_abs() > Decimal("1000000000000") or price.as_tuple().exponent < -9:
        raise ContractError(ErrorCode.INVALID_VALUE, key, "unit price needs a value with at most nine decimal places within GBP 1e12")
    return int(quantity), price, invoice


def _customer_key(value: str) -> str:
    numeric = re.fullmatch(r"([0-9]+)(?:\.0+)?", value)
    if numeric is None:
        return value
    return numeric[1].lstrip("0") or "0"


def _to_observation(key: tuple, available_at: datetime, metric, components: dict, log: QualityLog) -> Observation:
    numerator = denominator = None
    if metric.numerator:
        numerator, denominator = components[metric.numerator], components[metric.denominator]
        if denominator <= 0:
            log.add(ErrorCode.INVALID_DENOMINATOR, str(key), "retail ratio denominator is zero")
            return invalid_observation(*key, available_at, ErrorCode.INVALID_DENOMINATOR,
                                       numerator=numerator, denominator=denominator)
        value = numerator / denominator
    else:
        value = components[metric.metric_id]
    if not math.isfinite(value):
        log.add(ErrorCode.INVALID_VALUE, str(key), "retail aggregate exceeds numeric range")
        return invalid_observation(*key, available_at, ErrorCode.INVALID_VALUE)
    status = QualityStatus.TRUE_ZERO if value == 0 else QualityStatus.OBSERVED
    return Observation(*key, available_at, value, status, numerator, denominator)
