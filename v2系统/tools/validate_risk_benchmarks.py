# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["numpy==2.3.5", "scipy==1.16.3", "scikit-learn==1.7.2", "joblib==1.5.2", "threadpoolctl==3.6.0"]
# ///
"""Develop and confirm task-specific risk scorers at equal review capacity."""

from argparse import ArgumentParser
import csv
from dataclasses import dataclass
from importlib.metadata import version
from io import TextIOWrapper
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import joblib
import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score
from sklearn.model_selection import train_test_split
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

from validate_payment_risk import ROOT, FEATURES, digest, features, read_columns, read_json, write_json


PROTOCOL = ROOT / "configs/risk_benchmarks/protocol.json"
LOCK = ROOT / "docs/RISK_BENCHMARK_DEVELOPMENT.json"
CACHE = ROOT / ".cache/risk_benchmarks"
BUNDLE = CACHE / "models.joblib"
SUMMARY = ROOT / "reports/risk_benchmarks/summary.json"
CREDIT_COLUMNS = ("X1", *(f"X{n}" for n in range(6, 24)))
CREDIT_GROUPS = {"credit_limit": slice(0, 1), "repayment_status": slice(1, 7),
                 "statement_balance": slice(7, 13), "payment_amount": slice(13, 19)}
AML_COLUMNS = tuple(f"local_{n:02d}" for n in range(1, 94))
INPUT_COLUMNS = {"card_fraud": FEATURES, "credit_default": CREDIT_COLUMNS, "bitcoin_illicit": AML_COLUMNS}


@dataclass(frozen=True)
class RiskData:
    inputs: np.ndarray
    labels: np.ndarray  # -1 is an unadjudicated outcome.
    fit: np.ndarray
    development: np.ndarray
    test: np.ndarray
    periods: np.ndarray | None = None


def temporal(inputs, labels, times, start_dev, start_test):
    return RiskData(inputs, labels, np.flatnonzero(times < start_dev),
                    np.flatnonzero((times >= start_dev) & (times < start_test)),
                    np.flatnonzero(times >= start_test), times)


def payment(spec):
    with ZipFile(ROOT / spec["archive"]) as archive, archive.open("creditcard.csv") as stream:
        rows = read_columns(stream, ("Time", *FEATURES, "Class"))
    return temporal(features(rows[:, 1:-1]), rows[:, -1], rows[:, 0],
                    spec["development_start_seconds"], spec["holdout_start_seconds"])


def credit(spec):
    with (ROOT / spec["archive"]).open("rb") as stream:
        rows = read_columns(stream, ("ID", *CREDIT_COLUMNS, "Y"))
    labels = rows[:, -1]
    if len(np.unique(rows[:, 0])) != len(rows):
        raise ValueError("duplicate UCI client identifiers")
    options = {"random_state": spec["seed"]}
    fitted, rest = train_test_split(np.arange(len(rows)), train_size=spec["fit_fraction"], stratify=labels, **options)
    dev, test = train_test_split(rest, train_size=spec["development_fraction"] / (1 - spec["fit_fraction"]),
                                 stratify=labels[rest], **options)
    return RiskData(rows[:, 1:-1], labels, np.sort(fitted), np.sort(dev), np.sort(test))


def bitcoin(spec):
    folder = "elliptic_bitcoin_dataset/elliptic_txs_"
    with ZipFile(ROOT / spec["archive"]) as archive:
        with TextIOWrapper(archive.open(folder + "classes.csv"), encoding="utf-8-sig", newline="") as stream:
            codes = {"1": 1, "2": 0, "unknown": -1}
            labels_by_id = {}
            for row in csv.DictReader(stream):
                key = int(row["txId"])
                if key in labels_by_id:
                    raise ValueError("duplicate Elliptic label identifier")
                labels_by_id[key] = codes[row["class"]]
        with archive.open(folder + "features.csv") as stream:
            rows = np.loadtxt(stream, delimiter=",", usecols=range(2 + len(AML_COLUMNS)))
    identifiers = rows[:, 0].astype(np.int64)
    if len(np.unique(identifiers)) != len(identifiers) or set(identifiers) != labels_by_id.keys():
        raise ValueError("Elliptic labels and features must have matching unique identifiers")
    order = np.lexsort((identifiers, rows[:, 1]))
    labels = np.array([labels_by_id[identifiers[index]] for index in order], dtype=np.int8)
    return temporal(rows[order, 2:], labels, rows[order, 1],
                    spec["development_start_step"], spec["holdout_start_step"])


LOADERS = {"card_fraud": payment, "credit_default": credit, "bitcoin_illicit": bitcoin}


def validate_data(data):
    if not np.isfinite(data.inputs).all() or not np.isin(data.labels, (-1, 0, 1)).all():
        raise ValueError("expected finite features and known label codes")
    for indices in (data.fit, data.development):
        known = data.labels[indices]
        if 0 not in known or 1 not in known:
            raise ValueError("each split must contain both observed classes")


def candidate_models():
    tree = dict(max_iter=160, learning_rate=0.08, early_stopping=False, random_state=42)
    return {
        "logistic": make_pipeline(StandardScaler(), LogisticRegression(max_iter=1500)),
        "gradient_boosting": HistGradientBoostingClassifier(max_leaf_nodes=15, min_samples_leaf=30,
                                                            l2_regularization=1, **tree),
        "balanced_regularized_tree": HistGradientBoostingClassifier(max_leaf_nodes=7, min_samples_leaf=60,
                                                                    l2_regularization=3, class_weight="balanced", **tree),
    }


def top_queue(scores, fraction):
    return np.argsort(-scores, kind="stable")[:int(len(scores) * fraction)]


def score_threshold(scores, fraction):
    """Place the cutoff at the development budget; keep equal-score groups together."""
    queued = top_queue(scores, fraction)
    if not len(queued):
        return None
    cutoff = float(scores[queued[-1]])
    if np.count_nonzero(scores >= cutoff) > len(queued):
        cutoff = float(np.nextafter(cutoff, np.inf))
    return cutoff


def threshold_queue(scores, cutoff):
    return np.flatnonzero(scores >= cutoff) if cutoff is not None else np.array([], dtype=int)


def bounded_queue(scores, cutoff, fraction):
    if cutoff is None:
        return np.array([], dtype=int)
    queued = top_queue(scores, fraction)
    return queued[scores[queued] >= cutoff]


def metrics(labels, scores, queue):
    reviewed = labels[queue]
    hit = int(np.count_nonzero(reviewed == 1))
    other = int(np.count_nonzero(reviewed == 0))
    unknown = len(queue) - hit - other
    positive = int(np.count_nonzero(labels == 1))
    known = labels >= 0
    return {"records": len(labels), "labeled": int(known.sum()), "known_positive": positive,
            "reviewed": len(queue), "hit": hit, "known_negative_reviewed": other, "unknown_reviewed": unknown,
            "precision_on_labeled_reviews": hit / (hit + other) if hit + other else None,
            "recall_on_known_positives": hit / positive if positive else None,
            "review_fraction": len(queue) / len(labels) if len(labels) else None,
            "average_precision_labeled": float(average_precision_score(labels[known], scores[known])) if positive else None}


def artifact_inputs(protocol):
    paths = [Path(__file__), Path(__file__).with_name("validate_payment_risk.py"), PROTOCOL]
    paths.extend(ROOT / spec["archive"] for spec in protocol["tasks"].values())
    return {"files": {path.relative_to(ROOT).as_posix(): digest(path) for path in paths},
            "versions": {name: version(name) for name in ("numpy", "scipy", "scikit-learn", "joblib", "threadpoolctl")}}


def develop(protocol):
    inputs = artifact_inputs(protocol)
    evidence, bundles = {}, {}
    for task, spec in protocol["tasks"].items():
        data = LOADERS[task](spec)
        validate_data(data)
        known_fit = data.fit[data.labels[data.fit] >= 0]
        dev, fraction = data.development, spec["review_fraction"]
        candidates, models = {}, candidate_models()
        for name, model in models.items():
            model.fit(data.inputs[known_fit], data.labels[known_fit])
            values = model.predict_proba(data.inputs[dev])[:, 1]
            known = data.labels[dev] >= 0
            observed = metrics(data.labels[dev][known], values[known], top_queue(values[known], fraction))
            candidates[name] = {"labeled_quota": observed, "threshold": score_threshold(values, fraction)}
        selected = max(candidates, key=lambda name: (candidates[name]["labeled_quota"]["hit"],
                                                     candidates[name]["labeled_quota"]["average_precision_labeled"]))
        evidence[task] = {"selected": selected, "labeled_fit_records": len(known_fit), "candidates": candidates}
        bundles[task] = {"models": models, "reference": np.median(data.inputs[known_fit], axis=0)}
        print(f"{task}: selected {selected} using development data", flush=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=CACHE) as directory:
        temporary = Path(directory) / BUNDLE.name
        joblib.dump(bundles, temporary)
        lock = {"inputs": inputs, "tasks": evidence, "bundle_sha256": digest(temporary)}
        if LOCK.exists() and read_json(LOCK) != lock:
            raise ValueError("development no longer reproduces the frozen result")
        temporary.replace(BUNDLE)
        if not LOCK.exists():
            write_json(LOCK, lock)


def explanation(model, point, reference):
    amended = np.repeat(point[None, :], len(CREDIT_GROUPS), axis=0)
    for index, columns in enumerate(CREDIT_GROUPS.values()):
        amended[index, columns] = reference[columns]
    original = float(model.predict_proba(point[None, :])[0, 1])
    delta = original - model.predict_proba(amended)[:, 1]
    return {group: {"values": point[columns].tolist(), "reference": reference[columns].tolist(),
                    "score_drop_at_reference": float(change)}
            for (group, columns), change in zip(CREDIT_GROUPS.items(), delta, strict=True)}


def confirm(protocol, lock, bundles):
    if artifact_inputs(protocol) != lock["inputs"]:
        raise ValueError("benchmark inputs differ from the development freeze")
    results = {}
    for task, spec in protocol["tasks"].items():
        data = LOADERS[task](spec)
        bundle = bundles[task]
        selected = lock["tasks"][task]["selected"]
        labels = data.labels[data.test]
        known, fraction = labels >= 0, spec["review_fraction"]
        comparisons = {}
        for name, model in bundle["models"].items():
            values = model.predict_proba(data.inputs[data.test])[:, 1]
            threshold = lock["tasks"][task]["candidates"][name]["threshold"]
            comparisons[name] = {
                "matched_labeled_quota": metrics(labels[known], values[known], top_queue(values[known], fraction)),
                "frozen_threshold_all_records": metrics(labels, values, threshold_queue(values, threshold)),
                "bounded_queue_all_records": metrics(labels, values, bounded_queue(values, threshold, fraction)),
            }
            if task == "bitcoin_illicit":
                late = data.periods[data.test] >= spec["late_holdout_start_step"]
                comparisons[name]["temporal_labeled_quota"] = {
                    group: metrics(labels[mask], values[mask], top_queue(values[mask], fraction))
                    for group, mask in (("early", known & ~late), ("late", known & late))
                }
            if task == "credit_default" and name == selected:
                first = top_queue(values, fraction)[:3]
                comparisons[name]["example_explanations"] = [
                    {"risk_score": float(values[index]), "groups": explanation(model, data.inputs[data.test[index]], bundle["reference"])}
                    for index in first
                ]
        results[task] = {"selected": selected, "review_fraction": fraction, "models": comparisons}
        print(f"{task}: holdout complete", flush=True)
    write_json(SUMMARY, {"version": protocol["version"], "development_sha256": digest(LOCK), "results": results})


def score(task, path, lock, bundle, fraction):
    with path.open("rb") as stream:
        values = read_columns(stream, INPUT_COLUMNS[task])
    if task == "card_fraud":
        values = features(values)
    selected = lock["selected"]
    cutoff = lock["candidates"][selected]["threshold"]
    scores = bundle["models"][selected].predict_proba(values)[:, 1]
    queue = set(bounded_queue(scores, cutoff, fraction))
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(("row_number", "risk_score", "review_candidate"))
    for index, value in enumerate(scores):
        writer.writerow((index + 1, float(value), int(index in queue)))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("develop", "confirm", "score"))
    parser.add_argument("--task", choices=tuple(LOADERS))
    parser.add_argument("--input", type=Path)
    args = parser.parse_args()
    if (args.command == "score" and (args.task is None or args.input is None)
            or args.command != "score" and (args.task is not None or args.input is not None)):
        parser.error("use --task and --input together with score")
    protocol = read_json(PROTOCOL)
    with threadpool_limits(limits=1):
        if args.command == "develop":
            develop(protocol)
            return
        lock = read_json(LOCK)
        if digest(BUNDLE) != lock["bundle_sha256"]:
            raise ValueError("model artifact differs from the development freeze")
        bundles = joblib.load(BUNDLE)
        if args.command == "confirm":
            confirm(protocol, lock, bundles)
        else:
            score(args.task, args.input, lock["tasks"][args.task], bundles[args.task],
                  protocol["tasks"][args.task]["review_fraction"])


if __name__ == "__main__":
    main()
