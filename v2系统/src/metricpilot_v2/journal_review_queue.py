"""Build a frozen-model review queue and replay timestamped human feedback."""

from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from heapq import nsmallest
import json
from statistics import median

from .adapters.journal_batch import (
    OPTIONAL_REVIEW_FIELDS, TABLE_FIELDS, TABLE_KEYS, _parse, _validate_review_references, _validate_row,
    aware_time,
)
from .contracts import JOURNAL_KEY, JOURNAL_REVIEW_TARGETS, aware
from .journal_labels import build_journal_labels


QUEUE_LANE = "model_queue"
SAMPLE_LANE = "spot_check"
LANES = (QUEUE_LANE, SAMPLE_LANE)
REVIEW_COLUMNS = (*TABLE_KEYS["reviews"], *TABLE_FIELDS["reviews"], *OPTIONAL_REVIEW_FIELDS)
FEEDBACK_COLUMNS = ("queue_id", "work_item_id", "review_started_at", *REVIEW_COLUMNS)


def _json_value(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError(f"cannot serialize {type(value).__name__}")


def _digest(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
                         default=_json_value)
    return sha256(payload.encode("utf-8")).hexdigest()


def _time(value, field):
    return aware(aware_time(value) if isinstance(value, str) else value, field)


def _model_fields(encoded_features):
    fields = []
    for name in encoded_features:
        if name.startswith("approval_"):
            name = "approval_status"
        elif name == "visible_reversal":
            name = "reversal_role"
        if name not in fields:
            fields.append(name)
    return fields


def build_review_queue(snapshot, scored, method, encoded_features, source_files, *, sample_size=0, sample_seed=7,
                       input_data_kind=None):
    if type(sample_size) is not int or sample_size < 0 or type(sample_seed) is not int:
        raise ValueError("spot-check sample size must be a nonnegative integer and seed an integer")
    if input_data_kind is not None and input_data_kind not in {"business", "synthetic"}:
        raise ValueError("input data kind must be business or synthetic")
    batch = snapshot["batch"]
    if batch != scored["batch"]:
        raise ValueError("scoring result belongs to another batch snapshot")
    ranking = scored["rankings"][method]
    candidates = {tuple(row["journal_key"]): row for row in snapshot["features"]}
    ranked = ranking["rows"]
    ranked_keys = [tuple(row["journal_key"]) for row in ranked]
    if len(ranked_keys) != len(candidates) or set(ranked_keys) != candidates.keys():
        raise ValueError("ranked journals do not cover the scoring cohort")
    budget = scored["operating_point"]["review_budget"]
    size = min(budget, len(ranked))
    if ranking["effective_budget"] != size or any(
            row["rank"] != index or row["selected"] != (index <= size) for index, row in enumerate(ranked, start=1)):
        raise ValueError("ranking is inconsistent with the frozen review budget")
    eligible = ranked[size:]
    seed_scope = (batch["batch_id"], _time(batch["as_of"], "as_of"), sample_seed)
    sample = nsmallest(sample_size, eligible,
                       key=lambda row: (_digest((*seed_scope, row["journal_key"])), tuple(row["journal_key"])))
    probability = len(sample) / len(eligible) if eligible else None
    model_fields = _model_fields(encoded_features)

    def item(row, lane):
        key = tuple(row["journal_key"])
        journal = candidates[key]
        return {
            "work_item_id": _digest((batch, scored["model_version"], method, lane, key)),
            "journal_key": key, "scored_at": batch["as_of"], "model_version": scored["model_version"],
            "review_lane": lane, "rank": row["rank"], "risk_score": row["score"],
            "selection_basis": {"kind": "frozen_top_k", "cutoff_score": ranking["cutoff_score"]}
            if lane == QUEUE_LANE else {"kind": "nonqueue_hash_sample", "inclusion_probability": probability},
            "model_inputs": {name: {"value": journal["values"][name],
                                    "available_at": journal["feature_available_at"][name]} for name in model_fields},
            "carryover": journal["carryover"], "accounting_period": journal["accounting_period"],
            "journal_amount": journal["values"]["ledger_amount"], "currency": journal["values"]["ledger_currency"],
            "source_keys": {"journal_headers.csv": key,
                            "journal_lines.csv": [(*key, line["line_no"]) for line in journal["evidence"]["lines"]]},
            "evidence": journal["evidence"],
        }

    queue = {
        "queue_schema": 1, "data_kind": input_data_kind or scored["data_kind"], "batch": batch,
        "model_version": scored["model_version"], "method": method, "source_files": source_files,
        "feature_version": snapshot["feature_version"], "candidates": len(ranked),
        "requested_budget": budget, "effective_budget": size, "tie_break": scored["operating_point"]["tie_break"],
        "spot_check_design": {"strategy": "sha256_seeded_order_without_replacement", "seed": sample_seed,
                              "excluded_ranked_count": size, "population": len(eligible),
                              "requested": sample_size, "selected": len(sample), "inclusion_probability": probability},
        "items": [item(row, QUEUE_LANE) for row in ranked[:size]] + [item(row, SAMPLE_LANE) for row in sample],
    }
    if input_data_kind is not None:
        queue["model_training_data_kind"] = scored["data_kind"]
    queue["queue_id"] = _digest(queue)
    return queue


def queue_items(queue):
    contents = {name: value for name, value in queue.items() if name != "queue_id"}
    if queue["queue_schema"] != 1 or _digest(contents) != queue["queue_id"]:
        raise ValueError("queue contents do not match queue_id")
    items = {row["work_item_id"]: row for row in queue["items"]}
    if len(items) != len(queue["items"]) or len({tuple(row["journal_key"]) for row in items.values()}) != len(items):
        raise ValueError("queue contains repeated work items or journals")
    counts = Counter(row["review_lane"] for row in items.values())
    if (set(counts) - set(LANES) or counts[QUEUE_LANE] != queue["effective_budget"]
            or counts[SAMPLE_LANE] != queue["spot_check_design"]["selected"]):
        raise ValueError("queue items do not agree with recorded review and spot-check sizes")
    return items


def normalize_feedback(queue, raw_rows):
    """Validate events against the work items and the existing Task 03 review contract."""
    items = queue_items(queue)
    scored_at = _time(queue["batch"]["as_of"], "as_of")
    records = {}
    for raw in raw_rows:
        work_id = raw["work_item_id"].strip()
        if raw["queue_id"].strip() != queue["queue_id"] or work_id not in items:
            raise ValueError("feedback references another queue or an unknown work item")
        row = {field: _parse(field, raw[field].strip()) for field in REVIEW_COLUMNS}
        journal_key = tuple(row[field] for field in JOURNAL_KEY)
        if journal_key != tuple(items[work_id]["journal_key"]):
            raise ValueError(f"feedback journal does not match work item: {work_id}")
        _validate_row("reviews", row)
        started = aware_time(raw["review_started_at"].strip()) if raw["review_started_at"].strip() else None
        reviewed = row["reviewed_at"]
        if any(time is not None and time < scored_at for time in (started, reviewed, row["confirmed_at"], row["label_available_at"])):
            raise ValueError(f"feedback predates scoring: {row['review_id']}")
        if started is not None and (started > row["label_available_at"] or (reviewed is not None and started > reviewed)):
            raise ValueError(f"review_started_at follows the review or publication: {row['review_id']}")
        record = {**row, "work_item_id": work_id, "queue_id": queue["queue_id"], "review_started_at": started}
        event = (*journal_key, row["review_id"])
        previous = records.setdefault(event, record)
        if previous != record:
            raise ValueError(f"conflicting duplicate review event: {event}")

    errors = []

    def issue(_table, code, _line, detail):
        errors.append((code, detail))

    _validate_review_references(records, issue)
    if errors:
        raise ValueError(f"invalid review adjudication reference: {errors[0][1]}")
    return [row for _, row in sorted(records.items())]


def _lane_report(lanes, labels, sessions):
    statuses = Counter(labels[key]["review_status"] for key in lanes)
    durations = [sum(sessions[key].values()) for key in lanes if sessions[key]]
    return {"items": len(lanes), "status_counts": {status: statuses[status] for status in JOURNAL_REVIEW_TARGETS},
            "decided": statuses["confirmed_issue"] + statuses["reviewed_normal"],
            "review_seconds": {"measured_items": len(durations), "total": sum(durations),
                               "median": median(durations) if durations else None,
                               "max": max(durations, default=None)}}


def replay_feedback(queue, records, cutoffs):
    items = queue_items(queue)
    if not cutoffs:
        raise ValueError("at least one label cutoff is required")
    cutoffs = sorted({_time(cutoff, "labels_as_of") for cutoff in cutoffs})
    batch = dict(queue["batch"])
    batch["as_of"] = _time(batch["as_of"], "as_of")
    if batch["previous_as_of"] is not None:
        batch["previous_as_of"] = _time(batch["previous_as_of"], "previous_as_of")
    canonical = [{name: row[name] for name in REVIEW_COLUMNS} for row in records]
    lane_keys = {lane: [tuple(row["journal_key"]) for row in items.values() if row["review_lane"] == lane]
                 for lane in LANES}
    imported = {"batch": batch, "scoring_objects": [{"journal_key": tuple(row["journal_key"])} for row in items.values()],
                "review_records": canonical, "quality_report": {"import_status": "accepted", "sources": {
                    "reviews": {"state": "delivered" if records else "no_records"}}}}
    timeline, previous = [], {}
    for cutoff in cutoffs:
        snapshot = build_journal_labels(imported, labels_as_of=cutoff)
        labels = {tuple(row["journal_key"]): row for row in snapshot["labels"]}
        sessions = defaultdict(dict)
        visible = [row for row in records if row["label_available_at"] <= cutoff]
        for row in visible:
            started, reviewed = row["review_started_at"], row["reviewed_at"]
            if started is not None and reviewed is not None:
                key = tuple(row[field] for field in JOURNAL_KEY)
                sessions[key][(row["reviewer_id"], started, reviewed)] = (reviewed - started).total_seconds()
        changes = Counter(f"{previous[key]['review_status']}->{row['review_status']}" for key, row in labels.items()
                          if key in previous and previous[key]["review_status"] != row["review_status"])
        revised = sum(previous[key]["target"] is not None and previous[key]["target"] != row["target"]
                      for key, row in labels.items() if key in previous)
        timeline.append({"labels_as_of": cutoff, "visible_review_events": len(visible),
                         "lanes": {lane: _lane_report(keys, labels, sessions) for lane, keys in lane_keys.items()},
                         "status_changes_from_previous": dict(changes), "previously_decided_revised": revised})
        previous = labels
    return {"queue_id": queue["queue_id"], "data_kind": queue["data_kind"], "batch": batch,
            "model_version": queue["model_version"], "accepted_review_events": len(records),
            "timeline": timeline, "latest_label_snapshot": snapshot}
