"""Command line interface for v2 replay."""

import argparse
from dataclasses import replace
from datetime import UTC, date, datetime
import json
from pathlib import Path

from .config import load_config
from .errors import ContractError
from .pipeline import ReplayPlan, registered_plan, run
from .policies import load_alert_policy


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="metricpilot_v2", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    replay = commands.add_parser("run", help="adapt, replay, explain and export one source")
    replay.add_argument("--config", type=Path, required=True)
    replay.add_argument("--policy", type=Path, help="defaults to configs/s5_alerts.yml under the project")
    replay.add_argument("--split", choices=("development", "confirmation", "retrospective_comparison"))
    replay.add_argument("--as-of", type=datetime.fromisoformat, help="ISO timestamp with a timezone")
    replay.add_argument("--fit-start", type=date.fromisoformat)
    replay.add_argument("--calibration-start", type=date.fromisoformat)
    replay.add_argument("--calibration-end", type=date.fromisoformat, help="exclusive business date")
    replay.add_argument("--start", type=date.fromisoformat, help="first evaluated business date")
    replay.add_argument("--end", type=date.fromisoformat, help="last evaluated business date, inclusive")
    replay.add_argument("--retail-dimension", choices=("product", "country"))
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        policy = load_alert_policy(args.policy or config.root / "configs/s5_alerts.yml", root=config.root)
        if args.split:
            if any((args.fit_start, args.calibration_start, args.calibration_end, args.start, args.end)):
                replay.error("--split supplies its own business date intervals")
            plan = registered_plan(config.root, config.dataset.dataset_id, args.split)
            if args.as_of is not None:
                plan = replace(plan, as_of=args.as_of)
        else:
            plan = ReplayPlan(args.as_of or datetime.now(UTC), args.fit_start,
                              args.calibration_start, args.calibration_end, args.start, args.end)
        dimension = None
        if args.retail_dimension == "product":
            dimension = ("product", "StockCode")
        elif args.retail_dimension == "country":
            dimension = ("country", config.dataset.field_mapping.get("country", "Country"))
        result = run(config, plan=plan, policy=policy, retail_dimension=dimension)
    except (ContractError, OSError, ValueError) as exc:
        parser.exit(2, f"Run failed: {exc}\n")
    print(json.dumps({"run_id": result.manifest["run_id"], "output_path": str(result.output_path)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
