"""Integrity tests for S0; no engine dependencies or old-project imports."""

from pathlib import Path
import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools import freeze_reference as snapshot


class FreezeReferenceTests(unittest.TestCase):
    def setUp(self):
        cache = Path(__file__).resolve().parents[1] / ".cache/s0"
        cache.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="test-", dir=cache)
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.project = self.repo / "v2系统"
        self.project.mkdir()
        self.source = self.repo / "legacy.py"
        self.source.write_text("value = 1\n")
        self.data = self.repo / "data.csv"
        self.data.write_text("date,value\n2026-01-01,10\n")
        self.protocol = self.project / "protocol.json"
        self.protocol.write_text('{"version":1}\n')
        self.run_git("init", "-q")
        self.run_git("add", "legacy.py")
        self.run_git("-c", "user.name=S0 Test", "-c", "user.email=s0@example.invalid",
                     "-c", "commit.gpgsign=false", "commit", "-qm", "baseline")

    def run_git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True)

    def freeze(self, **overrides):
        kwargs = dict(source_files=("legacy.py",), report_files=(), data_files=("data.csv",),
                      protocol_files=("protocol.json",), local_data_files=())
        kwargs.update(overrides)
        return snapshot.freeze(self.repo, self.project, **kwargs)

    def test_captures_uncommitted_bytes_and_head_identity(self):
        self.source.write_text("value = 2\n")
        manifest = self.freeze()
        item = manifest["artifacts"][0]
        self.assertTrue(item["differs_from_head"])
        self.assertNotEqual(item["sha256"], item["git_head_sha256"])
        self.assertEqual((self.project / item["snapshot_path"]).read_text(), "value = 2\n")
        self.assertEqual(snapshot.verify(self.project)["artifacts_verified"], 3)

    def test_refuses_to_overwrite_a_snapshot(self):
        self.freeze()
        manifest = self.project / "docs/reference_v1/manifest.json"
        before = manifest.read_bytes()
        self.source.write_text("changed\n")
        with self.assertRaises(FileExistsError):
            self.freeze()
        self.assertEqual(manifest.read_bytes(), before)

    def test_snapshot_is_independent_from_later_live_edits(self):
        self.freeze()
        self.source.write_text("changed\n")
        self.assertEqual(snapshot.verify(self.project)["snapshot_integrity"], "PASS")
        result = snapshot.verify(self.project, self.repo, compare_source=True)
        self.assertEqual(result["changed_live_sources"], ["v1:legacy.py"])

    def test_detects_modified_snapshot_bytes(self):
        manifest = self.freeze()
        target = self.project / manifest["artifacts"][0]["snapshot_path"]
        target.write_text("changed\n")
        with self.assertRaisesRegex(ValueError, "Snapshot checksum"):
            snapshot.verify(self.project)

    def test_detects_modified_manifest(self):
        self.freeze()
        target = self.project / "docs/reference_v1/manifest.json"
        target.write_text("{}")
        with self.assertRaisesRegex(ValueError, "Manifest checksum"):
            snapshot.verify(self.project)

    def test_missing_input_leaves_no_published_snapshot(self):
        with self.assertRaises(FileNotFoundError):
            self.freeze(source_files=("missing.py",))
        self.assertFalse((self.project / "docs/reference_v1").exists())
        self.assertFalse((self.project / "data/raw/reference_v1").exists())

    def test_copy_failure_removes_staging_files(self):
        with patch.object(snapshot, "stable_copy", side_effect=RuntimeError("concurrent edit")):
            with self.assertRaisesRegex(RuntimeError, "concurrent edit"):
                self.freeze()
        self.assertFalse((self.project / "docs/reference_v1").exists())
        self.assertFalse(list(self.project.rglob(".freeze-*")))

    def test_rejects_traversal_and_external_symlinks(self):
        with self.assertRaises(ValueError):
            self.freeze(source_files=("../legacy.py",))
        (self.project / "escape").symlink_to(self.repo, target_is_directory=True)
        with self.assertRaises(ValueError):
            snapshot.safe_path(self.project, "escape/legacy.py")
        with self.assertRaises(ValueError):
            snapshot.safe_path(self.project, str(self.source))

    def test_concurrent_source_change_aborts_publication(self):
        real_copy = snapshot.stable_copy

        def change_after_copy(source, target):
            item = real_copy(source, target)
            if source == self.source:
                source.write_text("changed while other files copied\n")
            return item

        with patch.object(snapshot, "stable_copy", side_effect=change_after_copy):
            with self.assertRaisesRegex(RuntimeError, "Input changed"):
                self.freeze()
        self.assertFalse((self.project / "docs/reference_v1").exists())
        self.assertFalse((self.project / "data/raw/reference_v1").exists())

    def test_failed_publication_rolls_back_imported_data(self):
        real_rename = Path.rename

        def fail_reference_publish(path, target):
            if Path(target) == self.project / "docs/reference_v1":
                raise OSError("simulated publication failure")
            return real_rename(path, target)

        with patch.object(Path, "rename", fail_reference_publish):
            with self.assertRaisesRegex(OSError, "publication failure"):
                self.freeze()
        self.assertFalse((self.project / "docs/reference_v1").exists())
        self.assertFalse((self.project / "data/raw/reference_v1").exists())

    def test_keeps_identical_basenames_in_different_directories(self):
        (self.repo / "nested").mkdir()
        (self.repo / "nested/data.csv").write_text("other\n")
        manifest = self.freeze(data_files=("data.csv", "nested/data.csv"))
        items = [a for a in manifest["artifacts"] if a["category"] == "data"]
        self.assertNotEqual(items[0]["snapshot_path"], items[1]["snapshot_path"])
        self.assertEqual(snapshot.verify(self.project)["snapshot_integrity"], "PASS")

    def test_refuses_a_database_with_uncheckpointed_wal(self):
        (self.repo / "legacy.duckdb").write_bytes(b"database")
        (self.repo / "legacy.duckdb.wal").write_bytes(b"pending changes")
        with self.assertRaisesRegex(RuntimeError, "Pending DuckDB WAL"):
            self.freeze(data_files=("legacy.duckdb",))
        self.assertFalse((self.project / "docs/reference_v1").exists())

    def test_verifier_rejects_an_outside_snapshot_path(self):
        self.freeze()
        path = self.project / "docs/reference_v1/manifest.json"
        manifest = json.loads(path.read_text())
        manifest["artifacts"][0]["snapshot_path"] = "../legacy.py"
        snapshot.write_json(path, manifest)
        path.with_suffix(".sha256").write_text(snapshot.digest(path) + "\n")
        with self.assertRaises(ValueError):
            snapshot.verify(self.project)


if __name__ == "__main__":
    unittest.main()
