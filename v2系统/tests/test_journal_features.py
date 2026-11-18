import csv
from datetime import timedelta
from decimal import Decimal
import json
from pathlib import Path
from shutil import copytree
import subprocess
import sys

import pytest

from metricpilot_v2.adapters.journal_batch import aware_time, load_journal_batch
from metricpilot_v2.journal_features import build_journal_features


FIXTURES = Path(__file__).parent / "fixtures" / "risk_next"
OCTOBER = "2026-11-03T09:00:00+08:00"
NOVEMBER = "2026-12-03T09:00:00+08:00"


@pytest.fixture
def delivery(tmp_path):
    directory = copytree(FIXTURES, tmp_path / "delivery")
    for name in ("headers", "lines"):
        extra = (FIXTURES / f"journal_history_{name}.csv").read_text().splitlines(keepends=True)[1:]
        with (directory / f"journal_{name}.csv").open("a") as destination:
            destination.writelines(extra)
    return directory


def snapshot(directory, cutoff=OCTOBER, period="2026-10", previous=None):
    imported = load_journal_batch(directory, batch_id=f"close-{period}", period=period, as_of=aware_time(cutoff),
                                  previous_as_of=aware_time(previous) if previous else None, for_features=True)
    return build_journal_features(imported)


def by_journal(result):
    return {row["journal_key"][-1]: row for row in result["features"]}


def add_journal(delivery, journal_id, posted, *, visible=None, currency="CNY", amount="999999.00",
                company_id="C01", ledger_id="GL01", period=None):
    key = (company_id, ledger_id, journal_id)
    posting = posted.isoformat()
    available = (visible or posted).isoformat()
    with (delivery / "journal_headers.csv").open("a", newline="") as stream:
        csv.writer(stream).writerow([*key, period or posting[:7], posting[:10], posting, posting, "system", currency, 2])
    with (delivery / "journal_lines.csv").open("a", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow([*key, 1, "6602", currency, amount, 0, amount, 0, posting])
        writer.writerow([*key, 2, "2202", currency, 0, amount, 0, amount, available])


def test_features_use_whole_journals_and_trace_inputs(delivery):
    report = snapshot(delivery)
    rows = by_journal(report)
    assert list(rows) == ["J016", "J017", "J018"]
    journal = rows["J017"]
    assert journal["values"] == {
        "ledger_amount": Decimal("48000.00"), "ledger_currency": "CNY", "period_end_manual": True,
        "account_combination_frequency": 1.0, "rare_account_combination": False,
        "amount_deviation_from_history": Decimal("1"), "approval_status": "unknown", "reversal_role": "unknown",
    }
    evidence = journal["evidence"]
    assert evidence["header"]["source"] == "manual"
    assert evidence["debit_accounts"] == ("6602",)
    assert evidence["credit_accounts"] == ("2202",)
    assert [line["line_no"] for line in evidence["lines"]] == [1, 2]
    assert evidence["history"]["reference_count"] == evidence["history"]["same_combination_count"] == 3
    assert evidence["history"]["amount_median"] == Decimal("24000.00")
    assert evidence["history"]["same_combination_max_ready_at"] == aware_time("2026-10-30T09:05:00+08:00")
    available = journal["feature_available_at"]
    assert available["ledger_amount"] == aware_time("2026-10-31T18:05:00+08:00")
    assert available["amount_deviation_from_history"] == available["approval_status"] == aware_time(OCTOBER)
    assert rows["J016"]["values"]["rare_account_combination"] is None
    assert rows["J016"]["feature_available_at"]["amount_deviation_from_history"] is None
    assert rows["J018"]["values"]["ledger_amount"] == Decimal("710.00")
    assert rows["J018"]["values"]["rare_account_combination"] is True
    assert rows["J018"]["values"]["period_end_manual"] is False
    assert rows["J018"]["evidence"]["approval"]["approval_id"] == "A018-1"
    assert all(at is None or at <= report["batch"]["as_of"]
               for row in rows.values() for at in row["feature_available_at"].values())


def test_fixed_cutoff_is_invariant_to_later_deliveries(delivery, tmp_path):
    earlier = copytree(delivery, tmp_path / "earlier")
    for name in ("journal_headers", "journal_lines", "approvals", "reversals"):
        path = earlier / f"{name}.csv"
        rows = [row for row in path.read_text().splitlines(keepends=True)
                if "J019" not in row and "J020" not in row and "A017-" not in row]
        path.write_text("".join(rows))
    (earlier / "reviews.csv").unlink()
    (delivery / "reviews.csv").write_text("this review file has invalid columns\n")
    add_journal(delivery, "JLATE", aware_time("2026-09-29T12:00:00+08:00"),
                visible=aware_time("2026-11-03T09:01:00+08:00"))

    before = snapshot(earlier)
    after = snapshot(delivery)
    assert before["features"] == after["features"]
    assert before["batch"]["snapshot_id"] != after["batch"]["snapshot_id"]
    early = by_journal(snapshot(delivery, "2026-11-03T09:00:59+08:00"))["J017"]
    later = by_journal(snapshot(delivery, "2026-11-03T09:01:00+08:00"))["J017"]
    assert early["evidence"]["history"]["same_combination_count"] == 3
    assert later["evidence"]["history"]["same_combination_count"] == 4
    assert later["evidence"]["history"]["amount_median"] == Decimal("36000.00")


def test_history_window_excludes_equal_and_later_posts_and_other_scopes(delivery):
    posted = aware_time("2026-10-31T18:00:00+08:00")
    window_start = posted - timedelta(days=90)
    add_journal(delivery, "JATSTART", window_start, amount="36000.00")
    add_journal(delivery, "JBEFORE", window_start - timedelta(seconds=1))
    add_journal(delivery, "JATEND", posted)
    add_journal(delivery, "JAFTER", posted + timedelta(seconds=1))
    add_journal(delivery, "JOTHERLEDGER", posted - timedelta(hours=1), ledger_id="GL02")
    add_journal(delivery, "JOTHERCOMPANY", posted - timedelta(hours=1), company_id="C02")
    add_journal(delivery, "JOTHERCURRENCY", posted - timedelta(hours=1), currency="USD")
    history = by_journal(snapshot(delivery))["J017"]["evidence"]["history"]
    assert history["posted_at_from"] == window_start
    assert history["posted_at_before"] == posted
    assert history["reference_count"] == history["same_combination_count"] == 4
    assert history["amount_median"] == Decimal("30000.00")


def test_approval_visibility_and_latest_occurred_determines_status(delivery):
    cutoff = "2026-11-03T09:20:00+08:00"
    path = delivery / "approvals.csv"
    with path.open("a") as stream:
        stream.write("C01,GL01,J017,A017-3,submitted,2026-11-02T16:40:00+08:00,2026-11-03T09:21:00+08:00\n")
    before = by_journal(snapshot(delivery, "2026-11-03T09:19:59+08:00"))["J017"]
    on_time = by_journal(snapshot(delivery, cutoff))["J017"]
    after = by_journal(snapshot(delivery, "2026-11-03T09:21:00+08:00"))["J017"]
    assert before["values"]["approval_status"] == "submitted"
    assert on_time["values"]["approval_status"] == after["values"]["approval_status"] == "approved"
    assert on_time["feature_available_at"]["approval_status"] == aware_time(cutoff)
    assert after["evidence"]["approval"]["approval_id"] == "A017-2"


def test_carryovers_and_reversal_visibility(delivery):
    path = delivery / "journal_headers.csv"
    counterpart_available = "2026-11-04T11:40:00+08:00"
    path.write_text(path.read_text().replace("2026-11-03T10:35:00+08:00", counterpart_available))
    early = by_journal(snapshot(delivery, "2026-11-04T11:34:59+08:00"))["J017"]
    between = by_journal(snapshot(delivery, "2026-11-04T11:39:59+08:00"))["J017"]
    visible = by_journal(snapshot(delivery, counterpart_available))["J017"]
    assert early["values"]["reversal_role"] == between["values"]["reversal_role"] == "unknown"
    assert visible["values"]["reversal_role"] == "original"
    assert visible["feature_available_at"]["reversal_role"] == aware_time(counterpart_available)
    assert visible["evidence"]["reversal_links"][0]["reversal_journal_id"] == "J019"

    november = by_journal(snapshot(delivery, NOVEMBER, "2026-11", OCTOBER))
    assert list(november) == ["J019", "J020"]
    assert all(row["carryover"] for row in november.values())
    assert november["J019"]["values"]["period_end_manual"] is True
    assert november["J019"]["values"]["reversal_role"] == "reversal"
    assert november["J019"]["evidence"]["history"]["same_combination_count"] == 0
    assert november["J020"]["evidence"]["history"]["amount_median"] == Decimal("36000.00")


def test_feature_cli_with_no_review_source(delivery):
    (delivery / "reviews.csv").unlink()
    root = FIXTURES.parents[2]
    command = [sys.executable, str(root / "tools/check_journal_import.py"), "--input", str(delivery), "--batch-id",
               "close-2026-10", "--period", "2026-10", "--as-of", OCTOBER, "--features"]
    report = json.loads(subprocess.check_output(command, cwd=root, text=True))
    assert by_journal(report)["J017"]["values"]["amount_deviation_from_history"] == "1"
    assert "review_records" not in report
