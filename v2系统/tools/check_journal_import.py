"""Emit a monthly close journal import, feature snapshot or label report as JSON."""

import argparse
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
from shlex import join
import sys


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _json_value(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError(f"cannot serialize {type(value).__name__}")


def main() -> int:
    try:
        from metricpilot_v2.adapters.journal_batch import accounting_period, aware_time, load_journal_batch
        from metricpilot_v2.journal_features import build_journal_features
        from metricpilot_v2.journal_labels import build_journal_labels
    except ModuleNotFoundError as exc:
        if exc.name != "metricpilot_v2":
            raise
        command = join(["uv", "run", "--frozen", "--directory", str(PROJECT_ROOT), "python",
                        "tools/check_journal_import.py", *(sys.argv[1:] or ["--help"])])
        print(f"当前 Python 环境缺少 metricpilot_v2。请运行以下命令使用 v2 项目环境。\n{command}", file=sys.stderr)
        return 2

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("tests/fixtures/risk_next"))
    parser.add_argument("--batch-id", required=True)
    parser.add_argument("--period", type=accounting_period, required=True)
    parser.add_argument("--as-of", type=aware_time, required=True)
    parser.add_argument("--previous-as-of", type=aware_time)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--labels-as-of", type=aware_time,
                      help="emit cutoff-visible labels for the scoring cohort at --as-of")
    mode.add_argument("--features", action="store_true", help="emit journal features visible at --as-of")
    args = parser.parse_args()
    try:
        result = load_journal_batch(PROJECT_ROOT / args.input, batch_id=args.batch_id, period=args.period,
                                    as_of=args.as_of, previous_as_of=args.previous_as_of,
                                    for_features=args.features)
        rejected = result["quality_report"]["import_status"] == "rejected"
        if args.labels_as_of is not None and not rejected:
            result = build_journal_labels(result, labels_as_of=args.labels_as_of)
        if args.features and not rejected:
            result = build_journal_features(result)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2, default=_json_value))
    return 2 if rejected else 0


if __name__ == "__main__":
    raise SystemExit(main())
