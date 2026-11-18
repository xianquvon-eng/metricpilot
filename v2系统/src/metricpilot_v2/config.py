"""Load and cross-validate configuration without opening business data."""

from collections.abc import Mapping
from dataclasses import dataclass, fields
from datetime import date
import hashlib
import json
from pathlib import Path
import tomllib

import yaml

from .contracts import (
    Aggregation, DatasetSpec, HistoryUpdate, InputType, MetricKind, MetricSpec, enum_value, finite, nonempty, to_dict,
)
from .errors import ContractError, ErrorCode


def project_root() -> Path:
    """Find this project's marker from the package path, never from the CWD."""
    for parent in Path(__file__).resolve().parents:
        marker = parent / "pyproject.toml"
        if marker.is_file():
            with marker.open("rb") as stream:
                if tomllib.load(stream).get("project", {}).get("name") == "metricpilot-v2":
                    return parent
    raise ContractError(ErrorCode.INVALID_CONFIG, "project_root", "provide an explicit v2 project root")


def resolve_project_path(root: Path, value: str, key: str) -> Path:
    nonempty(value, key)
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise ContractError(ErrorCode.PATH_OUTSIDE_PROJECT, key, "use a relative path without '..'")
    target = (root.resolve() / relative).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError:
        raise ContractError(ErrorCode.PATH_OUTSIDE_PROJECT, key, "path or symlink resolves outside the v2 project") from None
    return target


@dataclass(frozen=True, slots=True)
class BaselineSpec:
    window_days: int = 56
    min_history: int = 8
    absolute_scale_floor: float = 0.01
    relative_scale_floor: float = 0.05
    history_update: HistoryUpdate = HistoryUpdate.ALL_ELIGIBLE

    def __post_init__(self):
        if type(self.window_days) is not int or self.window_days < 7:
            raise ContractError(ErrorCode.INVALID_CONFIG, "baseline.window_days", "expected an integer >=7")
        if type(self.min_history) is not int or not 1 <= self.min_history <= self.window_days // 7:
            raise ContractError(ErrorCode.INVALID_CONFIG, "baseline.min_history", "must fit the same-weekday capacity of [t-window_days,t)")
        for name in ("absolute_scale_floor", "relative_scale_floor"):
            value = getattr(self, name)
            finite(value, "baseline." + name)
            if value < 0:
                raise ContractError(ErrorCode.INVALID_CONFIG, "baseline." + name, "scale floors must be nonnegative")
        object.__setattr__(self, "history_update", enum_value(HistoryUpdate, self.history_update, "baseline.history_update"))
        if self.absolute_scale_floor == self.relative_scale_floor == 0:
            raise ContractError(ErrorCode.INVALID_CONFIG, "baseline", "at least one scale floor must be positive")


@dataclass(frozen=True, slots=True)
class CsvFormat:
    delimiter: str = ","
    date_format: str | None = None
    decimal_separator: str = "."
    thousands_separator: str | None = None
    layout: str = "long"

    def __post_init__(self):
        if self.delimiter not in (",", ";", "\t", "|"):
            raise ContractError(ErrorCode.INVALID_CONFIG, "csv_format.delimiter", "expected comma, semicolon, tab or pipe")
        if self.date_format is not None:
            nonempty(self.date_format, "csv_format.date_format")
        if self.decimal_separator not in (".", ","):
            raise ContractError(ErrorCode.INVALID_CONFIG, "csv_format.decimal_separator", "expected '.' or ','")
        if self.thousands_separator not in (None, ".", ",", " ", "\u00a0", "\u202f") or self.thousands_separator == self.decimal_separator:
            raise ContractError(ErrorCode.INVALID_CONFIG, "csv_format.thousands_separator", "expected a separator different from the decimal separator")
        if self.layout not in ("long", "wide"):
            raise ContractError(ErrorCode.INVALID_CONFIG, "csv_format.layout", "expected long or wide")


@dataclass(frozen=True, slots=True)
class RetailSpec:
    currency: str
    all_entity: str
    partial_dates: tuple[date, ...] = ()

    def __post_init__(self):
        if self.currency != "GBP":
            raise ContractError(ErrorCode.INVALID_CONFIG, "retail.currency", "the retail adapter supports GBP")
        nonempty(self.all_entity, "retail.all_entity")
        if any(type(day) is not date for day in self.partial_dates):
            raise ContractError(ErrorCode.INVALID_CONFIG, "retail.partial_dates", "expected local calendar dates")
        object.__setattr__(self, "partial_dates", tuple(sorted(set(self.partial_dates))))


RETAIL_REQUIRED_FIELDS = {"timestamp", "country", "invoice_id", "customer_id", "quantity", "unit_price"}
CSV_CONTROL_FIELDS = {"dataset_id", "entity_id", "metric_id", "timestamp", "available_at", "quality", "revision_id", "value"}


@dataclass(frozen=True, slots=True)
class EngineConfig:
    dataset: DatasetSpec
    metrics: tuple[MetricSpec, ...]
    baseline: BaselineSpec
    output_directory: str
    root: Path
    schema_version: int = 1
    csv_format: CsvFormat | None = None
    retail: RetailSpec | None = None

    def __post_init__(self):
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise ContractError(ErrorCode.INVALID_CONFIG, "schema_version", "only schema version 1 is supported")
        if not isinstance(self.dataset, DatasetSpec) or not isinstance(self.baseline, BaselineSpec):
            raise ContractError(ErrorCode.INVALID_CONFIG, "config", "typed dataset and baseline specifications required")
        if not isinstance(self.metrics, (tuple, list)) or not self.metrics or any(not isinstance(m, MetricSpec) for m in self.metrics):
            raise ContractError(ErrorCode.INVALID_CONFIG, "metrics", "declare at least one MetricSpec")
        object.__setattr__(self, "metrics", tuple(self.metrics))
        ids = [metric.metric_id for metric in self.metrics]
        if len(ids) != len(set(ids)):
            raise ContractError(ErrorCode.INVALID_CONFIG, "metrics", "duplicate metric_id")
        object.__setattr__(self, "root", Path(self.root).resolve())
        resolve_project_path(self.root, self.dataset.source, "dataset.source")
        resolve_project_path(self.root, self.output_directory, "output_directory")
        if self.csv_format is not None and not isinstance(self.csv_format, CsvFormat):
            raise ContractError(ErrorCode.INVALID_CONFIG, "csv_format", "expected CsvFormat")
        mapping = self.dataset.field_mapping
        if self.dataset.input_type is InputType.RETAIL_TRANSACTIONS:
            self._validate_retail(mapping)
        else:
            self._validate_csv(mapping)

    def _validate_csv(self, mapping: Mapping[str, str]) -> None:
        if self.retail is not None:
            raise ContractError(ErrorCode.INVALID_CONFIG, "retail", "retail options require a retail dataset")
        required = {"timestamp"}
        if len(self.dataset.entities) > 1:
            required.add("entity_id")
        if self.dataset.availability == "recorded":
            required.add("available_at")
        if self.csv_options.layout == "long":
            required.update(("metric_id", "value"))
        else:
            metric_ids = {metric.metric_id for metric in self.metrics}
            if metric_ids & CSV_CONTROL_FIELDS:
                raise ContractError(ErrorCode.INVALID_CONFIG, "metrics", "wide metric IDs cannot be reserved CSV field names")
            required.update(metric.metric_id for metric in self.metrics if metric.kind is not MetricKind.RATIO)
        self._require_fields(mapping, required)
        control = mapping.keys() & CSV_CONTROL_FIELDS
        if self.csv_options.layout == "wide":
            control |= mapping.keys() & {metric.metric_id for metric in self.metrics}
        if len({mapping[key] for key in control}) != len(control):
            raise ContractError(ErrorCode.INVALID_CONFIG, "dataset.field_mapping", "structural and metric value fields must map to distinct columns")
        for metric in self.metrics:
            if metric.aggregation in (Aggregation.DISTINCT_COUNT, Aggregation.RATIO_OF_COMPONENTS):
                raise ContractError(ErrorCode.UNSUPPORTED_METRIC, metric.metric_id, "this aggregation requires raw transaction keys")
            components = (metric.numerator, metric.denominator) if metric.kind is MetricKind.RATIO else ()
            for component in (*components, *metric.dimensions):
                if component not in mapping:
                    raise ContractError(ErrorCode.INVALID_CONFIG, metric.metric_id, f"unmapped component/dimension: {component}")
            if components:
                physical = {mapping[component] for component in components}
                value_column = mapping.get(metric.metric_id if self.csv_options.layout == "wide" else "value")
                control_columns = {mapping[key] for key in mapping.keys() & CSV_CONTROL_FIELDS}
                if len(physical) != 2 or value_column in physical or control_columns & physical:
                    raise ContractError(ErrorCode.INVALID_CONFIG, metric.metric_id, "ratio components require separate data columns")

    def _validate_retail(self, mapping: Mapping[str, str]) -> None:
        if not isinstance(self.retail, RetailSpec) or self.retail.all_entity not in self.dataset.entities:
            raise ContractError(ErrorCode.INVALID_CONFIG, "retail", "declare retail options and include the all-market entity")
        if self.dataset.availability != "next_local_day" or self.csv_options.layout != "long":
            raise ContractError(ErrorCode.INVALID_CONFIG, "dataset", "retail requires line items and next_local_day availability")
        if any(day.weekday() not in self.dataset.trading_weekdays or day in self.dataset.holidays
               for day in self.retail.partial_dates):
            raise ContractError(ErrorCode.INVALID_CONFIG, "retail.partial_dates", "partial dates must be trading days")
        self._require_fields(mapping, RETAIL_REQUIRED_FIELDS)
        control = mapping.keys() & (RETAIL_REQUIRED_FIELDS | {"currency"})
        if len({mapping[key] for key in control}) != len(control):
            raise ContractError(ErrorCode.INVALID_CONFIG, "dataset.field_mapping", "retail fields must map to distinct columns")

    @staticmethod
    def _require_fields(mapping: Mapping[str, str], required: set[str]) -> None:
        missing = sorted(required - mapping.keys())
        if missing:
            raise ContractError(ErrorCode.INVALID_CONFIG, "dataset.field_mapping", "missing logical fields: " + ", ".join(missing))

    @property
    def csv_options(self) -> CsvFormat:
        return self.csv_format if self.csv_format is not None else CsvFormat()

    @property
    def input_path(self) -> Path:
        return resolve_project_path(self.root, self.dataset.source, "dataset.source")

    @property
    def output_path(self) -> Path:
        # Recheck on access, so replacing a directory with a symlink is detected.
        return resolve_project_path(self.root, self.output_directory, "output_directory")

    @property
    def config_version(self) -> str:
        payload = to_dict(self)
        payload.pop("root")  # The same config has the same identity on another machine.
        if self.baseline.history_update is HistoryUpdate.ALL_ELIGIBLE:
            payload["baseline"].pop("history_update")  # Preserve pre-S4 identity for the same semantics.
        for field in ("retail", "csv_format"):
            if payload[field] is None:
                payload.pop(field)
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        return hashlib.sha256(encoded).hexdigest()


def section(value, key: str, allowed: set[str], required: set[str]) -> dict:
    if not isinstance(value, Mapping):
        raise ContractError(ErrorCode.INVALID_CONFIG, key, "expected a mapping")
    if any(not isinstance(k, str) for k in value):
        raise ContractError(ErrorCode.INVALID_CONFIG, key, "keys must be strings")
    unknown, missing = set(value) - allowed, required - set(value)
    if unknown:
        raise ContractError(ErrorCode.INVALID_CONFIG, key, "unknown fields: " + ", ".join(sorted(unknown)))
    if missing:
        raise ContractError(ErrorCode.INVALID_CONFIG, key, "missing fields: " + ", ".join(sorted(missing)))
    return dict(value)


def _dates(value, key: str) -> tuple[date, ...]:
    if not isinstance(value, (list, tuple)):
        raise ContractError(ErrorCode.INVALID_CONFIG, key, "expected a list of local dates")
    try:
        return tuple(d if type(d) is date else date.fromisoformat(d) for d in value)
    except (TypeError, ValueError):
        raise ContractError(ErrorCode.INVALID_CONFIG, key, "dates must use YYYY-MM-DD") from None


def validate_config(value: Mapping, *, root: Path | None = None) -> EngineConfig:
    """Validate schema, references and path boundaries; never read business data."""
    required = {"schema_version", "dataset", "metrics", "baseline", "output_directory"}
    raw = section(value, "config", required | {"csv_format", "retail"}, required)
    dataset_fields = {f.name for f in fields(DatasetSpec)}
    dataset_required = {"dataset_id", "source", "timezone", "frequency", "input_type", "field_mapping", "entities"}
    dataset = section(raw["dataset"], "dataset", dataset_fields, dataset_required)
    if "holidays" in dataset:
        dataset["holidays"] = _dates(dataset["holidays"], "dataset.holidays")
    if not isinstance(raw["metrics"], list) or not raw["metrics"]:
        raise ContractError(ErrorCode.INVALID_CONFIG, "metrics", "expected a nonempty list")
    metric_fields = {f.name for f in fields(MetricSpec)}
    metric_required = {"metric_id", "unit", "kind", "aggregation", "monitor_direction", "business_impact"}
    metrics = tuple(MetricSpec(**section(m, f"metrics[{i}]", metric_fields, metric_required)) for i, m in enumerate(raw["metrics"]))
    baseline_fields = {f.name for f in fields(BaselineSpec)}
    baseline = section(raw["baseline"], "baseline", baseline_fields, {"window_days", "min_history"})
    csv_format = None
    if "csv_format" in raw:
        csv_format = CsvFormat(**section(raw["csv_format"], "csv_format", {f.name for f in fields(CsvFormat)}, set()))
    retail = None
    if "retail" in raw:
        options = section(raw["retail"], "retail", {f.name for f in fields(RetailSpec)}, {"currency", "all_entity"})
        options["partial_dates"] = _dates(options.get("partial_dates", ()), "retail.partial_dates")
        retail = RetailSpec(**options)
    return EngineConfig(dataset=DatasetSpec(**dataset), metrics=metrics,
                        baseline=BaselineSpec(**baseline), output_directory=raw["output_directory"],
                        root=root if root is not None else project_root(), schema_version=raw["schema_version"],
                        csv_format=csv_format, retail=retail)


class UniqueKeyLoader(yaml.SafeLoader):
    """Safe YAML with duplicate keys rejected, including nested mappings."""


def _unique_mapping(loader, node, deep=False):
    loader.flatten_mapping(node)
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str):
            raise ContractError(ErrorCode.INVALID_CONFIG, "yaml", "mapping keys must be strings")
        if key in result:
            raise ContractError(ErrorCode.INVALID_CONFIG, key, f"duplicate YAML key at line {key_node.start_mark.line + 1}")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


def load_config(path: str | Path, *, root: Path | None = None) -> EngineConfig:
    """The config filename follows CWD; paths INSIDE it follow the v2 project root."""
    base = Path(root).resolve() if root is not None else project_root()
    config_path = Path(path).resolve()
    try:
        config_path.relative_to(base)
    except ValueError:
        raise ContractError(ErrorCode.PATH_OUTSIDE_PROJECT, "config_path", "configuration must reside inside the v2 project") from None
    try:
        with config_path.open(encoding="utf-8") as stream:
            raw = yaml.load(stream, Loader=UniqueKeyLoader)
    except (OSError, yaml.YAMLError, UnicodeError) as exc:
        raise ContractError(ErrorCode.INVALID_CONFIG, str(config_path), f"cannot load YAML: {exc}") from exc
    return validate_config(raw, root=base)
