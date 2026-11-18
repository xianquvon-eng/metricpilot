"""Build five synthetic journal batches for the task 05 training and development run."""

from argparse import ArgumentParser
import csv
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

from metricpilot_v2.adapters.journal_batch import OPTIONAL_REVIEW_FIELDS, TABLE_FIELDS, TABLE_KEYS
from metricpilot_v2.config import resolve_project_path


ROOT = Path(__file__).resolve().parents[1]
ZONE = timezone(timedelta(hours=8))
CASES = [
    *("routine",) * 10, *("approved_large",) * 3, *("new_account_clear",) * 2, "manual_clear",
    *("duplicate",) * 2, "unusual_account", "rejected", "routine_error", "late_issue", "pending", "unreviewed",
]
ISSUES = {"duplicate", "unusual_account", "rejected", "routine_error", "late_issue"}


def make_delivery() -> dict[str, str]:
    rng = Random(20261118)
    tables = {name: StringIO(newline="") for name in TABLE_KEYS}
    writers = {name: csv.writer(stream, lineterminator="\n") for name, stream in tables.items()}
    for name, writer in writers.items():
        optional = OPTIONAL_REVIEW_FIELDS if name == "reviews" else ()
        writer.writerow((*TABLE_KEYS[name], *TABLE_FIELDS[name], *optional))

    for month in range(4, 9):
        cases = CASES.copy()
        rng.shuffle(cases)
        close = datetime(2026, month + 1, 3, 9, tzinfo=ZONE)
        month_end = close - timedelta(days=3)
        for index, case in enumerate(cases, start=1):
            key = ("DEMO", "GL01", f"D{month:02d}-{index:02d}")
            manual = case in {"manual_clear", "approved_large", "duplicate", "rejected"}
            if manual:
                posted = month_end + timedelta(minutes=index)
            else:
                posted = datetime(2026, month, min(index + 2, 27), 10, tzinfo=ZONE)
            ready = posted + timedelta(minutes=5)
            if case in {"approved_large", "duplicate", "unusual_account"}:
                amount = rng.randrange(25_000, 60_000, 100)
            else:
                amount = rng.randrange(2000, 12_000, 100)
            debit = str(7300 + month * 100 + index) if case in {"new_account_clear", "unusual_account"} else "6602"
            writers["journal_headers"].writerow([*key, f"2026-{month:02d}", posted.date().isoformat(), posted.isoformat(),
                                               ready.isoformat(), "manual" if manual else "system", "CNY", 2])
            writers["journal_lines"].writerow([*key, 1, debit, "CNY", amount, 0, amount, 0, ready.isoformat()])
            writers["journal_lines"].writerow([*key, 2, "2202", "CNY", 0, amount, 0, amount, ready.isoformat()])
            approval = "rejected" if case == "rejected" else "submitted" if case == "pending" else "approved"
            if case != "unreviewed":
                approval_at = ready if case != "late_issue" else close + timedelta(hours=1)
                writers["approvals"].writerow([*key, "A1", approval, posted.isoformat(), approval_at.isoformat()])
            if case == "unreviewed":
                continue
            reviewed = close + timedelta(hours=4)
            if case in {"pending", "late_issue"}:
                writers["reviews"].writerow([*key, "R1", "pending", "DEMO-AUD", reviewed.isoformat(), "",
                                            reviewed.isoformat(), "", f"DEMO/{key[-1]}", "", "", ""])
            if case == "pending":
                continue
            confirmed = close + timedelta(days=20 if case == "late_issue" else 2)
            issue = case in ISSUES
            writers["reviews"].writerow([*key, "R2", "confirmed_issue" if issue else "reviewed_normal", "DEMO-AUD",
                                        reviewed.isoformat(), confirmed.isoformat(),
                                        (confirmed + timedelta(minutes=5)).isoformat(), case if issue else "",
                                        f"DEMO/{key[-1]}", amount if issue else "", "CNY" if issue else "", ""])
    return {f"{name}.csv": content.getvalue() for name, content in tables.items()}


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output", default=".cache/risk_next/05_demo_input")
    args = parser.parse_args()
    output = resolve_project_path(ROOT, args.output, "output")
    files = make_delivery()
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temporary:
        staging = Path(temporary) / "delivery"
        staging.mkdir()
        for name, content in files.items():
            (staging / name).write_text(content, encoding="utf-8")
        if not output.exists():
            try:
                staging.rename(output)
            except OSError:
                if not output.is_dir():
                    raise
        if any(not (output / name).is_file() or (output / name).read_text(encoding="utf-8") != content
               for name, content in files.items()):
            parser.error(f"existing delivery differs: {output}")
    print(output)


if __name__ == "__main__":
    main()
