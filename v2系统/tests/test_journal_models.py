from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
from shutil import copytree
import subprocess
import sys

import pytest


pytest.importorskip("sklearn", reason="run with the journal-models extra")

from metricpilot_v2 import journal_models
from metricpilot_v2.adapters.journal_batch import accounting_period, aware_time, load_journal_batch
from metricpilot_v2.journal_features import build_journal_features
from metricpilot_v2.journal_labels import build_journal_labels
from tools.compare_journal_models import _validate_protocol


ROOT = Path(__file__).parents[1].resolve()
SOURCE = ROOT / "tests/fixtures/risk_next"
OCTOBER = "2026-11-03T09:00:00+08:00"
MODEL_TOOL = "tools/compare_journal_models.py"


def relative(path):
    return str(path.resolve().relative_to(ROOT))


def run(tool, *args):
    return subprocess.check_output([sys.executable, tool, *args], cwd=ROOT, text=True)


@pytest.fixture(scope="module")
def frozen(tmp_path_factory):
    work = tmp_path_factory.mktemp("journal_model")
    delivery, bundle = work / "delivery", work / "frozen"
    run("tools/prepare_journal_model_demo.py", "--output", relative(delivery))
    args = ("develop", "--input", relative(delivery), "--output", relative(bundle))
    first = run(MODEL_TOOL, *args)
    assert run(MODEL_TOOL, *args) == first
    return bundle


def test_development_freezes_only_mature_labels_and_equal_budgets(frozen):
    manifest = json.loads((frozen / "frozen.json").read_text())
    report = json.loads((frozen / "development.json").read_text())
    assert manifest["model_version"] == report["model_version"]
    assert manifest["training_examples"] == {"positive": 17, "normal": 48}
    assert manifest["training"][-1]["label_status_counts"]["pending"] == 2
    assert len(manifest["development"]) == 2
    assert all(aware_time(batch["as_of"]) < aware_time(manifest["protocol"]["holdout_starts_at"])
               for batch in manifest["training"] + manifest["development"])
    assert set(report["comparison"]) == set(journal_models.METHODS)
    for method in report["comparison"].values():
        metrics = method["overall"]
        assert metrics["candidates"] == 48 and metrics["reviews"] == 4
        assert metrics["known_positives"] == 11
        assert sum(metrics[field] for field in ("hits", "false_positives", "selected_pending", "selected_unreviewed")) == 4
        assert metrics["high_impact_by_currency"]["CNY"]["known_positives"] == 6
        assert [len(batch["selected_journal_keys"]) for batch in method["batches"]] == [2, 2]


def test_unlabeled_rankings_replay_without_future_data(frozen, tmp_path):
    complete = copytree(SOURCE, tmp_path / "complete")
    (complete / "reviews.csv").unlink()
    for kind in ("headers", "lines"):
        additions = (SOURCE / f"journal_history_{kind}.csv").read_text().splitlines(keepends=True)[1:]
        with (complete / f"journal_{kind}.csv").open("a") as stream:
            stream.writelines(additions)
    earlier = copytree(complete, tmp_path / "earlier")
    for name in ("journal_headers", "journal_lines", "approvals", "reversals"):
        path = earlier / f"{name}.csv"
        path.write_text("".join(row for row in path.read_text().splitlines(keepends=True)
                                if "J019" not in row and "J020" not in row and "A017-" not in row))

    def generate(directory):
        snapshot = run("tools/check_journal_import.py", "--input", relative(directory), "--features", "--batch-id",
                       "close-2026-10", "--period", "2026-10", "--as-of", OCTOBER)
        path = directory / "features.json"
        path.write_text(snapshot)
        return relative(path)

    def score(path, method="all"):
        return json.loads(run(MODEL_TOOL, "score", "--features", path, "--frozen", relative(frozen), "--method", method))

    without_late, with_late = generate(earlier), generate(complete)
    original, replay = score(without_late), score(with_late)
    assert original["batch"]["snapshot_id"] != replay["batch"]["snapshot_id"]
    assert original["rankings"] == replay["rankings"]
    for method in journal_models.METHODS:
        assert score(with_late, method)["rankings"] == {method: replay["rankings"][method]}
        assert replay["rankings"][method]["effective_budget"] == 2
        assert len(replay["rankings"][method]["rows"]) == 3


def test_availability_and_time_split_acceptance():
    cutoff = aware_time(OCTOBER)
    cutoff_args = {"batch_id": "close-2026-10", "period": "2026-10", "as_of": cutoff}
    snapshot = build_journal_features(load_journal_batch(SOURCE, for_features=True, **cutoff_args))
    features = journal_models.index_features(snapshot)
    late_features = deepcopy(snapshot)
    late_features["features"][0]["feature_available_at"]["approval_status"] = cutoff + timedelta(seconds=1)
    with pytest.raises(ValueError, match="approval_status availability"):
        journal_models.index_features(late_features)

    mature = aware_time("2026-11-04T11:05:00+08:00")
    labels = build_journal_labels(load_journal_batch(SOURCE, **cutoff_args), labels_as_of=mature)
    with pytest.raises(ValueError, match="snapshot cutoff"):
        journal_models.pair_labels(features, snapshot, labels, cutoff)
    labels["labels"][1]["label_available_at"] = mature + timedelta(seconds=1)
    with pytest.raises(ValueError, match="label is unavailable"):
        journal_models.pair_labels(features, snapshot, labels, mature)

    protocol = json.loads((ROOT / "configs/risk_next/05_demo_protocol.json").read_text())
    protocol["training_labels_as_of"] = protocol["development"][0]["as_of"]
    with pytest.raises(ValueError, match="training label cutoff"):
        _validate_protocol(protocol, accounting_period, journal_models)


def test_ties_and_high_impact_outcomes():
    keys = [("C01", "GL01", f"J0{i}") for i in range(6)]
    ranking = journal_models.rank_journals(dict.fromkeys(reversed(keys), 1.0), 3)
    selected = {row["journal_key"] for row in ranking["rows"] if row["selected"]}
    assert selected == set(keys[:3])
    statuses = ["pending", "reviewed_normal", "confirmed_issue", "confirmed_issue", "confirmed_issue", "confirmed_issue"]
    impacts = [(None, None), (None, None), ("20000", "CNY"), ("20001", "CNY"), ("100000", "USD"), (None, None)]
    labels = {key: {"review_status": status, "target": journal_models.JOURNAL_REVIEW_TARGETS[status],
                    "impact_amount": amount, "impact_currency": currency}
              for key, status, (amount, currency) in zip(keys, statuses, impacts, strict=True)}
    report = journal_models.review_metrics(labels, selected, {"CNY": "20000"})
    assert (report["hits"], report["false_positives"], report["selected_pending"]) == (1, 1, 1)
    assert report["high_impact_by_currency"]["CNY"] == {
        "threshold": "20000", "hits": 1, "missed": 1, "known_positives": 2, "recall": 0.5,
    }
    assert report["positives_with_unconfigured_impact_currency"] == report["positives_without_impact_amount"] == 1
