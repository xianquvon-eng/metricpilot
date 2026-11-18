# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["numpy==2.3.5", "scipy==1.16.3", "scikit-learn==1.7.2", "joblib==1.5.2", "threadpoolctl==3.6.0"]
# ///
"""Compare audit ranking from financials, MD&A and their combination across time."""

from argparse import ArgumentParser
from collections import Counter
import csv
from hashlib import sha256
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import joblib
import numpy as np
from scipy.stats import rankdata
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from threadpoolctl import threadpool_limits

import validate_audit_risk as base
from validate_payment_risk import digest, read_json, write_json
from validate_risk_benchmarks import candidate_models, metrics, top_queue


PROTOCOL = base.ROOT / "configs/risk_benchmarks/audit_robustness_protocol.json"
LOCK = base.ROOT / "docs/AUDIT_ROBUSTNESS_DEVELOPMENT.json"
CACHE = base.ROOT / ".cache/audit_robustness"
BUNDLE = CACHE / "models.joblib"
REPORT = base.ROOT / "reports/audit_robustness/summary.json"
NUMBERS = re.compile(r"\d+(?:[.,]\d+)*")
CORPORATE_SUFFIX = re.compile(r"(?:[\s,]+(?:incorporated|corporation|corp|inc|company|co|limited|ltd|llc|plc)\.?)+$", re.I)
LABEL_CUES = re.compile(r"\b(?:aaer|restat(?:ed|ement|ements)|non[- ]reliance|accounting and auditing enforcement release)\b", re.I)


def cleaned_narrative(text, issuer_name):
    text = "\n".join(section for section in re.split(r"(?<=[.!?])\s+|\n+", text) if not LABEL_CUES.search(section))
    names = {issuer_name.strip(), CORPORATE_SUFFIX.sub("", issuer_name).strip()}
    for name in sorted(names, key=lambda name: (-len(name), name)):
        if len(name) >= 4:
            text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", " issuer ", text, flags=re.I)
    return NUMBERS.sub(" number ", text).strip()


def narratives(records_path, population, archive_path):
    keys = {item.key: item for item in population}
    ids, names = {}, {}
    with records_path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            key = int(row["cik"]), row["period"]
            item = keys.get(key)
            if item and item.year == int(row["year"]) and item.quarter == row["quarter"]:
                expected = f"{item.cik}_{item.year}{item.quarter}"
                if row["mda_quarter_id"] == expected:
                    ids[key] = expected
    with (base.RAW / "fsfd_financials.csv").open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            key = int(row["cik"]), row["period"]
            item = keys.get(key)
            if item and item.year == int(row["year"]) and item.quarter == row["quarter"]:
                names[key] = row["company"]
    texts = []
    with ZipFile(archive_path) as archive:
        members = set(archive.namelist())
        for item in population:
            identifier = ids.get(item.key)
            member = f"quarterly/{identifier}.txt"
            raw = archive.read(member).decode("utf-8") if identifier and member in members else ""
            texts.append(cleaned_narrative(raw, names.get(item.key, "")))
    return np.array(texts, dtype=object)


def ready(spec):
    audit_spec = read_json(base.ROOT / spec["base_protocol"])
    frozen = read_json(base.LOCK)
    if base.fingerprint(audit_spec) != frozen["inputs"] or digest(base.BUNDLE) != frozen["bundle_sha256"]:
        raise ValueError("audit baseline does not match its freeze")
    return audit_spec, frozen


def provenance(archive_path):
    return {str(path.relative_to(base.ROOT)): digest(path) for path in (PROTOCOL, Path(__file__), base.LOCK, archive_path)}


def numeric_indices(fields):
    return [i for i, field in enumerate(fields) if field.startswith(("ratio_", "Beneish_"))
            and field != "ratio_NetWorkingCapital"]


def percentile(values):
    return rankdata(values, method="average") / len(values) if len(values) else np.array([])


def predict(models, baseline, columns, x, texts, years, weights):
    financial = baseline.predict_proba(x)[:, 1]
    relative = models["ratios"].predict_proba(x[:, numeric_indices(columns)])[:, 1]
    outputs = {"frozen_financial": financial, "ratios_only": relative}
    present = np.array([bool(text) for text in texts])
    text_score = np.zeros(len(texts))
    if present.any():
        text_score[present] = models["narrative"].predict_proba(texts[present])[:, 1]
    for weight in (*weights, 1.0):
        for name in ("financial", "ratios"):
            outputs[f"{name}_narrative_{weight:g}"] = np.empty(len(texts))
    for year in np.unique(years):
        cohort = np.flatnonzero(years == year)
        covered = present[cohort]
        text_rank = percentile(text_score[cohort[covered]])
        for name, signal in (("financial", financial), ("ratios", relative)):
            reference = percentile(signal[cohort])
            for weight in (*weights, 1.0):
                fused = reference.copy()
                fused[covered] = (1 - weight) * reference[covered] + weight * text_rank
                outputs[f"{name}_narrative_{weight:g}"][cohort] = fused
    return outputs


def summarize(labels, scores, years, fraction):
    def evaluate(y, s):
        return metrics(y, s, top_queue(s, fraction))

    per_year = {
        str(year): evaluate(labels[years == year], scores[years == year]) for year in np.unique(years)
    }
    totals = {field: sum(row[field] for row in per_year.values()) for field in ("known_positive", "reviewed", "hit")}
    return {"pooled": evaluate(labels, scores), "by_year": per_year, "annual_quota_total": totals}


def prepare(spec, stage):
    audit, frozen = ready(spec)
    archive = base.ROOT / spec["narratives_archive"]
    prior, _ = base.outcomes(base.RAW / "fsfd_train.csv", 0, audit["development_end_year"])
    path = base.RAW / f"fsfd_{'train' if stage == 'develop' else 'test'}.csv"
    if stage == "develop":
        records = prior
    else:
        records, _ = base.outcomes(path, audit["holdout_start_year"], 9999)
        for key in records.keys() & prior.keys():
            records.pop(key)
    columns, inputs, population, _ = base.feature_rows(records, audit["feature_prefixes"])
    if list(columns) != frozen["features"]:
        raise ValueError("financial features differ from the audit baseline")
    texts = narratives(path, population, archive)
    labels = np.array([item.label for item in population])
    years = np.array([item.year for item in population])
    baseline = joblib.load(base.BUNDLE)[frozen["selected"]]
    return audit, archive, baseline, columns, inputs, population, texts, labels, years


def develop(spec):
    audit, archive, baseline, columns, inputs, population, texts, labels, years = prepare(spec, "develop")
    fit = years <= audit["fit_end_year"]
    fit_text = fit & np.array([bool(text) for text in texts])
    if set(labels[fit_text]) != {0, 1}:
        raise ValueError("matched development input needs both labels to fit the narrative scorer")
    ratio = make_pipeline(SimpleImputer(strategy="median", keep_empty_features=True),
                          candidate_models()["balanced_regularized_tree"])
    ratio.fit(inputs[fit][:, numeric_indices(columns)], labels[fit])
    text = make_pipeline(TfidfVectorizer(ngram_range=(1, 2), min_df=5, max_features=40_000, sublinear_tf=True),
                         LogisticRegression(C=0.5, max_iter=1000, class_weight="balanced"))
    counts = Counter(item.cik for item, keep in zip(population, fit_text, strict=True) if keep)
    issuer_weights = np.array([1 / np.sqrt(counts[item.cik]) for item, keep in zip(population, fit_text, strict=True) if keep])
    text.fit(texts[fit_text], labels[fit_text], logisticregression__sample_weight=issuer_weights / issuer_weights.mean())
    models = {"ratios": ratio, "narrative": text}
    predictions = predict(models, baseline, columns, inputs[~fit], texts[~fit], years[~fit], spec["narrative_weights"])
    result = {name: {"prediction_sha256": sha256(scores.tobytes()).hexdigest(),
                     **summarize(labels[~fit], scores, years[~fit], spec["review_fraction"])} for name, scores in predictions.items()}

    def precedence(name):
        row = result[name]
        return (min(part["recall_on_known_positives"] for part in row["by_year"].values()),
                row["annual_quota_total"]["hit"], row["pooled"]["average_precision_labeled"])

    selected = max((name for name in result if name != "frozen_financial"), key=precedence)
    state = {"inputs": provenance(archive), "selected": selected, "dev_narratives": int(np.count_nonzero(texts[~fit])),
             "fit_narratives": int(fit_text.sum()), "fit_records": int(fit.sum()), "candidates": result}
    CACHE.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=CACHE) as folder:
        stage = Path(folder) / BUNDLE.name
        joblib.dump(models, stage)
        if LOCK.exists():
            prior = read_json(LOCK)
            bundle_hash = prior.pop("bundle_sha256")
            if prior != state:
                raise ValueError("development inputs or predictions differ from the frozen run")
            if BUNDLE.exists() and digest(BUNDLE) == bundle_hash:
                print(f"Audit development reproduced: {selected}")
                return
        state["bundle_sha256"] = digest(stage)
        stage.replace(BUNDLE)
        write_json(LOCK, state)
    print(f"Audit development selected: {selected}")


def replay(spec):
    state = read_json(LOCK)
    if provenance(base.ROOT / spec["narratives_archive"]) != state["inputs"] or digest(BUNDLE) != state["bundle_sha256"]:
        raise ValueError("robustness experiment differs from its development freeze")
    _, _, baseline, columns, x, population, texts, labels, years = prepare(spec, "replay")
    values = predict(joblib.load(BUNDLE), baseline, columns, x, texts, years, spec["narrative_weights"])
    selected = state["selected"]
    write_json(REPORT, {"selected": selected, "holdout_type": spec["holdout_evidence"], "development_sha256": digest(LOCK),
                        "review_fraction": spec["review_fraction"], "records": len(population),
                        "narratives": int(np.count_nonzero(texts)), "comparisons": {
                            name: summarize(labels, values[name], years, spec["review_fraction"])
                            for name in dict.fromkeys(("frozen_financial", selected))
                        }})
    print(f"Audit replay: {REPORT.relative_to(base.ROOT)}")


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("develop", "replay"))
    args = parser.parse_args()
    spec = read_json(PROTOCOL)
    with threadpool_limits(limits=1):
        (develop if args.command == "develop" else replay)(spec)


if __name__ == "__main__":
    main()
