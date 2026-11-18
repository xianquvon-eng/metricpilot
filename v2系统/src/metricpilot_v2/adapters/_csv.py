"""Shared text parsing for configured CSV adapters."""

from contextlib import contextmanager
import csv
from datetime import datetime
from decimal import Decimal, InvalidOperation
import re

from ..config import EngineConfig, CsvFormat
from ..errors import ContractError, ErrorCode


@contextmanager
def csv_rows(config: EngineConfig):
    path = config.input_path
    try:
        with path.open(newline="", encoding="utf-8-sig") as stream:
            reader = csv.DictReader(stream, delimiter=config.csv_options.delimiter, strict=True)
            headers = reader.fieldnames or []
            if not headers or any(not column.strip() for column in headers) or len(set(headers)) != len(headers):
                raise ContractError(ErrorCode.INVALID_CONFIG, str(path), "CSV needs nonempty, unique column headers")
            missing = set(config.dataset.field_mapping.values()) - set(headers)
            if missing:
                raise ContractError(ErrorCode.INVALID_CONFIG, str(path), f"missing mapped columns: {', '.join(sorted(missing))}")
            yield reader
    except (OSError, UnicodeError, csv.Error) as exc:
        raise ContractError(ErrorCode.INVALID_OBSERVATION, str(path), f"cannot read CSV: {exc}") from exc


def cell(row: dict, mapping, name: str) -> str:
    value = row.get(mapping.get(name))
    return value.strip() if isinstance(value, str) else ""


def parse_time(value: str, key: str, date_format: str | None = None) -> datetime:
    try:
        return datetime.strptime(value, date_format) if date_format else datetime.fromisoformat(value)
    except ValueError as exc:
        raise ContractError(ErrorCode.INVALID_TIME, key, "invalid date/time; use ISO 8601 or configure the date format") from exc


def parse_number(cell_value: str, options: CsvFormat, key: str) -> Decimal | None:
    if not cell_value:
        return None
    integer = r"[0-9]+"
    if options.thousands_separator:
        grouped = re.escape(options.thousands_separator)
        integer = rf"(?:[0-9]+|[0-9]{{1,3}}(?:{grouped}[0-9]{{3}})+)"
    decimal = re.escape(options.decimal_separator)
    pattern = rf"[+-]?(?:{integer}(?:{decimal}[0-9]*)?|{decimal}[0-9]+)(?:[eE][+-]?[0-9]+)?"
    if re.fullmatch(pattern, cell_value) is None:
        raise ContractError(ErrorCode.INVALID_VALUE, key, "number does not match the configured separators")
    if options.thousands_separator:
        cell_value = cell_value.replace(options.thousands_separator, "")
    try:
        return Decimal(cell_value.replace(options.decimal_separator, "."))
    except InvalidOperation as exc:
        raise ContractError(ErrorCode.INVALID_VALUE, key, "number exceeds supported decimal syntax") from exc
