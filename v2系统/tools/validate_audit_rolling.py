# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["numpy==2.3.5", "scipy==1.16.3", "scikit-learn==1.7.2", "joblib==1.5.2", "threadpoolctl==3.6.0"]
# ///
"""Evaluate annual retraining with only SEC enforcement labels public at the cutoff."""

from argparse import ArgumentParser
from collections import Counter
import csv
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path

import joblib
import numpy as np
from sklearn.impute import SimpleImputer
from threadpoolctl import threadpool_limits

import validate_audit_risk as base
from validate_audit_robustness import percentile, ready, summarize
from validate_payment_risk import digest, read_json, write_json
from validate_risk_benchmarks import candidate_models


PROTOCOL = base.ROOT / "configs/risk_benchmarks/audit_rolling_protocol.json"
LOCK = base.ROOT / "docs/AUDIT_ROLLING_DEVELOPMENT.json"
REPORT = base.ROOT / "reports/audit_rolling/summary.json"


def positive_publication_dates(paths, population):
    positives = {item.key: item for item in population if item.label == 1}
    dates = {}
    for path in paths:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                key = int(row["cik"]), row["period"]
                item = positives.get(key)
                if (item and item.year == int(row["year"]) and item.quarter == row["quarter"]
                        and row["is_fraud"] == "True" and row["aeer_date"]):
                    published = date.fromisoformat(row["aeer_date"][:10]).toordinal()
                    dates[key] = min(dates.get(key, published), published)
    return dates


def history_for_year(year, years, periods, disclosed, min_age_days):
    cutoff = date(int(year), 1, 1).toordinal()
    history = (years < year) & (periods <= cutoff - min_age_days)
    positive_as_of = (disclosed > 0) & (disclosed < cutoff)
    return history, positive_as_of[history].astype(int), cutoff


def replay_arrays(spec, stage):
    audit, frozen = ready(spec)
    prior_path, later_path = base.RAW / "fsfd_train.csv", base.RAW / "fsfd_test.csv"
    prior, _ = base.outcomes(prior_path, 0, audit["development_end_year"])
    reporting_paths = [prior_path]
    if stage == "develop":
        records = prior
        requested = range(audit["fit_end_year"] + 1, audit["development_end_year"] + 1)
    else:
        later, _ = base.outcomes(later_path, audit["holdout_start_year"], 9999)
        records = {**later, **prior}
        reporting_paths.append(later_path)
        requested = sorted({item.year for key, item in later.items() if key not in prior})
    columns, inputs, population, _ = base.feature_rows(records, audit["feature_prefixes"])
    if list(columns) != frozen["features"]:
        raise ValueError("financial features differ from the frozen audit baseline")
    labels = np.array([item.label for item in population])
    years = np.array([item.year for item in population])
    periods = np.array([datetime.strptime(item.period, "%Y%m%d").date().toordinal() for item in population])
    issuers = np.array([item.cik for item in population])
    known_dates = positive_publication_dates(reporting_paths, population)
    disclosed = np.array([known_dates.get(item.key, 0) for item in population])
    selected = np.isin(years, list(requested))
    baseline = joblib.load(base.BUNDLE)[frozen["selected"]]
    original_scores = baseline.predict_proba(inputs[selected])[:, 1]
    mixed = {"frozen_financial": original_scores,
             **{f"rolling_{weight:g}": np.empty(int(selected.sum())) for weight in spec["rolling_weights"]}}
    updates = {}
    for year in requested:
        history, fitted_labels, cutoff = history_for_year(year, years, periods, disclosed, spec["history_age_days"])
        if set(fitted_labels) != {0, 1}:
            raise ValueError(f"both provisional classes are required before {year}")
        cohort = years == year
        selected_cohort = years[selected] == year
        imputer = SimpleImputer(strategy="median", keep_empty_features=True)
        trained = imputer.fit_transform(inputs[history])
        cohort_counts = Counter(issuers[history])
        weights = np.exp2(-(cutoff - periods[history]) / spec["recency_half_life_days"])
        weights /= np.sqrt([cohort_counts[issuer] for issuer in issuers[history]])
        tree = candidate_models()["balanced_regularized_tree"]
        tree.fit(trained, fitted_labels, sample_weight=weights / weights.mean())
        original_rank = percentile(original_scores[selected_cohort])
        updated_rank = percentile(tree.predict_proba(imputer.transform(inputs[cohort]))[:, 1])
        for weight in spec["rolling_weights"]:
            mixed[f"rolling_{weight:g}"][selected_cohort] = (1 - weight) * original_rank + weight * updated_rank
        updates[str(year)] = {"training_as_of": date.fromordinal(cutoff).isoformat(),
                              "history_records": int(history.sum()), "public_positive_labels": int(fitted_labels.sum())}
    by_mode = {name: {"scores_sha256": sha256(scores.tobytes()).hexdigest(),
                      **summarize(labels[selected], scores, years[selected], spec["review_fraction"])}
               for name, scores in mixed.items()}
    return by_mode, updates


def provenance():
    paths = (PROTOCOL, base.LOCK, Path(__file__), Path(__file__).with_name("validate_audit_robustness.py"))
    return {str(path.relative_to(base.ROOT)): digest(path) for path in paths}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("develop", "replay"))
    args = parser.parse_args()
    spec = read_json(PROTOCOL)
    if args.command == "develop":
        by_mode, updates = replay_arrays(spec, "develop")

        def precedence(name):
            row = by_mode[name]
            return (min(metrics["recall_on_known_positives"] for metrics in row["by_year"].values()),
                    row["annual_quota_total"]["hit"], row["pooled"]["average_precision_labeled"])

        chosen = max((name for name in by_mode if name != "frozen_financial"), key=precedence)
        state = {"inputs": provenance(), "selected": chosen, "modes": by_mode, "updates": updates}
        if LOCK.exists() and read_json(LOCK) != state:
            raise ValueError("rolling development predictions differ from the frozen run")
        if not LOCK.exists():
            write_json(LOCK, state)
        print(f"Rolling audit development: {chosen}")
        return
    state = read_json(LOCK)
    if provenance() != state["inputs"]:
        raise ValueError("rolling experiment differs from its development freeze")
    by_mode, updates = replay_arrays(spec, "replay")
    chosen = state["selected"]
    write_json(REPORT, {"selected": chosen, "evidence": spec["evidence"], "development_sha256": digest(LOCK),
                       "comparisons": {name: by_mode[name] for name in ("frozen_financial", chosen)}, "updates": updates})
    print(f"Rolling audit replay: {REPORT.relative_to(base.ROOT)}")


if __name__ == "__main__":
    with threadpool_limits(limits=1):
        main()
