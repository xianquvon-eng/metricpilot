"""Aggregate business records into visible behavior metrics and separate outcome counts."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
import csv
from datetime import date, datetime
from io import TextIOWrapper
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from metricpilot_v2.config import resolve_project_path

from tools.prepare_cross_dataset import DAY, ROOT, fetch, read_json


PROTOCOL = ROOT / "configs/business_risk/protocol.json"
RAW = "data/raw/business_risk"
DAILY = "data/processed/business_risk"


def path_in(directory, filename):
    return resolve_project_path(ROOT, f"{directory}/{filename}", "business experiment path")


def raw_path(registration):
    return path_in(RAW, registration["archive"])


def features_path(dataset):
    return path_in(DAILY, f"{dataset}_features.csv")


def outcomes_path(dataset):
    return path_in(DAILY, f"{dataset}_outcomes.csv")


def csv_rows(archive, member):
    with TextIOWrapper(archive.open(member), encoding="utf-8-sig", newline="") as stream:
        yield from csv.DictReader(stream)


def binary(raw):
    if raw not in ("0", "1"):
        raise ValueError("expected a binary fraud label")
    return int(raw)


def ecommerce(archive, spec):
    for row in csv_rows(archive, "Fraud_Data.csv"):
        purchase = datetime.fromisoformat(row["purchase_time"])
        signup = datetime.fromisoformat(row["signup_time"])
        seconds = (purchase - signup).total_seconds()
        if seconds < 0:
            raise ValueError("purchase precedes signup")
        yield purchase.date(), row["source"], seconds <= spec["rapid_purchase_seconds"], binary(row["class"])


def olist(archive, spec):
    states = {}
    for row in csv_rows(archive, "olist_customers_dataset.csv"):
        customer = row["customer_id"]
        if customer in states or not row["customer_state"]:
            raise ValueError("expected one customer state per customer ID")
        states[customer] = row["customer_state"]
    seen = set()
    for row in csv_rows(archive, "olist_orders_dataset.csv"):
        order = row["order_id"]
        if order in seen:
            raise ValueError("duplicate Olist order")
        seen.add(order)
        purchase_time = datetime.fromisoformat(row["order_purchase_timestamp"])
        purchase = purchase_time.date()
        promised = datetime.fromisoformat(row["order_estimated_delivery_date"]).date()
        if not 0 <= (promised - purchase).days <= spec["maximum_promised_days"]:
            continue
        approved = row["order_approved_at"]
        pending = not approved or datetime.fromisoformat(approved).date() > purchase
        delivered = row["order_delivered_customer_date"]
        actual = datetime.fromisoformat(delivered).date() if delivered else None
        late = actual is None or actual > promised
        if actual is not None and actual < purchase:
            late = None
        region = "SP" if states[row["customer_id"]] == "SP" else "other_states"
        yield purchase, region, pending, late


def banksim(archive, spec):
    start = date.fromisoformat(spec["fit_start"])
    for row in csv_rows(archive, "bs140513_032310.csv"):
        day = start + int(row["step"]) * DAY
        category = row["category"].strip("'")
        entity = "essentials" if category in ("es_transportation", "es_food") else "other_merchant_categories"
        yield day, entity, float(row["amount"]) >= spec["high_value_amount"], binary(row["fraud"])


def aggregate(records, entities, start, end):
    features, outcomes = defaultdict(Counter), defaultdict(Counter)
    for day, entity, signal, outcome in records:
        if not start <= day <= end:
            continue
        if entity not in entities:
            raise ValueError(f"unexpected experimental cohort {entity}")
        features[day, entity]["volume"] += 1
        features[day, entity]["signal"] += signal
        if outcome is not None:
            outcomes[day, entity]["labeled"] += 1
            outcomes[day, entity]["events"] += outcome
    return features, outcomes


def write_rows(path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as directory:
        staging = Path(directory) / "dataset.csv"
        with staging.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow(header)
            writer.writerows(rows)
        staging.replace(path)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true", help="fetch missing publisher ZIP files")
    args = parser.parse_args()
    experiment = read_json(PROTOCOL)
    readers = {"fraud_ecommerce": ecommerce, "olist_fulfillment": olist, "banksim_payments": banksim}
    for name, spec in experiment["datasets"].items():
        source = raw_path(spec)
        if not source.exists():
            if not args.download:
                parser.error(f"archive missing: {source.relative_to(ROOT)}; use --download or restore the original archive")
            fetch(source, spec["download"])
        start, end = map(date.fromisoformat, (spec["fit_start"], spec["test_end"]))
        with ZipFile(source) as archive:
            features, outcomes = aggregate(readers[name](archive, spec), spec["entities"], start, end)
        days = sorted(features)
        if {entity for _, entity in days} != set(spec["entities"]):
            raise ValueError(f"missing registered cohort in {name}")
        minimum = experiment["min_daily_records"]
        write_rows(features_path(name), ["date", "entity", "volume", "signal", "signal_base"], (
            (day, entity, counts["volume"], counts["signal"], counts["volume"])
            if counts["volume"] >= minimum else (day, entity, counts["volume"], "", "")
            for (day, entity), counts in sorted(features.items())
        ))
        write_rows(outcomes_path(name), ["date", "entity", "labeled", "events"], (
            (day, entity, outcomes[day, entity]["labeled"], outcomes[day, entity]["events"]) for day, entity in days
        ))
        print(f"{name}: {sum(counts['volume'] for counts in features.values())} input records over {len(days)} cohort-days")


if __name__ == "__main__":
    main()
