"""Standardize the registered confirmation archives without scoring them."""

import csv
from datetime import date
from hashlib import file_digest
from io import TextIOWrapper
import json
from zipfile import ZipFile

from metricpilot_v2.config import load_config, project_root


ROOT = project_root()
REGISTRY = ROOT / "configs/confirmation/s8_protocol.json"
TRANSIT_COLUMNS = {
    "cta_daily_boardings": {"date": "service_date", "bus": "bus", "rail": "rail_boardings", "total": "total_rides"},
    "mta_daily_ridership": {
        "date": "date", "subway": "subways_total_estimated_ridership", "bus": "buses_total_estimated_ridersip",
    },
}


def count(value):
    number = int(value)
    if number < 0:
        raise ValueError("negative source count")
    return number


def transit(path, columns):
    with path.open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        rows = []
        dates = set()
        for raw in reader:
            day = date.fromisoformat(raw[columns["date"]][:10])
            if day in dates:
                raise ValueError(f"duplicate service day in {path.name}: {day}")
            dates.add(day)
            row = {"date": day, **{name: count(raw[key]) if raw[key].strip() else ""
                                   for name, key in columns.items() if name != "date"}}
            if "total" in row and all(row[key] != "" for key in ("total", "rail", "bus")):
                if row["total"] != row["rail"] + row["bus"]:
                    raise ValueError(f"CTA boardings do not reconcile on {day}")
            rows.append(row)
    return sorted(rows, key=lambda row: row["date"])


def walmart(path, stores, start, end, expected_md5):
    with path.open("rb") as stream:
        if file_digest(stream, "md5").hexdigest() != expected_md5:
            raise ValueError("Walmart archive differs from the registered deposit")
    with ZipFile(path) as archive:
        with TextIOWrapper(archive.open("calendar.csv"), encoding="utf-8-sig", newline="") as stream:
            days = sorted((date.fromisoformat(row["date"]), row["d"]) for row in csv.DictReader(stream)
                          if start.isoformat() <= row["date"] <= end.isoformat())
        if len({day for day, _ in days}) != (end - start).days + 1 or len({key for _, key in days}) != len(days):
            raise ValueError("missing or duplicated M5 calendar dates")
        totals = {store: [0] * len(days) for store in stores}
        items = {store: set() for store in stores}
        with TextIOWrapper(archive.open("sales_train_evaluation.csv"), encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream)
            header = next(reader)
            store_col, item_col = header.index("store_id"), header.index("item_id")
            index = [header.index(key) for _, key in days]
            for row in reader:
                store = row[store_col]
                if store not in totals:
                    continue
                item = row[item_col]
                if item in items[store]:
                    raise ValueError(f"duplicate M5 product in {store}: {item}")
                items[store].add(item)
                for i, position in enumerate(index):
                    totals[store][i] += count(row[position])
    if any(len(products) != 3049 for products in items.values()):
        raise ValueError("expected the full registered M5 product catalog in each selected store")
    return [{"date": day, "store": store, "units": totals[store][i]}
            for i, (day, _) in enumerate(days) for store in stores]


def main():
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    for name, source in registry["confirmation_sources"].items():
        config = load_config(ROOT / source["config"])
        start, end = map(date.fromisoformat, (source["fit_start"], source["confirmation_end"]))
        raw = ROOT / source["source_file"]
        if name in TRANSIT_COLUMNS:
            rows = transit(raw, TRANSIT_COLUMNS[name])
        else:
            rows = walmart(raw, config.dataset.entities, start, end, source["source_md5"])
        business_days = {row["date"] for row in rows}
        if not business_days or min(business_days) != start or max(business_days) != end:
            raise ValueError(f"{name} does not cover the registered dates")
        config.input_path.parent.mkdir(parents=True, exist_ok=True)
        with config.input_path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, rows[0], lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
        print(f"{name}: {len(rows)} rows, {len(business_days)} business days")


if __name__ == "__main__":
    main()
