"""Deterministic business artifacts and atomic run publication."""

from datetime import UTC, datetime
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
from time import perf_counter
from uuid import uuid4

import pyarrow as pa
import pyarrow.parquet as pq

from .contracts import to_dict
from .detectors.seasonal_mad import METHOD_VERSION
from .errors import ContractError, ErrorCode
from .incidents import evidence_id
from .pipeline import RunResult, source_digest


TIMESTAMP = pa.timestamp("us", tz="UTC")
SCORE_SCHEMA = pa.schema([
    ("dataset_id", pa.string()), ("entity_id", pa.string()), ("metric_id", pa.string()),
    ("business_date", pa.date32()), ("timestamp", TIMESTAMP), ("available_at", TIMESTAMP),
    ("scored_at", TIMESTAMP), ("revision_id", pa.string()), ("evidence_id", pa.string()),
    ("quality", pa.string()), ("quality_reason", pa.string()), ("actual", pa.float64()),
    ("numerator", pa.float64()), ("denominator", pa.float64()), ("valid", pa.bool_()),
    ("score", pa.float64()), ("baseline", pa.float64()), ("scale", pa.float64()),
    ("native_direction", pa.string()), ("score_reason", pa.string()), ("threshold", pa.float64()),
    ("candidate", pa.bool_()), ("calibration_reason", pa.string()),
    ("sample_count", pa.int32()), ("window_start", pa.date32()), ("oldest_day", pa.date32()),
    ("newest_day", pa.date32()), ("history_span_days", pa.int32()), ("raw_mad", pa.float64()),
    ("signed_delta", pa.float64()), ("relative_delta", pa.float64()),
    ("numerator_reference", pa.float64()), ("denominator_reference", pa.float64()),
    ("reference_timestamps", pa.list_(TIMESTAMP)), ("reference_visible_at", pa.list_(TIMESTAMP)),
    ("reference_revision_ids", pa.list_(pa.string())), ("data_version", pa.string()),
    ("config_version", pa.string()), ("detector_version", pa.string()), ("calibration_version", pa.string()),
    ("history_update", pa.string()), ("monitor_direction", pa.string()),
])


def _score_row(item):
    score, evidence = item.result, item.evidence
    row = score.observation
    return {
        "dataset_id": row.dataset_id, "entity_id": row.entity_id, "metric_id": row.metric_id,
        "business_date": evidence.business_date, "timestamp": row.timestamp, "available_at": row.available_at,
        "scored_at": score.scored_at, "revision_id": row.revision_id, "evidence_id": evidence_id(item),
        "quality": row.quality, "quality_reason": row.reason, "actual": row.value,
        "numerator": row.numerator, "denominator": row.denominator, "valid": score.valid,
        "score": score.score, "baseline": score.baseline, "scale": score.scale,
        "native_direction": score.direction, "score_reason": score.reason, "threshold": item.threshold,
        "candidate": item.candidate, "calibration_reason": item.calibration_reason,
        "sample_count": evidence.sample_count, "window_start": evidence.window_start,
        "oldest_day": evidence.oldest_day, "newest_day": evidence.newest_day, "history_span_days": evidence.history_span_days,
        "raw_mad": evidence.raw_mad, "signed_delta": evidence.signed_delta, "relative_delta": evidence.relative_delta,
        "numerator_reference": evidence.numerator_reference, "denominator_reference": evidence.denominator_reference,
        "reference_timestamps": [sample.timestamp for sample in evidence.reference_observations],
        "reference_visible_at": list(evidence.reference_visible_at),
        "reference_revision_ids": [sample.revision_id for sample in evidence.reference_observations],
        "data_version": score.versions.data, "config_version": score.versions.config,
        "detector_version": score.versions.detector, "calibration_version": score.versions.calibration,
        "history_update": item.history_update, "monitor_direction": item.monitor_direction,
    }


def write_scores(path: Path, scores) -> None:
    with pq.ParquetWriter(path, SCORE_SCHEMA, compression="zstd") as writer:
        for position in range(0, len(scores), 8192):
            batch = [_score_row(item) for item in scores[position:position + 8192]]
            writer.write_table(pa.Table.from_pylist(batch, schema=SCORE_SCHEMA))


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(to_dict(value), ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n",
                    encoding="utf-8")


def _jsonl(path: Path, values) -> None:
    with path.open("w", encoding="utf-8") as stream:
        for value in values:
            stream.write(json.dumps(to_dict(value), ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n")


def code_state(root: Path) -> dict:
    package = Path(__file__).resolve().parent
    digest = sha256()
    for file in sorted(package.rglob("*.py")):
        digest.update(file.relative_to(package).as_posix().encode())
        digest.update(source_digest(file).encode())
    return {
        "package_source_sha256": digest.hexdigest(),
        "git_head": _git(root, "rev-parse", "HEAD"),
        "project_has_uncommitted_changes": bool(_git(root, "status", "--porcelain", "--", ".")),
    }


def _git(root, *args):
    try:
        return subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.DEVNULL,
                                       text=True, timeout=5).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def environment() -> dict:
    return {
        "python": platform.python_version(), "platform": platform.platform(),
        "machine": platform.machine(), "processor": platform.processor(),
        "packages": {name: version(name) for name in ("metricpilot-v2", "PyYAML", "pyarrow")},
    }


def _write_business(path, quality, result, evaluation, explanations):
    write_json(path / "quality_report.json", quality)
    write_scores(path / "scores.parquet", result.scores)
    reports = {item.incident_id: item for item in result.events.notifications}
    _jsonl(path / "incidents.jsonl",
           ({"incident": item, "first_report": reports.get(item.incident_id)} for item in result.events.incidents))
    _jsonl(path / "transitions.jsonl", result.events.transitions)
    _jsonl(path / "explanations.jsonl", explanations)
    write_json(path / "evaluation.json", evaluation)
    write_json(path / "calibration.json", result.calibration)
    counts = evaluation["coverage"]["counts"]
    status = evaluation["event_metrics"].status
    reason = evaluation["event_metrics"].reason
    status_text = f"{status} ({reason})" if reason else status
    quality_text = ", ".join(f"{key}={value}" for key, value in sorted(quality.quality_counts.items())) or "none"
    summary = (
        f"# {quality.dataset_id} replay\n\n"
        f"Evaluated series-days: {counts.get('points', 0)}\n\n"
        f"Scored: {counts.get('scored', 0)}. Classified: {counts.get('classified', 0)}. "
        f"First reports: {len(result.events.notifications)}.\n\n"
        f"Event evaluation: {status_text}.\n\n"
        f"Input quality counts: {quality_text}.\n"
    )
    (path / "summary.md").write_text(summary, encoding="utf-8")


def publish(config, plan, policy, data_version, quality, result, evaluation, explanations, *,
            elapsed_since, seed, calibration_spec, retail_dimension) -> RunResult:
    output = config.output_path
    output.mkdir(parents=True, exist_ok=True)
    if output != config.output_path:
        raise ContractError(ErrorCode.PATH_OUTSIDE_PROJECT, config.output_directory, "output path changed")
    run_id = uuid4().hex
    staging = Path(tempfile.mkdtemp(prefix=".run-", dir=output))
    final = output / run_id
    try:
        _write_business(staging, quality, result, evaluation, explanations)
        artifacts = {path.name: {"sha256": source_digest(path), "bytes": path.stat().st_size}
                     for path in sorted(staging.iterdir())}
        manifest = {
            "schema_version": 1, "run_id": run_id, "created_at_utc": datetime.now(UTC).isoformat(),
            "dataset_id": config.dataset.dataset_id, "source_path": config.dataset.source, "source_sha256": data_version,
            "config_sha256": config.config_version, "policy_version": policy.version, "policy": to_dict(policy),
            "plan": to_dict(plan), "seed": seed, "detector_version": METHOD_VERSION,
            "calibration_version": result.calibration.version if result.calibration else None,
            "calibration_spec": to_dict(calibration_spec), "retail_dimension": to_dict(retail_dimension),
            "business_artifacts": artifacts, "code": code_state(config.root), "environment": environment(),
            "runtime_seconds": perf_counter() - elapsed_since,
        }
        write_json(staging / "manifest.json", manifest)
        if output != config.output_path:
            raise ContractError(ErrorCode.PATH_OUTSIDE_PROJECT, config.output_directory, "output path changed")
        staging.rename(final)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return RunResult(final, manifest)
