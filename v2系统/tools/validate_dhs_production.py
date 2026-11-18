"""Run the frozen journal workflow against the published DHS ledger snapshot."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, DecimalException
from pathlib import Path
from zoneinfo import ZoneInfo

from compare_journal_models import _digest, _json, _read_json, _score
from review_journal_queue import _csv, _write_bundle
from metricpilot_v2.adapters.journal_batch import TABLE_FIELDS, TABLE_KEYS, aware_time, load_journal_batch
from metricpilot_v2.config import resolve_project_path
from metricpilot_v2.contracts import JOURNAL_KEY
from metricpilot_v2.journal_features import build_journal_features
from metricpilot_v2.journal_review_queue import (
    FEEDBACK_COLUMNS, QUEUE_LANE, build_review_queue, normalize_feedback, queue_items, replay_feedback,
)


ROOT = Path(__file__).resolve().parents[1]
WORKBOOK = ".cache/risk_next/public_real_sources/DHS_FY2023-24_ledger.xlsx"
PROTOCOL = "configs/risk_next/dhs_production_acceptance.json"
DELIVERY = "data/processed/risk_next/dhs_production_acceptance"
FROZEN = "reports/risk_next/05_dfki_frozen"
OUTPUT = "reports/risk_next/dhs_production_acceptance"
CENT = Decimal("0.01")
SOURCE_FIELDS = ("JE Number", "JE Date", "Header Source", "JE Line Number", "JE Header Description",
                 "GL Account Number", "Debit Amount", "Credit Amount", "Date Posted")


def _identifier(value):
    number = int(value)
    if number <= 0 or number != Decimal(str(value)):
        raise ValueError("source identifiers must be positive integers")
    return number


def _day_end(value, zone):
    if not isinstance(value, datetime) or value.time() != time.min:
        raise ValueError("expected a day-level Date Posted")
    return datetime.combine(value.date() + timedelta(days=1), time.min, zone).astimezone(UTC)


def _read_workbook(path, protocol):
    from openpyxl import load_workbook

    if _digest(path) != protocol["workbook_sha256"]:
        raise ValueError("workbook does not match the published SHA-256")
    workbook = load_workbook(path, read_only=True, data_only=True)
    groups = defaultdict(list)
    ids = set()
    try:
        sheet = workbook[protocol["worksheet"]]
        values = sheet.iter_rows(min_row=protocol["header_row"], values_only=True)
        columns = [str(cell).strip() if cell is not None else "" for cell in next(values)]
        if any(columns.count(name) != 1 for name in SOURCE_FIELDS):
            raise ValueError("published workbook columns differ from the acceptance mapping")
        indexes = {name: columns.index(name) for name in SOURCE_FIELDS}
        for source_row, values in enumerate(values, start=protocol["header_row"] + 1):
            if all(value is None for value in values):
                continue
            row = {name: values[index] for name, index in indexes.items()}
            journal = str(_identifier(row["JE Number"]))
            line = _identifier(row["JE Line Number"])
            key = (journal, line)
            account = str(row["GL Account Number"] or "").strip()
            if key in ids or not account or str(row["Header Source"]).strip() != protocol["ledger_id"]:
                raise ValueError(f"duplicate line, missing account or unexpected source at workbook row {source_row}")
            business_day = row["JE Date"]
            if not isinstance(business_day, datetime) or business_day.time() != time.min:
                raise ValueError(f"expected a day-level JE Date at workbook row {source_row}")
            amounts = tuple(Decimal(str(row[field] or 0)) for field in ("Debit Amount", "Credit Amount"))
            if (any(not amount.is_finite() or amount < 0 or amount != amount.quantize(CENT) for amount in amounts)
                    or all(amounts)):
                raise ValueError(f"invalid debit or credit in workbook row {source_row}")
            ids.add(key)
            groups[journal].append({"line": line, "sheet_row": source_row, "account": account,
                                    "je_day": business_day.date(), "posted_day": row["Date Posted"],
                                    "description": str(row["JE Header Description"] or "").strip(),
                                    "debit": amounts[0].quantize(CENT), "credit": amounts[1].quantize(CENT)})
    finally:
        workbook.close()
    if len(groups) != protocol["expected_source_journals"] or len(ids) != protocol["expected_source_lines"]:
        raise ValueError("source journal and line counts differ from the acceptance record")
    return groups


def _map_delivery(groups, protocol, available_at):
    zone = ZoneInfo(protocol["source_timezone"])
    headers, lines, trace = [], [], []
    for journal, rows in sorted(groups.items()):
        dates = {(row["je_day"], row["posted_day"]) for row in rows}
        if len(dates) != 1:
            raise ValueError(f"inconsistent source dates for journal {journal}")
        business_day, posted_day = dates.pop()
        posted_at = _day_end(posted_day, zone)
        if posted_at > available_at:
            raise ValueError(f"source posting day follows the receipt snapshot: {journal}")
        key = dict(zip(JOURNAL_KEY, (protocol["company_id"], protocol["ledger_id"], journal), strict=True))
        nonzero = 0
        debit, credit = Decimal(0), Decimal(0)
        for row in sorted(rows, key=lambda item: item["line"]):
            accepted = bool(row["debit"] or row["credit"])
            trace.append({**key, "line_no": row["line"], "workbook_row": row["sheet_row"],
                          "kept_for_scoring": accepted, "debit": row["debit"], "credit": row["credit"]})
            if accepted:
                nonzero += 1
                debit += row["debit"]
                credit += row["credit"]
                lines.append({**key, "line_no": row["line"], "account_code": row["account"], "available_at": available_at,
                              "currency": protocol["currency"], "debit": row["debit"], "credit": row["credit"],
                              "ledger_debit": row["debit"], "ledger_credit": row["credit"]})
        if nonzero < 2 or debit != credit:
            raise ValueError(f"normalized journal is incomplete or unbalanced: {journal}")
        headers.append({**key, "accounting_period": business_day.isoformat()[:7], "business_date": business_day,
                        "posted_at": posted_at, "available_at": available_at, "ledger_currency": protocol["currency"],
                        "expected_line_count": nonzero})
    return headers, lines, trace


def _delivery(directory, headers, lines, assumption):
    _write_bundle(directory, {
        "journal_headers.csv": _csv((*TABLE_KEYS["journal_headers"], *TABLE_FIELDS["journal_headers"]),
                                    ({**row, "source": assumption} for row in headers)),
        "journal_lines.csv": _csv((*TABLE_KEYS["journal_lines"], *TABLE_FIELDS["journal_lines"]), lines),
    })


def _import(directory, batch):
    imported = load_journal_batch(directory, **batch, for_features=True)
    if imported["quality_report"]["import_status"] != "accepted":
        raise ValueError(f"canonical import rejected: {imported['quality_report']['issue_examples']}")
    return imported


def _scenario(directory, frozen, batch, protocol, method):
    import joblib
    from metricpilot_v2 import journal_models as models

    imported = _import(directory, batch)
    snapshot = build_journal_features(imported)
    scores = _score(frozen, snapshot, method, models, joblib)
    if scores["model_version"] != protocol["model_version"]:
        raise ValueError("model version differs from the acceptance protocol")
    ranks = {row["journal_key"][-1]: row for row in scores["rankings"][method]["rows"]}
    if len(ranks) != protocol["expected_source_journals"]:
        raise ValueError("canonical cohort does not cover the complete source extract")
    return imported, snapshot, scores, ranks


def _probe(groups, protocol, primary, sensitivity):
    outcomes = []
    for case in protocol["correction_probes"]:
        before, after = case["original"], case["correction"]
        original, correction = groups[before], groups[after]
        if not all(row["description"] == case["reference_text"] for row in correction):
            raise ValueError(f"documented correction text differs: {after}")
        fingerprints = Counter((row["account"], row["debit"], row["credit"]) for row in original
                               if row["debit"] or row["credit"])
        opposite = Counter((row["account"], row["credit"], row["debit"]) for row in correction
                           if row["debit"] or row["credit"])
        matches = sum((fingerprints & opposite).values())
        if matches == 0:
            raise ValueError(f"no matched opposite postings for evidence probe: {before} / {after}")
        outcomes.append({**case, "opposite_line_matches": matches,
                         "original_rows": [row["sheet_row"] for row in original],
                         "correction_rows": [row["sheet_row"] for row in correction],
                         "primary_original": primary[before], "sensitivity_original": sensitivity[before]})
    return outcomes


def run(workbook, protocol, delivery_root, frozen):
    source = _read_workbook(workbook, protocol)
    cutoff = aware_time(protocol["snapshot_as_of"])
    headers, lines, trace = _map_delivery(source, protocol, cutoff)
    main_map, alt_map = protocol["primary_source_assumption"], protocol["sensitivity_source_assumption"]
    if {main_map, alt_map} != {"system", "manual"}:
        raise ValueError("source sensitivity compares distinct system and manual scenarios")
    primary_dir, alternative_dir = delivery_root / main_map, delivery_root / alt_map
    _delivery(primary_dir, headers, lines, main_map)
    _delivery(alternative_dir, headers, lines, alt_map)
    manifest = _read_json(frozen / "frozen.json")
    if (manifest["model_version"] != protocol["model_version"]
            or manifest["operating_point"]["review_budget"] != protocol["review_budget"]):
        raise ValueError("frozen artifact or review budget differs from the acceptance protocol")
    method = manifest["selected_candidate"]
    batch = {"batch_id": protocol["batch_id"], "period": protocol["period"], "as_of": cutoff,
             "previous_as_of": cutoff - timedelta(seconds=1)}
    imported, snapshot, scores, primary = _scenario(primary_dir, frozen, batch, protocol, method)
    _, alternate, _, sensitivity = _scenario(alternative_dir, frozen, batch, protocol, method)

    before = _import(primary_dir, {**batch, "as_of": cutoff - timedelta(seconds=1),
                                   "previous_as_of": cutoff - timedelta(seconds=2)})
    after = _import(primary_dir, {**batch, "as_of": cutoff + timedelta(seconds=1), "previous_as_of": cutoff})
    if before["scoring_objects"] or after["scoring_objects"]:
        raise ValueError("availability boundary leaked or a prior journal was queued again")

    files = {f"{name}.csv": {"path": str((primary_dir / f"{name}.csv").relative_to(ROOT)),
                              "sha256": row.get("sha256"), "state": row["state"]}
             for name, row in imported["quality_report"]["sources"].items()}
    kwargs = {"sample_size": protocol["audit_sample_size"], "sample_seed": protocol["audit_seed"],
              "input_data_kind": "business"}
    encoded = manifest["trained_models"][method]["encoded_features"]
    queue = build_review_queue(snapshot, scores, method, encoded, files, **kwargs)
    repeated = build_review_queue(snapshot, scores, method, encoded, files, **kwargs)
    if queue != repeated:
        raise ValueError("queue changed on repeated generation")
    items = queue_items(queue)
    if queue["effective_budget"] != protocol["review_budget"] or queue["spot_check_design"]["selected"] != kwargs["sample_size"]:
        raise ValueError("effective budget or spot-check size differs from protocol")
    traced = {(row["journal_id"], row["line_no"]): row["workbook_row"] for row in trace if row["kept_for_scoring"]}
    evidence_rows = []
    for item in items.values():
        for key in item["source_keys"]["journal_lines.csv"]:
            evidence_rows.append({"work_item_id": item["work_item_id"], "journal_id": key[-2], "line_no": key[-1],
                                  "workbook_row": traced[(key[-2], key[-1])]})

    empty_records = normalize_feedback(queue, [])
    replay = replay_feedback(queue, empty_records, [cutoff])
    if replay["latest_label_snapshot"]["label_quality_report"]["decided_labels"] != 0:
        raise ValueError("unreviewed real journals unexpectedly gained labels")
    audit_only = _probe(source, protocol, primary, sensitivity)
    selected = {key for key, row in primary.items() if row["selected"]}
    selected_alt = {key for key, row in sensitivity.items() if row["selected"]}
    by_feature = dict(Counter(name for row in snapshot["features"] for name, value in row["values"].items()
                              if value is None))
    feedback_template = [{"queue_id": queue["queue_id"], "work_item_id": item["work_item_id"],
                          **dict(zip(JOURNAL_KEY, item["journal_key"], strict=True))} for item in items.values()]
    report = {
        "protocol": protocol, "model_training_data_kind": manifest["protocol"]["data_kind"], "model_method": method,
        "production_ready": False, "technical_dry_run_passed": True, "queue_id": queue["queue_id"],
        "source_workbook": str(workbook.relative_to(ROOT)), "actual_batch": queue["batch"],
        "source_quality": {"journals": len(source), "workbook_lines": len(trace), "normalized_lines": len(lines),
                           "zero_amount_lines_removed": len(trace) - len(lines),
                           "balanced_journals": len(headers), "canonical_issue_counts": imported["quality_report"]["issue_counts"],
                           "feature_missing_counts": by_feature},
        "visibility_boundary": {"before_receipt": len(before["scoring_objects"]), "at_receipt": len(primary),
                                "after_advancing_previous_cutoff": len(after["scoring_objects"])},
        "workflow": {"model_queue": queue["effective_budget"], "spot_checks": queue["spot_check_design"]["selected"],
                     "traced_source_lines": len(evidence_rows), "queue_reproducible": True,
                     "empty_feedback_accepted": True},
        "source_sensitivity": {"primary_top50": len(selected), "alternative_top50": len(selected_alt),
                               "overlap": len(selected & selected_alt), "replacement_count": len(selected - selected_alt),
                               "alternative_period_end_manual": sum(row["values"]["period_end_manual"]
                                                                    for row in alternate["features"])},
        "correction_probes": audit_only,
        "audit_refs_present_in_export": [key for key in protocol["audit_original_references"] if key in source],
        "business_evaluation": {"decided_reviews": 0, "precision_at_50": None, "recall": None,
                                "high_impact_misses": None, "review_time_seconds": None},
    }
    return {
        "acceptance.json": _json(report), "queue.json": _json(queue),
        "source_trace.csv": _csv((*JOURNAL_KEY, "line_no", "workbook_row", "kept_for_scoring", "debit", "credit"), trace),
        "queue_workbook_rows.csv": _csv(("work_item_id", "journal_id", "line_no", "workbook_row"), evidence_rows),
        "review_template.csv": _csv(FEEDBACK_COLUMNS, feedback_template),
    }, report


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--workbook", default=WORKBOOK)
    parser.add_argument("--protocol", default=PROTOCOL)
    parser.add_argument("--delivery", default=DELIVERY)
    parser.add_argument("--frozen", default=FROZEN)
    parser.add_argument("--output", default=OUTPUT)
    args = parser.parse_args()
    try:
        workbook = resolve_project_path(ROOT, args.workbook, "workbook")
        protocol = _read_json(resolve_project_path(ROOT, args.protocol, "protocol"))
        delivery = resolve_project_path(ROOT, args.delivery, "delivery")
        frozen = resolve_project_path(ROOT, args.frozen, "frozen")
        output = resolve_project_path(ROOT, args.output, "output")
        files, report = run(workbook, protocol, delivery, frozen)
        _write_bundle(output, files)
    except ModuleNotFoundError as exc:
        parser.error(f"{exc}. Run with uv run --frozen --extra journal-models --with openpyxl==3.1.5.")
    except (ValueError, TypeError, DecimalException, KeyError, OverflowError, OSError) as exc:
        parser.error(str(exc))
    print(_json({"output": args.output, "technical_dry_run_passed": report["technical_dry_run_passed"],
                 "production_ready": report["production_ready"], "source_quality": report["source_quality"],
                 "source_sensitivity": report["source_sensitivity"]}), end="")


if __name__ == "__main__":
    main()
