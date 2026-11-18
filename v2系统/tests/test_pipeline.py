from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from metricpilot_v2 import artifacts
from metricpilot_v2.adapters.csv_series import load_replay
from metricpilot_v2.calibration import CalibrationSpec
from metricpilot_v2.config import BaselineSpec, load_config
from metricpilot_v2.contracts import QualityStatus
from metricpilot_v2.pipeline import ReplayPlan, replay, run, source_digest
from metricpilot_v2.policies import AlertPolicy


ROOT = Path(__file__).resolve().parents[1]
HEADER = "dataset_id,entity_id,metric_id,timestamp,available_at,value,quality,numerator,denominator,revision\n"


@pytest.fixture
def configured_series(tmp_path):
    config = load_config(ROOT / "configs/demo.yml")
    dataset = replace(config.dataset, source="series.csv", entities=("market_a",),
                      field_mapping={**config.dataset.field_mapping, "revision_id": "revision"})
    return replace(config, dataset=dataset, metrics=(config.metrics[0],), baseline=BaselineSpec(14, 1),
                   root=tmp_path, output_directory="outputs")


def write_series(config, rows):
    config.input_path.write_text(HEADER + "".join(
        f"demo,market_a,sales,{day},{known}T00:00:00Z,{value},observed,,,{revision}\n"
        for day, known, value, revision in rows
    ))


def test_run_writes_typed_artifacts_and_marks_missing_labels(configured_series):
    config = configured_series
    write_series(config, [("2026-01-05", "2026-01-06", 100, "r1"),
                          ("2026-01-12", "2026-01-13", 130, "r1")])
    plan = ReplayPlan(datetime(2026, 1, 13, tzinfo=UTC))
    result = run(config, plan=plan, policy=AlertPolicy())
    dataset = pq.read_table(result.output_path / "scores.parquet").to_pylist()
    row = next(item for item in dataset if item["business_date"] == date(2026, 1, 12))
    assert row["baseline"] == 100 and row["actual"] == 130
    assert row["candidate"] is None and row["calibration_version"] == "uncalibrated"
    assert row["reference_timestamps"] == [datetime(2026, 1, 5, tzinfo=UTC)]
    assert '"reason": "no_labels"' in (result.output_path / "evaluation.json").read_text()
    assert not (result.output_path / "incidents.jsonl").read_text()
    assert result.manifest["source_sha256"] == source_digest(config.input_path)
    for name in ("manifest.json", "quality_report.json", "scores.parquet", "incidents.jsonl",
                 "explanations.jsonl", "evaluation.json", "summary.md"):
        assert (result.output_path / name).is_file()


def test_historical_revisions_and_late_arrivals_keep_earlier_replay_values(configured_series):
    config = configured_series
    write_series(config, [("2026-01-05", "2026-01-06", 100, "v1"),
                          ("2026-01-05", "2026-01-15", 150, "v2"),
                          ("2026-01-12", "2026-01-13", 120, "v1"),
                          ("2026-01-19", "2026-01-20", 130, "v1"),
                          ("2026-01-20", "2026-01-22", 200, "v1")])
    early = datetime(2026, 1, 13, tzinfo=UTC)
    late = datetime(2026, 1, 22, tzinfo=UTC)
    snapshot, stream = load_replay(config, late)
    assert next(row.value for row in snapshot.observations if row.timestamp.day == 5) == 150
    earlier = replay(config, stream, plan=ReplayPlan(early), policy=AlertPolicy(), data_version="fixed")
    complete = replay(config, stream, plan=ReplayPlan(late), policy=AlertPolicy(), data_version="fixed")
    assert earlier.scores == tuple(row for row in complete.scores if row.result.scored_at <= early)
    assert next(row.result.baseline for row in complete.scores if row.evidence.business_date.day == 12) == 100
    assert next(row.result.baseline for row in complete.scores if row.evidence.business_date.day == 19) == 135
    arrivals = [row for row in complete.scores if row.evidence.business_date.day == 20]
    assert [row.result.observation.quality for row in arrivals] == [QualityStatus.MISSING, QualityStatus.OBSERVED]


def test_calibration_and_alert_flow_uses_only_explicit_prefix(configured_series):
    config = configured_series
    start = date(2026, 1, 1)
    dates = [start + timedelta(days=i) for i in range(43)]
    write_series(config, [(day, day + timedelta(days=1), 170 if i in (39, 40) else 100, "r1")
                          for i, day in enumerate(dates)])
    plan = ReplayPlan(datetime(2026, 2, 13, tzinfo=UTC), fit_start=start,
                      calibration_start=dates[14], calibration_end=dates[28],
                      evaluation_start=dates[35], evaluation_end=dates[-1])
    result = run(config, plan=plan, policy=AlertPolicy(), calibration_spec=CalibrationSpec(min_scores=10))
    report = (result.output_path / "explanations.jsonl").read_text()
    import json
    explanations = [json.loads(line) for line in report.splitlines()]
    assert len(explanations) == 1
    assert explanations[0]["explanation"]["actual"] == 170
    assert explanations[0]["explanation"]["baseline"] == 100
    assert explanations[0]["explanation"]["limitations"] == ["dimension_data_unavailable"]
    model = json.loads((result.output_path / "calibration.json").read_text())
    assert model["entries"][0]["sample_count"] == 14
    assert model["entries"][0]["threshold"] == 0


def test_failed_export_does_not_publish_an_incomplete_run(configured_series, monkeypatch):
    config = configured_series
    write_series(config, [("2026-01-05", "2026-01-06", 100, "r1")])

    def failed(*args):
        raise OSError("write failed")

    monkeypatch.setattr(artifacts, "write_scores", failed)
    with pytest.raises(OSError, match="write failed"):
        run(config, plan=ReplayPlan(datetime(2026, 1, 6, tzinfo=UTC)), policy=AlertPolicy())
    assert not list(config.output_path.iterdir())
