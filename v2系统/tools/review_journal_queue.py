"""Export a frozen-model review queue and incorporate timestamped review feedback."""

from argparse import ArgumentParser
import csv
from datetime import datetime, timedelta
from decimal import Decimal, DecimalException
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from compare_journal_models import _json, _read_json, _score
from metricpilot_v2.adapters.journal_batch import accounting_period, aware_time, load_journal_batch
from metricpilot_v2.config import resolve_project_path
from metricpilot_v2.contracts import JOURNAL_KEY, JOURNAL_REVIEW_TARGETS
from metricpilot_v2.journal_features import build_journal_features
from metricpilot_v2.journal_review_queue import (
    FEEDBACK_COLUMNS, REVIEW_COLUMNS, SAMPLE_LANE, build_review_queue, normalize_feedback, queue_items,
    replay_feedback,
)


ROOT = Path(__file__).resolve().parents[1]
FROZEN = "reports/risk_next/05_dfki_frozen"


def _rows(path, required):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        fields = reader.fieldnames
        if fields is None or len(set(fields)) != len(fields) or not set(required).issubset(fields):
            raise ValueError(f"missing or repeated CSV columns: {path}")
        for row in reader:
            if None in row or any(row[name] is None for name in fields):
                raise ValueError(f"malformed CSV line {reader.line_num}: {path}")
            yield row


def _csv_value(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, tuple):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return value


def _csv(columns, rows):
    stream = StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(columns)
    writer.writerows([_csv_value(row.get(name)) for name in columns] for row in rows)
    return stream.getvalue()


def _write_file(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as temporary:
        pending = Path(temporary) / "result"
        pending.write_text(body, encoding="utf-8")
        try:
            path.hardlink_to(pending)
        except FileExistsError:
            if not path.is_file() or path.read_bytes() != pending.read_bytes():
                raise ValueError(f"existing file differs: {path}") from None


def _write_bundle(path, files):
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as temporary:
        pending = Path(temporary) / "writeback"
        pending.mkdir()
        for name, body in files.items():
            (pending / name).write_text(body, encoding="utf-8")
        if not path.exists():
            try:
                pending.rename(path)
                return
            except OSError:
                if not path.is_dir():
                    raise
        for item in pending.iterdir():
            target = path / item.name
            if not target.is_file() or target.read_bytes() != item.read_bytes():
                raise ValueError(f"existing writeback differs: {path}")


def _build(args):
    import joblib
    from metricpilot_v2 import journal_models as models

    source = resolve_project_path(ROOT, args.input, "input")
    frozen = resolve_project_path(ROOT, args.frozen, "frozen")
    manifest = _read_json(frozen / "frozen.json")
    selected = manifest["selected_candidate"]
    imported = load_journal_batch(source, batch_id=args.batch_id, period=args.period, as_of=args.as_of,
                                  previous_as_of=args.previous_as_of, for_features=True)
    quality = imported["quality_report"]
    if quality["import_status"] != "accepted":
        raise ValueError(f"rejected scoring delivery: {quality['issue_examples']}")
    snapshot = build_journal_features(imported)
    scored = _score(frozen, snapshot, selected, models, joblib)
    if scored["model_version"] != manifest["model_version"]:
        raise ValueError("frozen model changed during queue generation")
    sources = {f"{name}.csv": {"path": str((source / f"{name}.csv").relative_to(ROOT)), "sha256": row.get("sha256"),
                               "state": row["state"]} for name, row in quality["sources"].items()}
    queue = build_review_queue(snapshot, scored, selected, manifest["trained_models"][selected]["encoded_features"],
                               sources, sample_size=args.audit_sample_size, sample_seed=args.audit_seed,
                               input_data_kind=args.input_data_kind)
    _write_file(resolve_project_path(ROOT, args.output, "output"), _json(queue))
    return {"queue_id": queue["queue_id"], "candidates": queue["candidates"], "model_queue": queue["effective_budget"],
            "spot_check": queue["spot_check_design"]["selected"], "output": args.output}


def _demo_feedback(queue, truth_path):
    items = queue_items(queue)
    if queue["data_kind"] != "synthetic":
        raise ValueError("demo-feedback requires a synthetic queue")
    wanted = {tuple(item["journal_key"]) for item in items.values()}
    truth = {}
    required = (*JOURNAL_KEY, "review_status", "label_available_at", "evidence_ref", "finding_code")
    for row in _rows(truth_path, required):
        key = tuple(row[name] for name in JOURNAL_KEY)
        if key in wanted and JOURNAL_REVIEW_TARGETS[row["review_status"]] is not None:
            if key in truth:
                raise ValueError(f"demo expects one synthetic final label per work item: {key}")
            truth[key] = row
    if wanted != truth.keys():
        raise ValueError("demo truth is missing one or more selected work items")

    start = aware_time(queue["batch"]["as_of"]) + timedelta(days=1)
    feedback = []
    for index, item in enumerate(items.values()):
        key = tuple(item["journal_key"])
        outcome = truth[key]
        reviewed = start + timedelta(minutes=8 + (index * 7) % 13)
        confirmed = max(reviewed + timedelta(hours=2), aware_time(outcome["label_available_at"]))
        base = {**dict(zip(JOURNAL_KEY, key, strict=True)), "queue_id": queue["queue_id"],
                "work_item_id": item["work_item_id"], "review_started_at": start, "reviewed_at": reviewed,
                "reviewer_id": "DEMO-SPOT-CHECK" if item["review_lane"] == SAMPLE_LANE else "DEMO-QUEUE-REVIEWER",
                "evidence_ref": f"SIMULATED/{outcome['evidence_ref']}"}
        feedback.append({**base, "review_id": "DEMO-PENDING", "review_status": "pending",
                         "label_available_at": reviewed + timedelta(minutes=1)})
        feedback.append({**base, "review_id": "DEMO-FINAL", "review_status": outcome["review_status"],
                         "confirmed_at": confirmed, "label_available_at": confirmed + timedelta(minutes=5),
                         "finding_code": outcome["finding_code"], "impact_amount": outcome.get("impact_amount"),
                         "impact_currency": outcome.get("impact_currency")})
        start += timedelta(minutes=30)
    return feedback


def _writeback(args, queue):
    feedback = [row for source in args.feedback for row in _rows(resolve_project_path(ROOT, source, "feedback"), FEEDBACK_COLUMNS)]
    records = normalize_feedback(queue, feedback)
    report = replay_feedback(queue, records, args.labels_as_of)
    output = resolve_project_path(ROOT, args.output, "output")
    _write_bundle(output, {"feedback.csv": _csv(FEEDBACK_COLUMNS, records), "reviews.csv": _csv(REVIEW_COLUMNS, records),
                           "review_report.json": _json(report)})
    return {"queue_id": queue["queue_id"], "accepted_review_events": len(records), "snapshot_count": len(report["timeline"]),
            "latest_lanes": report["timeline"][-1]["lanes"], "output": args.output}


def main():
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="score an unlabeled batch and freeze the queue as JSON")
    build.add_argument("--input", required=True)
    build.add_argument("--frozen", default=FROZEN)
    build.add_argument("--batch-id", required=True)
    build.add_argument("--period", type=accounting_period, required=True)
    build.add_argument("--as-of", type=aware_time, required=True)
    build.add_argument("--previous-as-of", type=aware_time)
    build.add_argument("--audit-sample-size", type=int, default=0)
    build.add_argument("--audit-seed", type=int, default=7)
    build.add_argument("--input-data-kind", choices=("business", "synthetic"),
                       help="record the input data origin independently of the training data")
    build.add_argument("--output", required=True)
    demo = commands.add_parser("demo-feedback", help="simulate pending and final reviewer events on a synthetic queue")
    demo.add_argument("--queue", required=True)
    demo.add_argument("--truth", required=True)
    demo.add_argument("--output", required=True)
    writeback = commands.add_parser("writeback", help="validate and archive feedback, then replay the label snapshots")
    writeback.add_argument("--queue", required=True)
    writeback.add_argument("--feedback", action="append", required=True)
    writeback.add_argument("--labels-as-of", type=aware_time, action="append", required=True)
    writeback.add_argument("--output", required=True)
    args = parser.parse_args()
    try:
        if args.command == "build":
            result = _build(args)
        else:
            queue = _read_json(resolve_project_path(ROOT, args.queue, "queue"))
            if args.command == "demo-feedback":
                events = _demo_feedback(queue, resolve_project_path(ROOT, args.truth, "truth"))
                output = resolve_project_path(ROOT, args.output, "output")
                _write_file(output, _csv(FEEDBACK_COLUMNS, events))
                result = {"queue_id": queue["queue_id"], "simulated_events": len(events), "output": args.output}
            else:
                result = _writeback(args, queue)
    except ModuleNotFoundError as exc:
        parser.error(f"{exc}. Run with uv run --frozen --extra journal-models from the v2 project.")
    except (ValueError, KeyError, TypeError, DecimalException, csv.Error, OSError, OverflowError) as exc:
        parser.error(str(exc))
    print(_json(result), end="")


if __name__ == "__main__":
    main()
