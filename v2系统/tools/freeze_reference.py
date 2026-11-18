"""Freeze the selected v1 working-tree bytes without importing v1 code.

Uses only the Python standard library. Existing snapshots are never overwritten.
Run with --verify to check the frozen files independently of the live v1 tree.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


SOURCE_FILES = (
    "src/metricpilot/__init__.py", "src/metricpilot/core.py",
    "src/metricpilot/attribution.py", "prepare_data.py", "init_warehouse.py",
    "analyze_daily.py", "analyze_country.py", "analyze_attribution.py",
    "inject_eval.py", "check_env.py", "metrics.yml", "pyproject.toml", "uv.lock",
)
REPORT_FILES = (
    "reports/01_top_anomalies.md", "reports/01_baseline_revenue.svg",
    "reports/01_anomaly_distribution.svg", "reports/02_alerts.csv",
    "reports/02_drift_alerts.csv", "reports/02_monitoring_summary.md",
    "reports/02_daily_digest.md", "reports/02_daily_digest_0920.md",
    "reports/03_attribution_demo.md", "reports/03_injection_eval.md",
)
DATA_FILES = (
    "data/raw/online_retail.csv", "data/raw/online_retail.zip",
    "data/metricpilot.duckdb", "data/metricpilot_eval.duckdb",
)
PROTOCOL_FILES = (
    "configs/s0_protocol.json", "configs/datasets/registry.json",
    "docs/V2_SCOPE.md", "docs/EVALUATION_PROTOCOL.md",
    "docs/S0_COMPARISON.md", "docs/S0_DATA_AUDIT.json",
    "tools/freeze_reference.py", "tests/test_freeze_reference.py",
)
LOCAL_DATA_FILES = ()  # Additional datasets are registered, not imported in S0.


def safe_path(root: Path, relative: str) -> Path:
    """Reject absolute paths, traversal, and symlinks escaping the given root."""
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError("Expected a relative path without traversal: " + relative)
    resolved = (root / candidate).resolve()
    resolved.relative_to(root.resolve())
    return resolved


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def stable_copy(source: Path, target: Path) -> dict:
    before = source.stat()
    target.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as incoming, target.open("xb") as outgoing:
        shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
    checksum = digest(target)
    after = source.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (
        after.st_size, after.st_mtime_ns, after.st_ino
    ) or digest(source) != checksum:
        raise RuntimeError("Source changed while freezing: " + str(source))
    return {
        "size_bytes": after.st_size, "sha256": checksum,
        "source_mtime_ns": after.st_mtime_ns,
    }


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True,
        capture_output=True, text=True,
    ).stdout.strip()


def head_digest(repo: Path, relative: str):
    result = subprocess.run(
        ["git", "-C", str(repo), "show", "HEAD:" + relative],
        capture_output=True,
    )
    return hashlib.sha256(result.stdout).hexdigest() if result.returncode == 0 else None


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def ensure_no_pending_wal(repo: Path, data_files) -> None:
    for relative in data_files:
        if relative.endswith(".duckdb"):
            wal = safe_path(repo, relative + ".wal")
            if wal.exists() and wal.stat().st_size:
                raise RuntimeError("Pending DuckDB WAL; close/checkpoint the writer before freezing: " + relative)


def freeze(
    repo_root: Path, project_root: Path, *, source_files=SOURCE_FILES,
    report_files=REPORT_FILES, data_files=DATA_FILES,
    protocol_files=PROTOCOL_FILES, local_data_files=LOCAL_DATA_FILES,
) -> dict:
    repo, project = repo_root.resolve(), project_root.resolve()
    project.relative_to(repo)
    if project == repo:
        raise ValueError("v2 must have its own project directory")
    reference = safe_path(project, "docs/reference_v1")
    imported = safe_path(project, "data/raw/reference_v1")
    if reference.exists() or imported.exists():
        raise FileExistsError("A frozen reference already exists; use --verify")
    # Fail before copying anything if a required input is missing or escapes scope.
    groups = ((repo, source_files), (repo, report_files), (repo, data_files),
              (project, protocol_files), (project, local_data_files))
    for base, paths in groups:
        for relative in paths:
            if not safe_path(base, relative).is_file():
                raise FileNotFoundError(str(base / relative))
    ensure_no_pending_wal(repo, data_files)
    selected = list(source_files) + list(report_files)
    git_state = {
        "head": git(repo, "rev-parse", "--verify", "HEAD"),
        "branch": git(repo, "rev-parse", "--abbrev-ref", "HEAD"),
        "shallow": git(repo, "rev-parse", "--is-shallow-repository") == "true",
        "selected_worktree_status": git(
            repo, "-c", "core.quotePath=false", "status", "--porcelain=v1",
            "--untracked-files=all", "--", *selected,
        ),
    }
    reference.parent.mkdir(parents=True, exist_ok=True)
    imported.parent.mkdir(parents=True, exist_ok=True)
    ref_stage = Path(tempfile.mkdtemp(prefix=".freeze-", dir=reference.parent))
    data_stage = Path(tempfile.mkdtemp(prefix=".freeze-", dir=imported.parent))
    published_data = False
    try:
        artifacts = []
        for category, base, paths in (
            ("source", repo, source_files), ("reports", repo, report_files),
            ("protocol", project, protocol_files),
        ):
            for relative in paths:
                staged = safe_path(ref_stage, category + "/" + relative)
                item = stable_copy(safe_path(base, relative), staged)
                item.update(category=category, origin_path=relative,
                            origin_scope="v1" if base == repo else "v2",
                            snapshot_path="docs/reference_v1/" + category + "/" + relative)
                if base == repo:
                    original = head_digest(repo, relative)
                    item["git_head_sha256"] = original
                    item["differs_from_head"] = original != item["sha256"]
                artifacts.append(item)
        for relative in data_files:
            # Preserve source-relative directories, even when basenames collide.
            item = stable_copy(safe_path(repo, relative), safe_path(data_stage, relative))
            item.update(category="data", origin_path=relative, origin_scope="v1",
                        snapshot_path="data/raw/reference_v1/" + relative)
            artifacts.append(item)
        for relative in local_data_files:
            path = safe_path(project, relative)
            item = {"category": "data", "origin_scope": "v2", "origin_path": relative,
                    "snapshot_path": relative, "size_bytes": path.stat().st_size,
                    "sha256": digest(path)}
            artifacts.append(item)
        # Confirm the selected source bytes and Git identity still match the capture.
        for item in artifacts:
            base = repo if item["origin_scope"] == "v1" else project
            if digest(safe_path(base, item["origin_path"])) != item["sha256"]:
                raise RuntimeError("Input changed before publication: " + item["origin_path"])
        if git(repo, "rev-parse", "HEAD") != git_state["head"]:
            raise RuntimeError("Git HEAD changed before publication")
        ensure_no_pending_wal(repo, data_files)
        manifest = {
            "schema_version": 1, "reference_id": "metricpilot-v1-s0-2026-11-13",
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "scope": "Selected v1 kernel, data preparation, callers, config, lock and reports; not the UI or a full repository backup",
            "git": git_state,
            "freeze_environment": {"python": sys.version, "executable": sys.executable,
                                   "role": "stdlib snapshot tool, not v2 engine runtime"},
            "data_policy": "Imported data stays in v2/data/raw; database raw views may retain v1 paths and must not be used as v2 adapters",
            "artifacts": artifacts,
        }
        write_json(ref_stage / "manifest.json", manifest)
        (ref_stage / "manifest.sha256").write_text(digest(ref_stage / "manifest.json") + "\n")
        data_stage.rename(imported)
        published_data = True
        ref_stage.rename(reference)
        return manifest
    except BaseException:
        if published_data:
            shutil.rmtree(imported)
        raise
    finally:
        shutil.rmtree(ref_stage, ignore_errors=True)
        shutil.rmtree(data_stage, ignore_errors=True)


def verify(project_root: Path, repo_root=None, compare_source=False) -> dict:
    project = project_root.resolve()
    manifest_path = safe_path(project, "docs/reference_v1/manifest.json")
    checksum_path = safe_path(project, "docs/reference_v1/manifest.sha256")
    if digest(manifest_path) != checksum_path.read_text().strip():
        raise ValueError("Manifest checksum mismatch")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    changed = []
    for item in manifest["artifacts"]:
        path = safe_path(project, item["snapshot_path"])
        if path.stat().st_size != item["size_bytes"] or digest(path) != item["sha256"]:
            raise ValueError("Snapshot checksum mismatch: " + item["snapshot_path"])
        if compare_source:
            base = repo_root.resolve() if item["origin_scope"] == "v1" else project
            original = safe_path(base, item["origin_path"])
            if not original.is_file() or digest(original) != item["sha256"]:
                changed.append(item["origin_scope"] + ":" + item["origin_path"])
    return {"snapshot_integrity": "PASS", "artifacts_verified": len(manifest["artifacts"]),
            "compared_to_live_sources": compare_source, "changed_live_sources": changed}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--compare-source", action="store_true")
    args = parser.parse_args()
    if args.compare_source and not args.verify:
        parser.error("--compare-source requires --verify")
    project = Path(__file__).resolve().parents[1]
    try:
        if args.verify:
            result = verify(project, project.parent, args.compare_source)
        else:
            manifest = freeze(project.parent, project)
            result = {"snapshot_created": "docs/reference_v1/manifest.json",
                      "artifacts_frozen": len(manifest["artifacts"])}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result.get("changed_live_sources") else 0
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print("Freeze failed: " + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
