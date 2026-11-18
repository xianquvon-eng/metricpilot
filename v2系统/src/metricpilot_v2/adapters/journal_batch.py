"""Import a monthly close delivery as whole, point-in-time journal entries."""

from collections import Counter, defaultdict
import csv
from datetime import date, datetime, timezone
from decimal import Decimal, localcontext
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import re

from ..contracts import JOURNAL_KEY, JOURNAL_REVIEW_TARGETS, identifiers


CONTRACT_VERSION = "1.0"
TABLE_KEYS = {
    "journal_headers": JOURNAL_KEY,
    "journal_lines": (*JOURNAL_KEY, "line_no"),
    "approvals": (*JOURNAL_KEY, "approval_id"),
    "reversals": (*JOURNAL_KEY[:2], "original_journal_id", "reversal_journal_id"),
    "reviews": (*JOURNAL_KEY, "review_id"),
}
TABLE_FIELDS = {
    "journal_headers": ("accounting_period", "business_date", "posted_at", "available_at",
                        "source", "ledger_currency", "expected_line_count"),
    "journal_lines": ("account_code", "currency", "debit", "credit", "ledger_debit",
                      "ledger_credit", "available_at"),
    "approvals": ("approval_result", "occurred_at", "available_at"),
    "reversals": ("occurred_at", "available_at"),
    "reviews": ("review_status", "reviewer_id", "reviewed_at", "confirmed_at",
                "label_available_at", "finding_code", "evidence_ref"),
}
REQUIRED_TABLES = {"journal_headers", "journal_lines"}
OPTIONAL_REVIEW_FIELDS = ("impact_amount", "impact_currency", "supersedes_review_ids")
NULLABLE_FIELDS = {"reviewer_id", "reviewed_at", "confirmed_at", "finding_code", "evidence_ref",
                   *OPTIONAL_REVIEW_FIELDS}
TIME_FIELDS = {"posted_at", "available_at", "occurred_at", "reviewed_at", "confirmed_at", "label_available_at"}
AMOUNT_FIELDS = {"debit", "credit", "ledger_debit", "ledger_credit", "impact_amount"}


def aware_time(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if "T" not in value or timestamp.utcoffset() is None:
        raise ValueError("timestamp requires ISO 8601 date, time and UTC offset")
    return timestamp.astimezone(timezone.utc)


def accounting_period(value: str) -> str:
    if not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", value) or value.startswith("0000"):
        raise ValueError("accounting period requires YYYY-MM")
    return value


def _parse(field: str, value: str):
    if not value:
        if field in NULLABLE_FIELDS:
            return None
        raise ValueError("required value is blank")
    if field in TIME_FIELDS:
        return aware_time(value)
    if field in AMOUNT_FIELDS:
        if not re.fullmatch(r"[0-9]{1,18}(\.[0-9]{1,6})?", value):
            raise ValueError("expected a nonnegative decimal with up to 18 integer and 6 fractional digits")
        return Decimal(value)
    if field in {"line_no", "expected_line_count"}:
        if not re.fullmatch(r"[0-9]{1,9}", value) or int(value) == 0:
            raise ValueError("expected a positive integer of up to 9 digits")
        return int(value)
    if field in {"currency", "ledger_currency", "impact_currency"} and not re.fullmatch(r"[A-Z]{3}", value):
        raise ValueError("expected a three-letter uppercase currency code")
    if field == "supersedes_review_ids":
        return tuple(sorted(identifiers(json.loads(value), field))) or None
    if field == "accounting_period":
        return accounting_period(value)
    if field == "business_date" and date.fromisoformat(value).isoformat() != value:
        raise ValueError("expected YYYY-MM-DD")
    return value


def _validate_row(table: str, row: dict) -> None:
    if table == "journal_headers":
        if row["source"] not in {"manual", "system"}:
            raise ValueError("source requires manual or system")
        if row["posted_at"] > row["available_at"]:
            raise ValueError("available_at precedes posted_at")
    if table in {"approvals", "reversals"} and row["occurred_at"] > row["available_at"]:
        raise ValueError("available_at precedes occurred_at")
    if table == "journal_lines":
        debit, credit = row["debit"], row["credit"]
        ledger_debit, ledger_credit = row["ledger_debit"], row["ledger_credit"]
        if ((debit > 0) == (credit > 0) or (ledger_debit > 0) == (ledger_credit > 0)
                or (debit > 0) != (ledger_debit > 0)):
            raise ValueError("each line needs exactly one positive side, aligned with the ledger side")
    if table == "reversals" and row["original_journal_id"] == row["reversal_journal_id"]:
        raise ValueError("a journal cannot reverse itself")
    if table == "reviews":
        status = row["review_status"]
        if status not in JOURNAL_REVIEW_TARGETS:
            raise ValueError("unrecognized review_status")
        final = JOURNAL_REVIEW_TARGETS[status] is not None
        if final and not all(row[name] for name in ("reviewer_id", "reviewed_at", "confirmed_at", "evidence_ref")):
            raise ValueError("a final review needs reviewer_id, reviewed_at, confirmed_at and evidence_ref")
        if (row.get("impact_amount") is None) != (row.get("impact_currency") is None):
            raise ValueError("impact_amount and impact_currency must be supplied together")
        if row.get("supersedes_review_ids") and not final:
            raise ValueError("only a final review can supersede earlier conclusions")
        times = [row[name] for name in ("reviewed_at", "confirmed_at", "label_available_at") if row[name] is not None]
        if times != sorted(times):
            raise ValueError("review times must follow reviewed_at <= confirmed_at <= label_available_at")


def _read_table(directory: Path, table: str, report: dict, issue) -> dict:
    path = directory / f"{table}.csv"
    source = report["sources"][table] = {"state": "no_records", "rows": 0, "unique_rows": 0, "duplicate_rows": 0}
    records = {}
    required_columns = (*TABLE_KEYS[table], *TABLE_FIELDS[table])
    try:
        data = path.read_bytes()
        source["sha256"] = sha256(data).hexdigest()
        reader = csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        header = next(reader, [])
        if len(set(header)) != len(header) or any(not column.strip() for column in header):
            raise ValueError("expected unique, nonempty CSV column names")
        missing = set(required_columns) - set(header)
        if missing:
            raise ValueError(f"missing columns: {', '.join(sorted(missing))}")
        columns = required_columns
        if table == "reviews":
            columns += tuple(field for field in OPTIONAL_REVIEW_FIELDS if field in header)
        for values in reader:
            source["rows"] += 1
            if len(values) != len(header):
                issue(table, "invalid_row", reader.line_num, "column count differs from header")
                continue
            raw = dict(zip(header, values))
            try:
                row = {}
                for field in columns:
                    try:
                        row[field] = _parse(field, raw[field].strip())
                    except (ValueError, OverflowError) as exc:
                        raise ValueError(f"{field}: {exc}") from exc
                _validate_row(table, row)
            except ValueError as exc:
                issue(table, "invalid_row", reader.line_num, str(exc))
                continue
            key = tuple(row[column] for column in TABLE_KEYS[table])
            if key not in records:
                records[key] = row
            elif records[key] == row:
                source["duplicate_rows"] += 1
            else:
                issue(table, "conflicting_duplicate", reader.line_num, list(key))
        source["unique_rows"] = len(records)
        if source["rows"]:
            source["state"] = "delivered"
    except FileNotFoundError:
        source["state"] = "source_unavailable"
        if table in REQUIRED_TABLES:
            issue(table, "required_file_missing", None, path.name)
    except (OSError, UnicodeError, ValueError, csv.Error) as exc:
        source["state"] = "unreadable"
        issue(table, "invalid_file", None, str(exc))
    return records


def _validate_review_references(reviews: dict, issue) -> None:
    for key, row in reviews.items():
        for prior_id in row.get("supersedes_review_ids") or ():
            prior = reviews.get((*key[:-1], prior_id))
            if (prior is None or JOURNAL_REVIEW_TARGETS[prior["review_status"]] is None
                    or prior["confirmed_at"] >= row["confirmed_at"]
                    or prior["label_available_at"] > row["label_available_at"]):
                issue("reviews", "invalid_review_reference", None,
                      {"review_key": list(key), "supersedes_review_id": prior_id})


def _journal_links(tables: dict, issue) -> dict:
    headers = tables["journal_headers"]
    links = {name: defaultdict(list) for name in ("journal_lines", "approvals", "reversals")}
    for table in ("journal_lines", "approvals", "reviews"):
        for key, row in tables[table].items():
            journal_key = key[:3]
            if journal_key not in headers:
                issue(table, "orphan_key", None, list(key))
                continue
            if table == "journal_lines" and row["currency"] == headers[journal_key]["ledger_currency"]:
                if (row["debit"], row["credit"]) != (row["ledger_debit"], row["ledger_credit"]):
                    issue(table, "ledger_currency_amount_mismatch", None, list(key))
            if table in links:
                links[table][journal_key].append(row)
    for key, row in tables["reversals"].items():
        original, reversal = (*key[:2], key[2]), (*key[:2], key[3])
        if original not in headers or reversal not in headers:
            issue("reversals", "orphan_key", None, list(key))
            continue
        links["reversals"][original].append((reversal, row))
        links["reversals"][reversal].append((original, row))
    return links


def _journal_readiness(header: dict, lines: list[dict], as_of: datetime):
    if header["available_at"] > as_of:
        return "header_not_visible", None
    expected = header["expected_line_count"]
    if len(lines) < expected:
        return "incomplete_lines", None
    if len(lines) > expected:
        return "line_count_mismatch", None
    with localcontext() as context:
        context.prec = 40
        if sum(row["ledger_debit"] for row in lines) != sum(row["ledger_credit"] for row in lines):
            return "ledger_unbalanced", None
    ready_at = max(header["available_at"], max(row["available_at"] for row in lines))
    return "ready", ready_at


def load_journal_batch(directory: Path, *, batch_id: str, period: str, as_of: datetime,
                       previous_as_of: datetime | None = None, for_features: bool = False) -> dict:
    """Import a scoring cohort; feature mode includes visible history and skips review data."""
    accounting_period(period)
    if not batch_id.strip() or as_of.utcoffset() is None:
        raise ValueError("batch_id and an offset-aware as_of are required")
    if previous_as_of is not None and (previous_as_of.utcoffset() is None or previous_as_of >= as_of):
        raise ValueError("previous_as_of must be offset-aware and earlier than as_of")
    report = {"sources": {}, "issue_counts": Counter(), "issue_examples": [],
              "journal_status_counts": Counter(), "journal_status": [], "approval_evidence_counts": Counter()}

    def issue(table, code, line, detail):
        report["issue_counts"][code] += 1
        if len(report["issue_examples"]) < 30:
            report["issue_examples"].append({"table": table, "code": code, "csv_line": line, "detail": detail})

    tables = {table: _read_table(directory, table, report, issue) for table in TABLE_KEYS
              if not (for_features and table == "reviews")}
    reviews = tables.setdefault("reviews", {})
    links = _journal_links(tables, issue)
    _validate_review_references(reviews, issue)
    hashes = {table: source.get("sha256") for table, source in report["sources"].items()}
    batch = {"batch_id": batch_id, "accounting_period": period, "as_of": as_of, "previous_as_of": previous_as_of,
             "snapshot_id": sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()}
    objects = []
    result = {"contract_version": CONTRACT_VERSION, "batch": batch, "quality_report": report,
              "scoring_objects": objects, "review_records": []}
    references = []
    if for_features:
        result["reference_journals"] = references
    report["import_status"] = "rejected" if report["issue_counts"] else "accepted"
    if report["import_status"] == "rejected":
        return result

    result["review_records"] = [row for _, row in sorted(reviews.items())]
    headers = tables["journal_headers"]
    for key, header in sorted(headers.items()):
        lines = sorted((row for row in links["journal_lines"][key] if row["available_at"] <= as_of),
                       key=lambda row: row["line_no"])
        journal_period = header["accounting_period"]
        carryover = journal_period < period
        in_batch_period = journal_period == period or (carryover and previous_as_of is not None)
        status, ready_at = "outside_batch_period", None
        if in_batch_period or (for_features and carryover):
            status, ready_at = _journal_readiness(header, lines, as_of)
        if for_features and ready_at is not None:
            references.append({"journal_key": key, "header": header, "lines": lines, "ready_at": ready_at})
        if not in_batch_period:
            status = "outside_batch_period"
        elif carryover and previous_as_of is not None and ready_at is not None and ready_at <= previous_as_of:
            status = "already_available_in_prior_batch"
        report["journal_status_counts"][status] += 1
        report["journal_status"].append({"journal_key": key, "status": status,
                                         "expected_lines": header["expected_line_count"], "visible_lines": len(lines)})
        if status != "ready":
            continue
        approvals = sorted((row for row in links["approvals"][key] if row["available_at"] <= as_of),
                           key=lambda row: (row["occurred_at"], row["available_at"], row["approval_id"]))
        reversal_links = sorted(links["reversals"][key], key=lambda link: (link[0], link[1]["original_journal_id"]))
        reversals = [dict(row, counterpart_available_at=headers[other]["available_at"]) if for_features else row
                     for other, row in reversal_links
                     if row["available_at"] <= as_of and headers[other]["available_at"] <= as_of]
        evidence = "observed" if approvals else "unknown"
        report["approval_evidence_counts"][evidence] += 1
        objects.append({"journal_key": key, "header": header, "ready_at": ready_at,
                        "carryover": carryover, "lines": lines,
                        "approval_evidence": evidence, "approvals": approvals, "reversals": reversals})
    return result
