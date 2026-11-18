"""Inspect a configured S3 import and its quality report."""

import argparse
from datetime import date, datetime
import json
from pathlib import Path
import sys

from metricpilot_v2.adapters import csv_series, retail
from metricpilot_v2.config import load_config
from metricpilot_v2.contracts import InputType, to_dict
from metricpilot_v2.errors import ContractError
from metricpilot_v2.quality import QualityReport


def print_quality_notice(report: QualityReport) -> None:
    statuses = (("invalid", "无效"), ("missing", "缺失"), ("partial", "未到齐"))
    counts = [f"{label} {report.quality_counts[key]} 条"
              for key, label in statuses if report.quality_counts.get(key)]
    if not counts and not report.issue_counts:
        return
    details = "、".join(f"{code} {count}" for code, count in report.issue_counts.items())
    summary = "、".join(counts) if counts else "有数据审计记录"
    print(f"[S3 导入检查] {report.dataset_id} 有{summary}" if counts
          else f"[S3 导入检查] {report.dataset_id} {summary}", file=sys.stderr)
    if details:
        print(f"  检查项 {details}", file=sys.stderr)
    first_error = next((issue for issue in report.issue_examples if issue.code.startswith("INVALID_")), None)
    if first_error is not None:
        location = f"CSV 第 {first_error.line} 行，" if first_error.line is not None else ""
        print(f"  其中一项在 {location}{first_error.key}，{first_error.detail}", file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("configs/datasets/csv_wide_demo.yml"))
    parser.add_argument("--as-of", type=datetime.fromisoformat, default="2026-01-09T00:00:00+00:00")
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--all-observations", action="store_true", help="include every normalized observation")
    args = parser.parse_args()
    try:
        config = load_config(args.config)
        adapter = retail if config.dataset.input_type is InputType.RETAIL_TRANSACTIONS else csv_series
        result = adapter.load_observations(config, args.as_of, start=args.start, end=args.end)
    except ContractError as exc:
        parser.exit(2, f"{exc}\n")
    print_quality_notice(result.quality_report)
    records = result.observations
    payload = {
        "quality_report": to_dict(result.quality_report),
        "config_version": config.config_version,
        "observations": to_dict(records if args.all_observations else records[:12]),
        "sample_truncated": not args.all_observations and len(records) > 12,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
