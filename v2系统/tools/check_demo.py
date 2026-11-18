"""Inspect the four-row S1 fixture. This is not the production CSV adapter."""

import argparse
import csv
from datetime import datetime
import json
from pathlib import Path
import sys

from metricpilot_v2.config import EngineConfig, load_config, project_root
from metricpilot_v2.contracts import Observation, to_dict, validate_metric_value, validate_observation_batch
from metricpilot_v2.errors import ContractError, ErrorCode


def read_fixture(config: EngineConfig) -> tuple[Observation, ...]:
    if config.dataset.input_type != "aggregated_csv" or config.dataset.availability != "recorded":
        raise ContractError(ErrorCode.INVALID_CONFIG, "fixture", "S1 checker handles recorded-time aggregate fixtures only; adapters come in S3")
    mapping = config.dataset.field_mapping
    metrics = {metric.metric_id: metric for metric in config.metrics}
    observations = []
    with config.input_path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        for line, row in enumerate(reader, 2):
            try:
                def column(logical):
                    return row[mapping[logical]]

                def number(value):
                    return float(value) if value.strip() else None

                metric_id = column("metric_id")
                if metric_id not in metrics:
                    raise ContractError(ErrorCode.INVALID_OBSERVATION, f"line {line}", "unknown metric_id")
                metric = metrics[metric_id]
                observation = Observation(
                    dataset_id=column("dataset_id"), entity_id=column("entity_id"), metric_id=metric_id,
                    timestamp=datetime.fromisoformat(column("timestamp")),
                    available_at=datetime.fromisoformat(column("available_at")),
                    value=number(column("value")), quality=column("quality"),
                    numerator=number(column(metric.numerator)) if metric.numerator else None,
                    denominator=number(column(metric.denominator)) if metric.denominator else None,
                )
                if observation.dataset_id != config.dataset.dataset_id or observation.entity_id not in config.dataset.entities:
                    raise ContractError(ErrorCode.INVALID_OBSERVATION, f"line {line}", "dataset/entity not declared by the config")
                validate_metric_value(observation, metric)
                observations.append(observation)
            except ContractError:
                raise
            except (KeyError, TypeError, ValueError) as exc:
                raise ContractError(ErrorCode.INVALID_OBSERVATION, f"line {line}", f"cannot parse fixture: {exc}") from exc
    return validate_observation_batch(observations)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=str(project_root() / "configs/demo.yml"))
    args = parser.parse_args()
    try:
        config = load_config(args.config)
        observations = read_fixture(config)
        print(json.dumps({
            "stage": "S1_contract_validation_only", "config_version": config.config_version,
            "dataset_id": config.dataset.dataset_id, "entities": list(config.dataset.entities),
            "metrics": [to_dict(metric) for metric in config.metrics],
            "observation_count": len(observations), "observations": to_dict(observations),
        }, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    except (ContractError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
