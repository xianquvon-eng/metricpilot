from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
import json

import pytest

from metricpilot_v2.adapters.journal_batch import aware_time
from metricpilot_v2.journal_review_queue import (
    FEEDBACK_COLUMNS, QUEUE_LANE, SAMPLE_LANE, build_review_queue, normalize_feedback, queue_items,
    replay_feedback,
)


AT = aware_time("2024-08-05T09:00:00+02:00")
METHOD = "gradient_boosting"


def make_queue(budget=1, candidate_count=4, sample_size=2, input_data_kind=None):
    batch = {"batch_id": "close-2024-07", "accounting_period": "2024-07", "snapshot_id": "source-snapshot",
             "as_of": AT, "previous_as_of": None}
    keys = [("C1", "GL", f"J{i}") for i in range(candidate_count)]
    features = [{"journal_key": key, "accounting_period": "2024-07", "carryover": False,
                 "values": {"period_end_manual": True, "ledger_amount": Decimal("50.00"), "ledger_currency": "EUR"},
                 "feature_available_at": {"period_end_manual": AT},
                 "evidence": {"header": {"source": "manual", "available_at": AT}, "lines": [{"line_no": 1}]}}
                for key in keys]
    effective = min(budget, len(keys))
    rank = [{"journal_key": key, "rank": index, "score": 1 / index, "selected": index <= effective}
            for index, key in enumerate(keys, start=1)]
    scored = {"batch": batch, "data_kind": "synthetic", "model_version": "frozen-version",
              "operating_point": {"review_budget": budget, "tie_break": "score_desc_then_company_ledger_journal_asc"},
              "rankings": {METHOD: {"effective_budget": effective, "rows": rank,
                                    "cutoff_score": rank[effective - 1]["score"] if effective else None}}}
    return build_review_queue({"batch": batch, "feature_version": "1.0", "features": features}, scored, METHOD,
                              ["period_end_manual"], {"journal_headers.csv": {"sha256": "source"}},
                              sample_size=sample_size, input_data_kind=input_data_kind)


def feedback(queue, item, review_id, status, *, started=None, reviewed=None, confirmed=None, available):
    def timestamp(value):
        return value.isoformat() if value is not None else ""

    row = dict.fromkeys(FEEDBACK_COLUMNS, "")
    row.update(dict(zip(("company_id", "ledger_id", "journal_id"), item["journal_key"], strict=True)))
    row.update(queue_id=queue["queue_id"], work_item_id=item["work_item_id"], review_id=review_id,
               review_status=status, reviewer_id="REV1", reviewed_at=timestamp(reviewed),
               review_started_at=timestamp(started), confirmed_at=timestamp(confirmed),
               label_available_at=timestamp(available), evidence_ref="case/evidence")
    return row


def test_queue_roundtrip_and_sample_provenance():
    queue = make_queue()
    assert queue == make_queue()
    assert queue["effective_budget"] == 1
    assert queue["spot_check_design"]["inclusion_probability"] == 2 / 3
    assert [item["review_lane"] for item in queue["items"]] == [QUEUE_LANE, SAMPLE_LANE, SAMPLE_LANE]
    assert all(item["rank"] > 1 for item in queue["items"][1:])
    first = queue["items"][0]
    assert first["selection_basis"] == {"kind": "frozen_top_k", "cutoff_score": 1.0}
    assert first["source_keys"]["journal_lines.csv"] == [("C1", "GL", "J0", 1)]
    assert first["model_inputs"]["period_end_manual"] == {"value": True, "available_at": AT}
    decoded = json.loads(json.dumps(queue, default=lambda value: str(value) if isinstance(value, Decimal)
                                    else value.isoformat()))
    assert len(queue_items(decoded)) == 3
    decoded["items"][0]["rank"] = 2
    with pytest.raises(ValueError, match="queue contents"):
        queue_items(decoded)


def test_queue_budget_is_capped_by_available_journals():
    queue = make_queue(budget=50, candidate_count=3, sample_size=10)
    assert queue["requested_budget"] == 50 and queue["effective_budget"] == 3
    assert queue["spot_check_design"]["selected"] == 0
    assert queue["spot_check_design"]["inclusion_probability"] is None
    empty = make_queue(budget=50, candidate_count=0)
    assert queue_items(empty) == {}


def test_real_queue_records_training_provenance_separately():
    queue = make_queue(input_data_kind="business")
    assert queue["data_kind"] == "business"
    assert queue["model_training_data_kind"] == "synthetic"
    assert queue_items(queue)


def test_feedback_respects_availability_and_deduplicates_work_time():
    queue = make_queue()
    queued, sampled, _ = queue["items"]
    start = AT + timedelta(hours=1)
    reviewed = start + timedelta(minutes=12)
    pending_at = reviewed + timedelta(minutes=1)
    confirmed = reviewed + timedelta(hours=1)
    available = confirmed + timedelta(minutes=5)
    pending = feedback(queue, queued, "R1", "pending", started=start, reviewed=reviewed, available=pending_at)
    final = feedback(queue, queued, "R2", "confirmed_issue", started=start, reviewed=reviewed, confirmed=confirmed,
                     available=available)
    in_progress = feedback(queue, sampled, "R3", "pending", started=start, available=start)
    events = normalize_feedback(queue, [pending, final, pending, in_progress])
    result = replay_feedback(queue, events, [AT, pending_at, confirmed, available])
    before, during, waiting, after = result["timeline"]
    assert before["visible_review_events"] == 0
    assert during["lanes"][QUEUE_LANE]["status_counts"]["pending"] == 1
    assert waiting["lanes"][QUEUE_LANE]["decided"] == 0
    assert after["status_changes_from_previous"] == {"pending->confirmed_issue": 1}
    assert after["lanes"][QUEUE_LANE]["review_seconds"] == {"measured_items": 1, "total": 720, "median": 720, "max": 720}
    assert after["lanes"][SAMPLE_LANE]["review_seconds"]["measured_items"] == 0
    latest = result["latest_label_snapshot"]["labels"][0]
    assert latest["confirmed_at"] == confirmed and latest["label_available_at"] == available
    assert result["accepted_review_events"] == 3


def test_feedback_rejects_mismatched_delayed_and_conflicting_records():
    queue = make_queue()
    queued = queue["items"][0]
    row = feedback(queue, queued, "R1", "pending", available=AT + timedelta(minutes=1))
    with pytest.raises(ValueError, match="another queue"):
        normalize_feedback(queue, [{**row, "queue_id": "wrong"}])
    with pytest.raises(ValueError, match="journal does not match"):
        normalize_feedback(queue, [{**row, "journal_id": "wrong"}])
    with pytest.raises(ValueError, match="predates scoring"):
        normalize_feedback(queue, [{**row, "label_available_at": (AT - timedelta(seconds=1)).isoformat()}])
    with pytest.raises(ValueError, match="conflicting duplicate"):
        normalize_feedback(queue, [row, {**row, "evidence_ref": "different/evidence"}])
    corrupt = deepcopy(queue)
    corrupt["items"] = []
    with pytest.raises(ValueError, match="queue contents"):
        normalize_feedback(corrupt, [])
