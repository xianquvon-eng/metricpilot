import csv
from decimal import Decimal
import json
from pathlib import Path
from shutil import copyfile, copytree
import subprocess
import sys

import pytest

from metricpilot_v2.adapters.journal_batch import aware_time, load_journal_batch
from metricpilot_v2.journal_labels import build_journal_labels


FIXTURES = Path(__file__).parent / "fixtures" / "risk_next"
SCORING_AS_OF = "2026-11-03T09:00:00+08:00"
MATURE = "2026-11-04T11:05:00+08:00"
CONFLICT = "2026-11-05T10:20:00+08:00"
RESOLVED = "2026-11-06T10:05:00+08:00"


def october(directory=FIXTURES):
    return load_journal_batch(directory, batch_id="close-2026-10", period="2026-10", as_of=aware_time(SCORING_AS_OF))


def snapshot(cutoff, imported=None):
    return build_journal_labels(imported if imported is not None else october(), labels_as_of=aware_time(cutoff))


def by_journal(result):
    return {row["journal_key"][-1]: row for row in result["labels"]}


@pytest.fixture
def with_adjudication(tmp_path):
    delivery = copytree(FIXTURES, tmp_path / "delivery")
    copyfile(FIXTURES / "reviews_task03.csv", delivery / "reviews.csv")
    return delivery


def test_cutoff_keeps_scoring_cohort_and_preserves_all_four_states():
    score_time = snapshot(SCORING_AS_OF)
    assert all(row["review_status"] == "unreviewed" and row["review_records"] == []
               for row in score_time["labels"])
    assert score_time["label_quality_report"]["decidable_coverage"] == 0
    pending = by_journal(snapshot("2026-11-04T11:04:59+08:00"))
    assert pending["J017"]["review_status"] == "pending"
    assert pending["J017"]["target"] is pending["J017"]["label_available_at"] is None
    assert [row["review_id"] for row in pending["J017"]["review_records"]] == ["R017-1"]
    mature = snapshot(MATURE)
    assert list(by_journal(mature)) == ["J016", "J017", "J018"]
    assert [row["target"] for row in mature["labels"]] == [None, 1, 0]
    assert by_journal(mature)["J017"]["label_available_at"] == aware_time(MATURE)
    assert by_journal(mature)["J017"]["impact_amount"] is None
    quality = mature["label_quality_report"]
    assert quality["status_counts"] == {"confirmed_issue": 1, "reviewed_normal": 1, "pending": 0, "unreviewed": 1}
    assert quality["positive_labels"] == quality["positives_without_impact_amount"] == 1
    assert quality["decided_labels"] == 2
    assert quality["decidable_coverage"] == 2 / 3
    assert quality["delay_seconds"]["confirmation_to_label_available"] == {
        "count": 2, "min": 300, "median": 300, "max": 300,
    }


def test_conflict_abstains_until_adjudication_is_available(with_adjudication):
    imported = october(with_adjudication)
    assert by_journal(snapshot(MATURE, imported))["J017"]["target"] == 1
    contested_report = snapshot(CONFLICT, imported)
    contested = by_journal(contested_report)["J017"]
    assert (contested["review_status"], contested["label_reason"], contested["target"]) == (
        "pending", "conflicting_final_reviews", None,
    )
    assert contested["confirmed_at"] is contested["selected_review_id"] is None
    assert [row["review_id"] for row in contested["review_records"]] == ["R017-1", "R017-2", "R017-3"]
    assert contested_report["label_quality_report"]["decidable_coverage"] == 1 / 3
    assert by_journal(snapshot("2026-11-06T10:04:59+08:00", imported))["J017"] == contested
    resolved = by_journal(snapshot(RESOLVED, imported))["J017"]
    assert (resolved["target"], resolved["selected_review_id"], resolved["label_available_at"]) == (
        1, "R017-4", aware_time(RESOLVED),
    )
    assert (resolved["impact_amount"], resolved["impact_currency"], resolved["evidence_ref"]) == (
        Decimal("48000.00"), "CNY", "CASE/J017/ADJUDICATION",
    )
    assert len(resolved["review_records"]) == 4


@pytest.mark.parametrize(("old", "new", "error"), [
    ('""R017-3""', '""R018-1""', "invalid_review_reference"),
    ('""R017-3""', '""R017-4""', "invalid_review_reference"),
    ('""R017-3""', '""R017-1""', "invalid_review_reference"),
    ("2026-11-05T10:20:00+08:00", "2026-11-07T10:20:00+08:00", "invalid_review_reference"),
    ("CASE/J017/ADJUDICATION,48000.00,CNY,", "CASE/J017/ADJUDICATION,48000.00,,", "invalid_row"),
])
def test_rejects_invalid_evidence(with_adjudication, old, new, error):
    path = with_adjudication / "reviews.csv"
    path.write_text(path.read_text().replace(old, new, 1))
    imported = october(with_adjudication)
    assert imported["quality_report"]["issue_counts"] == {error: 1}
    with pytest.raises(ValueError, match="accepted journal import"):
        snapshot(RESOLVED, imported)


def test_explicit_unreviewed_and_late_publication_of_pending(tmp_path):
    delivery = copytree(FIXTURES, tmp_path / "delivery")
    with (delivery / "reviews.csv").open("a", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["C01", "GL01", "J016", "R016-1", "unreviewed", "", "", "", SCORING_AS_OF, "", ""])
        writer.writerow(["C01", "GL01", "J017", "R017-3", "pending", "AUD-01", "2026-11-03T16:00:00+08:00",
                         "", "2026-11-05T09:00:00+08:00", "", "CASE/J017/BACKFILL"])
        writer.writerow(["C01", "GL01", "J017", "R017-4", "pending", "AUD-01", "2026-11-05T11:00:00+08:00",
                         "", "2026-11-05T11:05:00+08:00", "", "CASE/J017/REOPEN"])
    imported = october(delivery)
    rows = by_journal(snapshot(CONFLICT, imported))
    assert (rows["J016"]["label_reason"], rows["J016"]["target"]) == ("explicitly_unreviewed", None)
    assert rows["J017"]["target"] == 1
    reopened = by_journal(snapshot(RESOLVED, imported))["J017"]
    assert (reopened["label_reason"], reopened["selected_review_id"], reopened["target"]) == (
        "review_pending", "R017-4", None,
    )


def test_missing_review_source_and_empty_cohort(tmp_path):
    delivery = copytree(FIXTURES, tmp_path / "delivery")
    (delivery / "reviews.csv").unlink()
    quality = snapshot(MATURE, october(delivery))["label_quality_report"]
    assert quality["review_source_state"] == "source_unavailable"
    assert quality["status_counts"]["unreviewed"] == 3
    batch = load_journal_batch(delivery, batch_id="empty", period="2026-09", as_of=aware_time(SCORING_AS_OF))
    result = snapshot(MATURE, batch)
    assert result["labels"] == []
    assert result["label_quality_report"]["decidable_coverage"] is None
    with pytest.raises(ValueError, match="at or after"):
        snapshot("2026-11-03T08:59:59+08:00", batch)


def test_label_cli_composes_with_import():
    root = FIXTURES.parents[2]
    command = [sys.executable, str(root / "tools/check_journal_import.py"), "--batch-id", "close-2026-10", "--period",
               "2026-10", "--as-of", SCORING_AS_OF, "--labels-as-of", MATURE]
    result = subprocess.run(command, cwd=root, capture_output=True, text=True, check=True)
    report = json.loads(result.stdout)
    assert report["label_quality_report"]["positive_labels"] == 1
    assert by_journal(report)["J017"]["label_available_at"] == "2026-11-04T03:05:00+00:00"
