from dataclasses import replace
from datetime import UTC, datetime
import json
from pathlib import Path
import subprocess
import sys

from metricpilot_v2.config import load_config
from metricpilot_v2.pipeline import ReplayPlan, run
from metricpilot_v2.policies import AlertPolicy


ROOT = Path(__file__).resolve().parents[1]


def test_same_frozen_inputs_have_identical_business_hashes(tmp_path):
    base = load_config(ROOT / "configs/demo.yml")
    source = tmp_path / "input.csv"
    source.write_bytes(base.input_path.read_bytes())
    config = replace(base, dataset=replace(base.dataset, source=source.name), root=tmp_path)
    plan = ReplayPlan(datetime(2026, 1, 6, tzinfo=UTC))
    a = run(config, plan=plan, policy=AlertPolicy())
    b = run(config, plan=plan, policy=AlertPolicy())
    assert a.output_path != b.output_path
    assert a.manifest["business_artifacts"] == b.manifest["business_artifacts"]


def test_cli_runs_from_other_directory_and_failure_has_no_path(tmp_path):
    args = [sys.executable, "-m", "metricpilot_v2", "run", "--config", str(ROOT / "configs/demo.yml")]
    valid = subprocess.run([*args, "--as-of", "2026-01-06T00:00:00Z"], cwd=tmp_path,
                           capture_output=True, text=True, check=True)
    path = Path(json.loads(valid.stdout)["output_path"])
    assert path.is_relative_to(ROOT / "reports") and (path / "manifest.json").is_file()
    failure = subprocess.run([*args, "--as-of", "2026-01-06T00:00:00"], cwd=tmp_path,
                             capture_output=True, text=True)
    assert failure.returncode == 2 and "INVALID_TIME" in failure.stderr and not failure.stdout
