# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["numpy==2.3.5", "scipy==1.16.3", "scikit-learn==1.7.2", "joblib==1.5.2", "threadpoolctl==3.6.0"]
# ///
"""Train and test a transaction-level payment fraud scorer on the ULB archive."""

from argparse import ArgumentParser
import csv
from hashlib import file_digest
from importlib.metadata import version
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import joblib
import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "data/raw/payment_risk/creditcardfraud.zip"
LOCK = ROOT / "docs/PAYMENT_RISK_DEVELOPMENT.json"
CACHE = ROOT / ".cache/payment_risk"
MODEL = CACHE / "models.joblib"
SUMMARY = ROOT / "reports/payment_risk/summary.json"
FEATURES = (*[f"V{index}" for index in range(1, 29)], "Amount")
TRAIN_END = 24 * 3600
DEVELOPMENT_END = 34 * 3600
MAX_REVIEW_RATE = 0.003
MIN_PRECISION = 0.70
MIN_RECALL = 0.50
MIN_TEST_POSITIVES = 40


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as directory:
        staging = Path(directory) / path.name
        staging.write_text(json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
        staging.replace(path)


def read_columns(stream, columns):
    header = next(csv.reader([stream.readline().decode("utf-8-sig")]))
    if len(header) != len(set(header)) or not set(columns).issubset(header):
        raise ValueError(f"expected distinct CSV columns including {', '.join(columns)}")
    values = np.loadtxt(stream, delimiter=",", quotechar='"', usecols=[header.index(name) for name in columns], ndmin=2)
    if not len(values) or not np.isfinite(values).all():
        raise ValueError("expected nonempty finite transaction values")
    return values


def features(values):
    if np.any(values[:, -1] < 0):
        raise ValueError("transaction amounts must be nonnegative")
    output = values.copy()
    output[:, -1] = np.log1p(output[:, -1])
    return output


def data():
    with ZipFile(ARCHIVE) as archive, archive.open("creditcard.csv") as stream:
        rows = read_columns(stream, ("Time", *FEATURES, "Class"))
    elapsed, labels = rows[:, 0], rows[:, -1]
    if np.any(elapsed < 0) or not np.isin(labels, (0, 1)).all():
        raise ValueError("expected nonnegative elapsed time and binary labels")
    return elapsed, features(rows[:, 1:-1]), labels.astype(np.int8)


def measures(labels, scores, threshold):
    alerts = scores >= threshold if threshold is not None else np.zeros(len(scores), dtype=bool)
    count, positives = int(alerts.sum()), int(labels.sum())
    true_positives = int(labels[alerts].sum())
    return {
        "rows": len(labels), "frauds": positives, "reviews": count, "hit": true_positives,
        "false_positive": count - true_positives, "missed": positives - true_positives,
        "precision": true_positives / count if count else None,
        "recall": true_positives / positives if positives else None,
        "average_precision": float(average_precision_score(labels, scores)) if positives else None,
        "review_rate": count / len(labels),
    }


def operating_point(labels, scores):
    order = np.argsort(-scores, kind="stable")
    ranked = scores[order]
    # Apply the same >= threshold rule to all tied scores, including at the workload boundary.
    groups = np.flatnonzero(np.r_[ranked[:-1] != ranked[1:], True])
    groups = groups[groups + 1 <= int(len(labels) * MAX_REVIEW_RATE)]
    if not len(groups):
        return None
    tp = labels[order].cumsum()
    positives = int(labels.sum())
    eligible = [index for index in groups if tp[index] / (index + 1) >= MIN_PRECISION]
    if eligible:
        best = max(eligible, key=lambda index: (tp[index], -index))
    else:
        best = max(groups, key=lambda index: (5 * tp[index] / (positives + 4 * (index + 1)), -index))
    return float(ranked[best])


def scores(name, models, inputs):
    if name == "amount_only":
        return inputs[:, -1]
    return models[name].predict_proba(inputs)[:, 1]


def provenance():
    return {
        "archive_sha256": digest(ARCHIVE), "script_sha256": digest(Path(__file__)),
        "dependencies": {name: version(name) for name in ("scikit-learn", "numpy", "scipy", "joblib", "threadpoolctl")},
    }


def development():
    elapsed, inputs, labels = data()
    train = elapsed < TRAIN_END
    dev = (elapsed >= TRAIN_END) & (elapsed < DEVELOPMENT_END)
    if len(np.unique(labels[train])) != 2 or len(np.unique(labels[dev])) != 2:
        raise ValueError("training and development slices must contain both classes")
    models = {
        "logistic": make_pipeline(StandardScaler(), LogisticRegression(max_iter=1000)),
        "gradient_boosting": HistGradientBoostingClassifier(max_iter=160, learning_rate=0.08, max_leaf_nodes=15,
                                                            min_samples_leaf=30, l2_regularization=1,
                                                            early_stopping=False, random_state=42),
    }
    for model in models.values():
        model.fit(inputs[train], labels[train])
    candidates = {}
    for name in ("amount_only", *models):
        predictions = scores(name, models, inputs[dev])
        threshold = operating_point(labels[dev], predictions)
        candidates[name] = {"threshold": threshold, **measures(labels[dev], predictions, threshold)}

    def selection_key(name):
        row = candidates[name]
        return ((row["precision"] or 0) >= MIN_PRECISION, row["hit"], row["average_precision"])

    selected = max(models, key=selection_key)
    lock = {"inputs": provenance(), "train_rows": int(train.sum()), "train_frauds": int(labels[train].sum()),
            "selected": selected, "candidates": candidates}
    CACHE.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=CACHE) as directory:
        staging = Path(directory) / "models.joblib"
        joblib.dump(models, staging)
        lock["model_sha256"] = digest(staging)
        if LOCK.exists() and read_json(LOCK) != lock:
            raise ValueError("development result differs from the frozen run")
        staging.replace(MODEL)
        if not LOCK.exists():
            write_json(LOCK, lock)
    print(f"Development locked: {selected}")


def load_models(lock):
    if digest(MODEL) != lock["model_sha256"]:
        raise ValueError("local model bundle does not match the development lock")
    return joblib.load(MODEL)


def confirm(lock, models):
    if provenance() != lock["inputs"]:
        raise ValueError("archive, implementation or dependencies differ from the development lock")
    elapsed, inputs, labels = data()
    test = elapsed >= DEVELOPMENT_END
    if not test.any():
        raise ValueError("empty holdout slice")
    result = {}
    for name, prior in lock["candidates"].items():
        predictions = scores(name, models, inputs[test])
        result[name] = measures(labels[test], predictions, prior["threshold"])
    row = result[lock["selected"]]
    checks = {"precision": (row["precision"] or 0) >= MIN_PRECISION, "recall": (row["recall"] or 0) >= MIN_RECALL,
              "workload": row["review_rate"] <= MAX_REVIEW_RATE, "sample_size": row["frauds"] >= MIN_TEST_POSITIVES}
    write_json(SUMMARY, {"development_sha256": digest(LOCK), "selected": lock["selected"], "results": result,
                         "target_checks": checks, "meets_experimental_targets": all(checks.values())})
    print(f"Holdout report: {SUMMARY.relative_to(ROOT)}")


def score_file(lock, models, path):
    with path.open("rb") as stream:
        inputs = features(read_columns(stream, FEATURES))
    name = lock["selected"]
    threshold = lock["candidates"][name]["threshold"]
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(("row_number", "risk_score", "review_candidate"))
    for index, value in enumerate(scores(name, models, inputs), start=1):
        writer.writerow((index, float(value), int(threshold is not None and value >= threshold)))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("develop", "confirm", "score"))
    parser.add_argument("--input", type=Path, help="CSV with V1–V28 and Amount, for score")
    args = parser.parse_args()
    if (args.command == "score") != (args.input is not None):
        parser.error("score requires --input; other commands use the registered archive")
    with threadpool_limits(limits=1):
        if args.command == "develop":
            development()
        else:
            lock = read_json(LOCK)
            models = load_models(lock)
            if args.command == "confirm":
                confirm(lock, models)
            else:
                score_file(lock, models, args.input)


if __name__ == "__main__":
    main()
