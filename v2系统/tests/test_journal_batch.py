from decimal import Decimal
from pathlib import Path
import shlex
from shutil import copytree
import subprocess
import sys

import pytest

from metricpilot_v2.adapters.journal_batch import aware_time, load_journal_batch


FIXTURES = Path(__file__).parent / "fixtures" / "risk_next"
OCTOBER = aware_time("2026-11-03T09:00:00+08:00")
NOVEMBER = aware_time("2026-12-03T09:00:00+08:00")


def october(directory=FIXTURES):
    return load_journal_batch(directory, batch_id="close-2026-10", period="2026-10", as_of=OCTOBER)


def by_journal(result):
    return {row["journal_key"][2]: row for row in result["scoring_objects"]}


def test_cli_guides_python_without_project_installation(tmp_path):
    project = FIXTURES.parents[2].resolve()
    args = ["--input", "delivery with spaces", "--help"]
    result = subprocess.run([sys.executable, "-I", "-S", str(project / "tools/check_journal_import.py"), *args],
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 2
    assert result.stdout == ""
    message, command = result.stderr.splitlines()
    assert "metricpilot_v2" in message
    assert shlex.split(command) == ["uv", "run", "--frozen", "--directory", str(project), "python",
                                     "tools/check_journal_import.py", *args]


def test_whole_journal_foreign_currency_and_as_of():
    result = october()
    assert result["quality_report"]["journal_status_counts"] == {
        "ready": 3, "header_not_visible": 1, "incomplete_lines": 1,
    }
    journals = by_journal(result)
    assert list(journals) == ["J016", "J017", "J018"]
    assert journals["J017"]["approval_evidence"] == journals["J016"]["approval_evidence"] == "unknown"
    assert journals["J017"]["approvals"] == journals["J017"]["reversals"] == []
    assert len(journals["J017"]["lines"]) == 2
    assert journals["J018"]["approval_evidence"] == "observed"
    first, second = journals["J018"]["lines"]
    assert (first["currency"], first["debit"]) == ("USD", Decimal("100.00"))
    assert (second["currency"], second["credit"]) == ("CNY", Decimal("710.00"))
    assert first["ledger_debit"] == second["ledger_credit"] == Decimal("710.00")
    assert len(result["review_records"]) == 3
    assert all(row["label_available_at"] > OCTOBER for row in result["review_records"])
    assert all("reviews" not in row for row in journals.values())


def test_late_posting_and_late_line_roll_to_next_batch():
    result = load_journal_batch(FIXTURES, batch_id="close-2026-11", period="2026-11", as_of=NOVEMBER,
                                previous_as_of=OCTOBER)
    assert result["quality_report"]["journal_status_counts"] == {"ready": 2, "already_available_in_prior_batch": 3}
    journals = by_journal(result)
    assert list(journals) == ["J019", "J020"]
    assert all(row["carryover"] and row["header"]["accounting_period"] == "2026-10" for row in journals.values())
    assert [(row["original_journal_id"], row["reversal_journal_id"]) for row in journals["J019"]["reversals"]] == [
        ("J017", "J019"),
    ]


def test_multiple_approvals_join_without_multiplying_lines():
    later = load_journal_batch(FIXTURES, batch_id="october-replay", period="2026-10", as_of=NOVEMBER)
    journal = by_journal(later)["J017"]
    assert list(by_journal(later)) == ["J016", "J017", "J018", "J019", "J020"]
    assert len(journal["lines"]) == 2
    assert [row["approval_result"] for row in journal["approvals"]] == ["submitted", "approved"]
    assert [row["reversal_journal_id"] for row in journal["reversals"]] == ["J019"]


def test_reimport_is_deduplicated_but_conflicting_values_reject_delivery(tmp_path):
    delivery = copytree(FIXTURES, tmp_path / "delivery")
    for path in delivery.glob("*.csv"):
        rows = path.read_text().splitlines(keepends=True)[1:]
        with path.open("a") as stream:
            stream.writelines(rows)
    repeated = october(delivery)
    original = october()
    assert repeated["scoring_objects"] == original["scoring_objects"]
    assert repeated["review_records"] == original["review_records"]
    for source in repeated["quality_report"]["sources"].values():
        assert source["duplicate_rows"] == source["unique_rows"] > 0

    path = delivery / "journal_lines.csv"
    line = path.read_text().splitlines()[1]
    with path.open("a") as stream:
        stream.write(line.replace(",6602,", ",6603,") + "\n")
    conflict = october(delivery)
    assert conflict["quality_report"]["issue_counts"] == {"conflicting_duplicate": 1}
    assert conflict["quality_report"]["import_status"] == "rejected"
    assert conflict["scoring_objects"] == conflict["review_records"] == []


@pytest.mark.parametrize("has_header", [True, False])
def test_missing_and_empty_approval_sources_are_distinct(tmp_path, has_header):
    delivery = copytree(FIXTURES, tmp_path / "delivery")
    path = delivery / "approvals.csv"
    if has_header:
        path.write_text(path.read_text().splitlines()[0] + "\n")
    else:
        path.unlink()
    result = october(delivery)
    assert result["quality_report"]["sources"]["approvals"]["state"] == (
        "no_records" if has_header else "source_unavailable"
    )
    assert len(result["scoring_objects"]) == 3
    assert result["quality_report"]["approval_evidence_counts"] == {"unknown": 3}


@pytest.mark.parametrize(("old", "new", "issue"), [
    ("J018,A018-1,approved", "J018,A018-1,", "invalid_row"),
    ("J018,A018-1,approved", "J099,A018-1,approved", "orphan_key"),
    ("2026-10-31T18:15:00+08:00", "2026-10-31T18:15:00", "invalid_row"),
])
def test_invalid_approval_fields_and_foreign_keys_reject_delivery(tmp_path, old, new, issue):
    delivery = copytree(FIXTURES, tmp_path / "delivery")
    path = delivery / "approvals.csv"
    path.write_text(path.read_text().replace(old, new))
    result = october(delivery)
    assert result["quality_report"]["issue_counts"] == {issue: 1}
    assert result["quality_report"]["import_status"] == "rejected"
    assert result["scoring_objects"] == []


def test_ledger_imbalance_excludes_only_affected_journal(tmp_path):
    delivery = copytree(FIXTURES, tmp_path / "delivery")
    path = delivery / "journal_lines.csv"
    path.write_text(path.read_text().replace(",710.00,0.00,2026-10-31T18:15", ",711.00,0.00,2026-10-31T18:15"))
    result = october(delivery)
    assert result["quality_report"]["journal_status_counts"]["ledger_unbalanced"] == 1
    assert list(by_journal(result)) == ["J016", "J017"]


def test_linkage_keeps_same_journal_number_in_another_ledger_separate(tmp_path):
    delivery = copytree(FIXTURES, tmp_path / "delivery")
    for name in ("journal_headers", "journal_lines"):
        path = delivery / f"{name}.csv"
        rows = [row.replace("C01,GL01,", "C01,GL02,")
                for row in path.read_text().splitlines() if row.startswith("C01,GL01,J018,")]
        with path.open("a") as stream:
            stream.writelines(row + "\n" for row in rows)
    results = [row for row in october(delivery)["scoring_objects"] if row["journal_key"][2] == "J018"]
    assert [(row["journal_key"][1], len(row["lines"]), len(row["approvals"])) for row in results] == [
        ("GL01", 2, 1), ("GL02", 2, 0),
    ]
