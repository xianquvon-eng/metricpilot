"""Resolve review evidence on a fixed scoring cohort at a separate label cutoff."""

from collections import Counter, defaultdict
from datetime import datetime
from statistics import median

from .contracts import JOURNAL_KEY, JOURNAL_REVIEW_TARGETS, aware


def _resolve(records: list[dict]) -> tuple[str, str, dict | None]:
    superseded = {prior for row in records for prior in row.get("supersedes_review_ids") or ()}
    finals = [row for row in records if JOURNAL_REVIEW_TARGETS[row["review_status"]] is not None
              and row["review_id"] not in superseded]
    if len({row["review_status"] for row in finals}) > 1:
        return "pending", "conflicting_final_reviews", None

    final = max(finals, key=lambda row: (row["confirmed_at"], row["label_available_at"], row["review_id"]),
                default=None)
    pending = [row for row in records if row["review_status"] == "pending"
               and (final is None or (row["reviewed_at"] is not None and row["reviewed_at"] > final["confirmed_at"]))]
    if pending:
        return "pending", "review_pending", pending[-1]
    if final is not None:
        return final["review_status"], "final_review", final
    if records:
        return "unreviewed", "explicitly_unreviewed", records[-1]
    return "unreviewed", "no_visible_review", None


def _label(key: tuple[str, ...], records: list[dict]) -> dict:
    records = sorted(records, key=lambda row: (row["label_available_at"], row["review_id"]))
    status, reason, selected = _resolve(records)
    source = selected or {}
    target = JOURNAL_REVIEW_TARGETS[status]
    return {
        "journal_key": key,
        "review_status": status,
        "label_reason": reason,
        "target": target,
        "selected_review_id": source.get("review_id"),
        "reviewed_at": source.get("reviewed_at"),
        "confirmed_at": source.get("confirmed_at") if target is not None else None,
        "label_available_at": source.get("label_available_at") if target is not None else None,
        "finding_code": source.get("finding_code") if target == 1 else None,
        "impact_amount": source.get("impact_amount") if target == 1 else None,
        "impact_currency": source.get("impact_currency") if target == 1 else None,
        "evidence_ref": source.get("evidence_ref"),
        "review_records": [dict(row) for row in records],
    }


def _delay_stats(seconds) -> dict:
    values = list(seconds)
    if not values:
        return {"count": 0, "min": None, "median": None, "max": None}
    return {"count": len(values), "min": min(values), "median": median(values), "max": max(values)}


def _quality(labels: list[dict], scoring_as_of: datetime, review_source_state: str) -> dict:
    states = Counter(row["review_status"] for row in labels)
    decided = [row for row in labels if row["target"] is not None]
    positives = [row for row in decided if row["target"] == 1]
    return {
        "review_source_state": review_source_state,
        "scoring_objects": len(labels),
        "status_counts": {state: states[state] for state in JOURNAL_REVIEW_TARGETS},
        "reason_counts": dict(Counter(row["label_reason"] for row in labels)),
        "decided_labels": len(decided),
        "positive_labels": len(positives),
        "decidable_coverage": len(decided) / len(labels) if labels else None,
        "positives_without_finding_code": sum(row["finding_code"] is None for row in positives),
        "positives_without_impact_amount": sum(row["impact_amount"] is None for row in positives),
        "delay_seconds": {
            "scoring_to_label_available": _delay_stats(
                (row["label_available_at"] - scoring_as_of).total_seconds() for row in decided),
            "review_to_label_available": _delay_stats(
                (row["label_available_at"] - row["reviewed_at"]).total_seconds() for row in decided),
            "confirmation_to_label_available": _delay_stats(
                (row["label_available_at"] - row["confirmed_at"]).total_seconds() for row in decided),
        },
    }


def build_journal_labels(imported: dict, *, labels_as_of: datetime) -> dict:
    """Attach only cutoff-visible review records to each eligible journal in an accepted import."""
    source_quality = imported["quality_report"]
    if source_quality["import_status"] != "accepted":
        raise ValueError("labels require an accepted journal import")
    cutoff = aware(labels_as_of, "labels_as_of")
    batch = imported["batch"]
    if cutoff < batch["as_of"]:
        raise ValueError("labels_as_of must be at or after the scoring as_of")

    visible_reviews = defaultdict(list)
    for row in imported["review_records"]:
        if row["label_available_at"] <= cutoff:
            visible_reviews[tuple(row[field] for field in JOURNAL_KEY)].append(row)
    labels = [_label(key, visible_reviews.get(key, []))
              for key in (row["journal_key"] for row in imported["scoring_objects"])]
    return {
        "label_version": "1.0",
        "batch": dict(batch),
        "labels_as_of": cutoff,
        "labels": labels,
        "label_quality_report": _quality(labels, batch["as_of"], source_quality["sources"]["reviews"]["state"]),
    }
