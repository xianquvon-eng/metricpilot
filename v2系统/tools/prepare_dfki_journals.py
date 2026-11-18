"""Convert the published DFKI synthetic ledger to the journal review contract."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from contextlib import ExitStack
import csv
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from hashlib import file_digest
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from metricpilot_v2.adapters.journal_batch import OPTIONAL_REVIEW_FIELDS, TABLE_FIELDS, TABLE_KEYS, accounting_period
from metricpilot_v2.config import resolve_project_path


ROOT = Path(__file__).resolve().parents[1]
DOI = "10.5281/zenodo.22014653"
PUBLISHED_MD5 = "d7659d06a9bde1c4133ba7caeffe2a4c"
SOURCE = "data/raw/risk_next/dfki_4203/journal_entries_4203.csv"
OUTPUT = "data/processed/risk_next/dfki_4203_development"
ZONE = ZoneInfo("Europe/Berlin")
CENT = Decimal("0.01")
LABEL_DELAY_DAYS = 14
SOURCE_FIELDS = ("posting_id", "posting_date", "entered_date", "gl_account", "amount", "cd_flag", "label", "marking")


def _group_postings(source: Path) -> dict:
    grouped = defaultdict(list)
    with source.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, delimiter=";", strict=True)
        if reader.fieldnames is None or not set(SOURCE_FIELDS).issubset(reader.fieldnames):
            raise ValueError("published source fields are missing")
        for row in reader:
            fields = tuple(row[name] for name in SOURCE_FIELDS)
            if not fields[0] or any(value is None for value in fields):
                raise ValueError(f"malformed source line {reader.line_num}")
            grouped[fields[0]].append(fields[1:])
    return grouped


def _posting(raw_lines: list[tuple]) -> tuple:
    dates = {date.fromisoformat(row[0]) for row in raw_lines}
    if len(dates) != 1:
        raise ValueError("inconsistent_posting_dates")
    posting_date = dates.pop()
    posted_at = max(datetime.fromisoformat(row[1]).replace(tzinfo=ZONE).astimezone(UTC) for row in raw_lines)
    lines = []
    zero_lines = 0
    for _, _, account, raw_amount, side, label, _ in raw_lines:
        if not account or side not in {"D", "C"} or label not in {"0", "1"}:
            raise ValueError("invalid_account_side_or_label")
        amount = Decimal(raw_amount)
        if not amount.is_finite() or amount < 0:
            raise ValueError("invalid_amount")
        amount = amount.quantize(CENT, rounding=ROUND_HALF_UP)
        if not amount:
            zero_lines += 1
            continue
        debit, credit = (amount, 0) if side == "D" else (0, amount)
        lines.append((account, debit, credit))
    if len(lines) < 2 or sum(row[1] for row in lines) != sum(row[2] for row in lines):
        raise ValueError("unbalanced_or_incomplete")
    markings = sorted({row[-1] for row in raw_lines if row[-2] == "1"})
    return posting_date, posted_at, lines, markings, zero_lines


def convert(source: Path, output: Path, through: str) -> dict:
    postings = _group_postings(source)
    by_period = defaultdict(Counter)
    excluded = Counter()
    excluded_anomaly = Counter()
    reserved = zero_lines = written_lines = 0
    with ExitStack() as stack:
        writers = {}
        for table in ("journal_headers", "journal_lines", "reviews"):
            stream = stack.enter_context((output / f"{table}.csv").open("w", encoding="utf-8", newline=""))
            writer = writers[table] = csv.writer(stream, lineterminator="\n")
            extras = OPTIONAL_REVIEW_FIELDS if table == "reviews" else ()
            writer.writerow((*TABLE_KEYS[table], *TABLE_FIELDS[table], *extras))
        for posting_id, raw_lines in sorted(postings.items()):
            if all(line[0][:7] > through for line in raw_lines):
                reserved += 1
                continue
            try:
                posting_date, posted_at, lines, markings, dropped = _posting(raw_lines)
            except ValueError as exc:
                excluded[str(exc)] += 1
                excluded_anomaly[str(exc)] += any(row[-2] == "1" for row in raw_lines)
                continue
            key = ("DFKI4203", "GL", posting_id)
            period = posting_date.isoformat()[:7]
            posted = posted_at.isoformat()
            writers["journal_headers"].writerow((*key, period, posting_date, posted, posted, "manual", "EUR", len(lines)))
            for index, (account, debit, credit) in enumerate(lines, start=1):
                writers["journal_lines"].writerow((*key, index, account, "EUR", debit, credit, debit, credit, posted))
            label_at = (posted_at + timedelta(days=LABEL_DELAY_DAYS)).isoformat()
            status = "confirmed_issue" if markings else "reviewed_normal"
            code = "dfki_" + "_".join(markings) if markings else ""
            writers["reviews"].writerow((*key, "R1", status, "DFKI-SIMULATED", label_at, label_at, label_at, code,
                                         f"doi:{DOI}/posting_id/{posting_id}", "", "", ""))
            by_period[period][status] += 1
            zero_lines += dropped
            written_lines += len(lines)
    return {
        "source_doi": DOI, "licence": "CC BY 4.0", "source_md5": PUBLISHED_MD5,
        "source_postings": len(postings), "source_lines": sum(map(len, postings.values())),
        "through_posting_period": through, "reserved_postings": reserved,
        "eligible_postings": sum(sum(row.values()) for row in by_period.values()), "written_lines": written_lines,
        "excluded_postings": dict(sorted(excluded.items())), "excluded_anomalies": dict(sorted(excluded_anomaly.items())),
        "zero_amount_lines_removed": zero_lines, "counts_by_period": dict(sorted(by_period.items())),
        "simulated_label_delay_days": LABEL_DELAY_DAYS, "source_timezone_assumption": str(ZONE),
    }


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--input", default=SOURCE)
    parser.add_argument("--output", default=OUTPUT)
    parser.add_argument("--through", type=accounting_period, default="2024-06")
    args = parser.parse_args()
    source = resolve_project_path(ROOT, args.input, "input")
    output = resolve_project_path(ROOT, args.output, "output")
    with source.open("rb") as stream:
        if file_digest(stream, "md5").hexdigest() != PUBLISHED_MD5:
            parser.error("source does not match the Zenodo published checksum")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temporary:
        staging = Path(temporary) / "delivery"
        staging.mkdir()
        report = convert(source, staging, args.through)
        (staging / "source_quality.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        if not output.exists():
            try:
                staging.rename(output)
            except OSError:
                if not output.is_dir():
                    raise
        if staging.exists():
            for path in staging.iterdir():
                if not (output / path.name).is_file() or (output / path.name).read_bytes() != path.read_bytes():
                    parser.error(f"existing delivery differs: {output}")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
