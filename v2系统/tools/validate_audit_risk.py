# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["numpy==2.3.5", "scipy==1.16.3", "scikit-learn==1.7.2", "joblib==1.5.2", "threadpoolctl==3.6.0"]
# ///
"""Compare risk scorers on historical SEC-labelled audit-risk data."""

from argparse import ArgumentParser
from collections import defaultdict
import csv
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from importlib.metadata import version
from io import TextIOWrapper
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import joblib
import numpy as np
from sklearn.impute import SimpleImputer
from sklearn.pipeline import make_pipeline
from threadpoolctl import threadpool_limits

from validate_payment_risk import ROOT, digest, read_json, write_json
from validate_risk_benchmarks import bounded_queue, candidate_models, metrics, score_threshold, top_queue


PROTOCOL = ROOT / "configs/risk_benchmarks/audit_protocol.json"
RAW = ROOT / "data/raw/audit_risk"
CACHE = ROOT / ".cache/audit_risk"
LOCK = ROOT / "docs/AUDIT_RISK_DEVELOPMENT.json"
BUNDLE = CACHE / "models.joblib"
REPORT = ROOT / "reports/audit_risk/summary.json"
ISSUER_REPORT = "Issuer, other than Employee Benefit Plan or Investment Company"


@dataclass(frozen=True)
class Record:
    cik: int
    year: int
    quarter: str
    period: str
    label: int

    @property
    def key(self):
        return self.cik, self.period


def outcomes(path, start, end):
    records = {}
    ambiguous = set()
    count = 0
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            year = int(row["year"])
            if not start <= year <= end:
                continue
            count += 1
            flag = row["is_fraud"]
            if flag not in ("True", "False"):
                raise ValueError("unexpected financial fraud label")
            item = Record(int(row["cik"]), year, row["quarter"], row["period"], int(flag == "True"))
            if item.key in records and records[item.key] != item:
                ambiguous.add(item.key)
            records[item.key] = item
    for key in ambiguous:
        records.pop(key)
    return records, {"source_rows": count, "unique_unambiguous_reports": len(records), "ambiguous_keys": len(ambiguous)}


def feature_rows(records, prefixes):
    found = {}
    ambiguous = set()
    with (RAW / "fsfd_financials.csv").open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        fields = tuple(field for field in reader.fieldnames if field.startswith(tuple(prefixes)))
        if not fields:
            raise ValueError("no registered financial features found")
        for row in reader:
            key = int(row["cik"]), row["period"]
            item = records.get(key)
            if item is None or int(row["year"]) != item.year or row["quarter"] != item.quarter:
                continue
            values = np.array([float(row[field]) if row[field].strip() else np.nan for field in fields])
            if key in found and not np.array_equal(found[key], values, equal_nan=True):
                ambiguous.add(key)
            found[key] = values
    ordered = tuple(records[key] for key in sorted(found.keys() - ambiguous))
    inputs = np.array([found[item.key] for item in ordered], dtype=float)
    inputs[~np.isfinite(inputs)] = np.nan
    return fields, inputs, ordered, {"missing_financial_keys": len(records.keys() - found.keys()),
                                    "ambiguous_financial_keys": len(ambiguous), "used_records": len(ordered)}


def auditor_assignments(spec):
    candidates = defaultdict(set)
    with ZipFile(RAW / "pcaob_form_ap.zip") as archive:
        with TextIOWrapper(archive.open("FirmFilings.csv"), encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                if row["Latest Form AP Filing"] != "1" or row["Audit Report Type"] != ISSUER_REPORT:
                    continue
                cik, period = row["Issuer CIK"].strip(), row["Fiscal Period End Date"].strip()
                if not cik.isdigit() or not period or row["Is Multiple Audit Period"] == "1":
                    continue
                period = datetime.strptime(period.split()[0], "%m/%d/%Y").strftime("%Y%m%d")
                candidates[int(cik), period].add(row["Firm ID"])
    return {key: spec["firms"].get(next(iter(firms)), "other_auditor")
            for key, firms in candidates.items() if len(firms) == 1}


def fingerprint(spec):
    paths = [PROTOCOL, Path(__file__), Path(__file__).with_name("validate_risk_benchmarks.py"),
             Path(__file__).with_name("validate_payment_risk.py"), RAW / "pcaob_form_ap.zip"]
    paths.extend(RAW / name for name in spec["files"])
    return {"files": {path.relative_to(ROOT).as_posix(): digest(path) for path in paths},
            "versions": {package: version(package) for package in ("numpy", "scipy", "scikit-learn", "joblib", "threadpoolctl")}}


def evaluate(labels, scores, fraction, cutoff):
    return {"same_quota": metrics(labels, scores, top_queue(scores, fraction)),
            "bounded_threshold": metrics(labels, scores, bounded_queue(scores, cutoff, fraction))}


def develop(spec):
    inputs_hash = fingerprint(spec)
    records, label_stats = outcomes(RAW / "fsfd_train.csv", 0, spec["development_end_year"])
    columns, inputs, population, feature_stats = feature_rows(records, spec["feature_prefixes"])
    fitted = np.array([item.year <= spec["fit_end_year"] for item in population])
    labels = np.array([item.label for item in population])
    if len(np.unique(labels[fitted])) != 2 or len(np.unique(labels[~fitted])) != 2:
        raise ValueError("fit and development require both observed labels")
    fraction = spec["review_fraction"]
    models, trials = {}, {}
    for name, learner in candidate_models().items():
        model = make_pipeline(SimpleImputer(strategy="median", keep_empty_features=True), learner)
        model.fit(inputs[fitted], labels[fitted])
        scores = model.predict_proba(inputs[~fitted])[:, 1]
        cutoff = score_threshold(scores, fraction)
        models[name] = model
        trials[name] = {"threshold": cutoff, "development_scores_sha256": sha256(scores.tobytes()).hexdigest(),
                        **evaluate(labels[~fitted], scores, fraction, cutoff)}
    selected = max(trials, key=lambda name: (trials[name]["same_quota"]["hit"],
                                              trials[name]["same_quota"]["average_precision_labeled"]))
    CACHE.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=CACHE) as folder:
        stage = Path(folder) / BUNDLE.name
        joblib.dump(models, stage)
        state = {"inputs": inputs_hash, "features": list(columns), "training_records": int(fitted.sum()),
                 "training_positive": int(labels[fitted].sum()), "selected": selected,
                 "models": trials, "data_quality": {**label_stats, **feature_stats}}
        if LOCK.exists():
            previous = read_json(LOCK)
            previous_bundle = previous.pop("bundle_sha256")
            if previous != state:
                raise ValueError("development inputs or predictions differ from the frozen audit benchmark")
            # Pickle bytes can vary across identical fits. Keep the authenticated
            # artifact when its development predictions have been reproduced.
            if BUNDLE.exists() and digest(BUNDLE) == previous_bundle:
                print(f"Audit development reproduced: {selected}")
                return
        state["bundle_sha256"] = digest(stage)
        stage.replace(BUNDLE)
        write_json(LOCK, state)
    print(f"Audit development locked: {selected}")


def confirm(spec):
    state = read_json(LOCK)
    if fingerprint(spec) != state["inputs"] or digest(BUNDLE) != state["bundle_sha256"]:
        raise ValueError("audit inputs differ from the frozen benchmark")
    records, label_stats = outcomes(RAW / "fsfd_test.csv", spec["holdout_start_year"], 9999)
    prior, _ = outcomes(RAW / "fsfd_train.csv", 0, spec["development_end_year"])
    overlap = records.keys() & prior.keys()
    for key in overlap:
        records.pop(key)
    columns, inputs, population, feature_stats = feature_rows(records, spec["feature_prefixes"])
    if list(columns) != state["features"]:
        raise ValueError("financial feature mapping differs from development")
    labels = np.array([item.label for item in population])
    auditors = auditor_assignments(spec)
    annual = np.array([item.quarter == "q4" for item in population])
    firm = np.array([auditors.get(item.key, "unmatched") if item.quarter == "q4" else "quarter_only"
                     for item in population])
    fraction = spec["review_fraction"]
    groups = {name: firm == name for name in spec["firms"].values()}
    groups["big_four_total"] = np.isin(firm, tuple(spec["firms"].values()))
    previously_seen = {item.cik for item in prior.values()}
    fresh = np.array([item.cik not in previously_seen for item in population])
    comparisons = {}
    for name, model in joblib.load(BUNDLE).items():
        scores = model.predict_proba(inputs)[:, 1]
        cutoff = state["models"][name]["threshold"]
        comparisons[name] = {
            "all_issuer_periods": evaluate(labels, scores, fraction, cutoff),
            "previously_unseen_issuers": evaluate(labels[fresh], scores[fresh], fraction, cutoff),
            "year_end_auditor_groups": {group: evaluate(labels[mask], scores[mask], fraction, cutoff)
                                         for group, mask in groups.items()},
        }
    write_json(REPORT, {
        "version": spec["version"], "selected": state["selected"], "development_sha256": digest(LOCK),
        "review_fraction": fraction, "annual_count": int(annual.sum()),
        "annual_auditor_assigned": int(np.count_nonzero(annual & (firm != "unmatched"))),
        "data_quality": {**label_stats, **feature_stats, "excluded_overlap_with_development": len(overlap)},
        "comparisons": comparisons,
    })
    print(f"Audit holdout: {REPORT.relative_to(ROOT)}")


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("develop", "confirm"))
    args = parser.parse_args()
    with threadpool_limits(limits=1):
        (develop if args.command == "develop" else confirm)(read_json(PROTOCOL))


if __name__ == "__main__":
    main()
