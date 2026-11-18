# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["numpy==2.3.5", "scipy==1.16.3", "scikit-learn==1.7.2", "joblib==1.5.2", "threadpoolctl==3.6.0"]
# ///
"""Group frozen audit predictions by the last annual signatory known at period end."""

from collections import defaultdict
import csv
from datetime import datetime, timedelta
from io import TextIOWrapper
from pathlib import Path
from zipfile import ZipFile

import joblib
import numpy as np
from threadpoolctl import threadpool_limits

from validate_audit_risk import BUNDLE, ISSUER_REPORT, LOCK, PROTOCOL, RAW, ROOT, evaluate, feature_rows, fingerprint, outcomes
from validate_payment_risk import digest, read_json, write_json


REPORT = ROOT / "reports/audit_risk/prior_auditor_groups.json"
LOOKBACK = timedelta(days=548)


def form_date(value):
    return datetime.strptime(value.strip().split()[0], "%m/%d/%Y").date() if value.strip() else None


def histories(issuers):
    results = defaultdict(set)
    with ZipFile(RAW / "pcaob_form_ap.zip") as archive:
        with TextIOWrapper(archive.open("FirmFilings.csv"), encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                cik = row["Issuer CIK"].strip()
                if (not cik.isdigit() or int(cik) not in issuers or row["Audit Report Type"] != ISSUER_REPORT
                        or row["Is Multiple Audit Period"] == "1"):
                    continue
                fiscal = form_date(row["Fiscal Period End Date"])
                filed = form_date(row["Filing Date"])
                if fiscal is not None and filed is not None and fiscal < filed and row["Firm ID"].strip():
                    results[int(cik)].add((fiscal, filed, row["Firm ID"]))
    return results


def prior_firm(rows, period, names):
    eligible = [(fiscal, firm) for fiscal, filed, firm in rows
                if period - LOOKBACK <= fiscal < period and filed <= period]
    if not eligible:
        return "unmatched"
    latest = max(fiscal for fiscal, _ in eligible)
    firms = {firm for fiscal, firm in eligible if fiscal == latest}
    if len(firms) != 1:
        return "ambiguous"
    return names.get(firms.pop(), "other_auditor")


def main():
    spec, lock = read_json(PROTOCOL), read_json(LOCK)
    if fingerprint(spec) != lock["inputs"] or digest(BUNDLE) != lock["bundle_sha256"]:
        raise ValueError("audit inputs or model differ from frozen benchmark")
    records, _ = outcomes(RAW / "fsfd_test.csv", spec["holdout_start_year"], 9999)
    prior, _ = outcomes(RAW / "fsfd_train.csv", 0, spec["development_end_year"])
    for key in records.keys() & prior.keys():
        records.pop(key)
    columns, inputs, population, _ = feature_rows(records, spec["feature_prefixes"])
    if list(columns) != lock["features"]:
        raise ValueError("financial features differ from frozen benchmark")
    by_issuer = histories({item.cik for item in population})
    names = spec["firms"]
    firms = np.array([prior_firm(by_issuer[item.cik], datetime.strptime(item.period, "%Y%m%d").date(), names)
                      for item in population])
    labels = np.array([item.label for item in population])
    selected = lock["selected"]
    model = joblib.load(BUNDLE)[selected]
    scores = model.predict_proba(inputs)[:, 1]
    cutoff = lock["models"][selected]["threshold"]
    fraction = spec["review_fraction"]
    groups = {name: firms == name for name in names.values()}
    groups["big_four_total"] = np.isin(firms, tuple(names.values()))
    result = {group: {"issuers": len({item.cik for item, flag in zip(population, mask, strict=True) if flag}),
                      **evaluate(labels[mask], scores[mask], fraction, cutoff)} for group, mask in groups.items()}
    unique, counts = np.unique(firms, return_counts=True)
    write_json(REPORT, {"selected": selected, "analysis_sha256": digest(Path(__file__)),
                       "development_sha256": digest(LOCK), "prior_audit_max_age_days": LOOKBACK.days,
                       "group_assignment_counts": {str(group): int(count) for group, count in zip(unique, counts, strict=True)},
                       "groups": result})
    print(f"Prior auditor groups: {REPORT.relative_to(ROOT)}")


if __name__ == "__main__":
    with threadpool_limits(limits=1):
        main()
