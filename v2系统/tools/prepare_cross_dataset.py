"""Download and standardize the registered EIA and USGS daily replay inputs."""

from argparse import ArgumentParser
from collections import defaultdict
import csv
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
import json
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

from metricpilot_v2.config import load_config, project_root, resolve_project_path


ROOT = project_root()
PROTOCOL = ROOT / "configs/cross_dataset/protocol.json"
FREEZE = ROOT / "docs/CROSS_DATASET_FREEZE.json"
RAW = ROOT / "data/raw/cross_dataset"
DAY = timedelta(days=1)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def raw_path(file):
    return resolve_project_path(ROOT, (RAW.relative_to(ROOT) / file).as_posix(), "raw source")


def fetch(path, url):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as staging:
        with urlopen(url, timeout=90) as response:
            shutil.copyfileobj(response, staging)
        staging.close()
        Path(staging.name).replace(path)


def eia_values(paths, entities, start, end):
    """Integrate reported hourly MW over complete UTC days, in MWh."""
    hourly = defaultdict(dict)
    for path in paths:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                entity = row["Balancing Authority"]
                if entity not in entities:
                    continue
                ending = datetime.strptime(row["UTC Time at End of Hour"], "%m/%d/%Y %I:%M:%S %p")
                if ending.minute or ending.second:
                    raise ValueError(f"{path.name}: non-hourly timestamp {ending}")
                hour = ending - timedelta(hours=1)
                day = hour.date()
                if not start <= day <= end:
                    continue
                values = hourly[day, entity]
                if hour.hour in values:
                    raise ValueError(f"{path.name}: duplicate UTC hour for {entity} at {hour}")
                raw = row["Demand (MW)"].strip().replace(",", "")
                values[hour.hour] = int(raw) if raw else None
    return {
        key: sum(values.values()) for key, values in hourly.items()
        if len(values) == 24 and all(value is not None and value > 0 for value in values.values())
    }


def usgs_values(paths, entities, start, end):
    values = {}
    for path, entity in zip(paths, entities, strict=True):
        seen = set()
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                if (row["monitoring_location_id"], row["parameter_code"], row["statistic_id"],
                    row["unit_of_measure"]) != (f"USGS-{entity}", "00060", "00003", "ft^3/s"):
                    raise ValueError(f"{path.name}: unexpected gauge, parameter, statistic or unit")
                day = date.fromisoformat(row["time"])
                if day in seen or not start <= day <= end:
                    raise ValueError(f"{path.name}: duplicate or out-of-range date {day}")
                seen.add(day)
                raw = row["value"].strip()
                if not raw or row["approval_status"] != "Approved":
                    continue
                value = Decimal(raw)
                if not value.is_finite() or value < 0:
                    raise ValueError(f"{path.name}: invalid discharge on {day}")
                values[day, entity] = value
    return values


def write_daily(path, values, entities, start, end, availability_hour):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=path.parent,
                            delete_on_close=False) as staging:
        columns = ["date", "entity", "value"]
        if availability_hour is not None:
            columns.append("available_at")
        writer = csv.writer(staging, lineterminator="\n")
        writer.writerow(columns)
        for offset in range((end - start).days + 1):
            day = start + offset * DAY
            arrival = [] if availability_hour is None else [
                datetime.combine(day + DAY, time(hour=availability_hour, tzinfo=UTC)).isoformat()
            ]
            for entity in entities:
                writer.writerow([day, entity, values.get((day, entity), ""), *arrival])
        staging.close()
        Path(staging.name).replace(path)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true", help="fetch any raw archive absent locally")
    args = parser.parse_args()
    protocol = read_json(PROTOCOL)
    start = date.fromisoformat(protocol["fit_start"])
    end = date.fromisoformat(protocol["evaluation_end"])
    for name, registration in protocol["datasets"].items():
        config = load_config(ROOT / registration["config"])
        entities = config.dataset.entities
        downloads = registration["downloads"]
        files = sorted(downloads) if name == "eia930_daily_demand" else [f"{entity}.csv" for entity in entities]
        paths = [raw_path(file) for file in files]
        for file, path in zip(files, paths, strict=True):
            if not path.exists():
                if not args.download:
                    parser.error(f"missing {path.relative_to(ROOT)}; use --download or restore the archived source")
                fetch(path, downloads[file])
        convert = eia_values if name == "eia930_daily_demand" else usgs_values
        values = convert(paths, entities, start, end)
        if {entity for _, entity in values} != set(entities):
            raise ValueError(f"{name}: at least one registered series contains no eligible days")
        write_daily(config.input_path, values, entities, start, end, registration.get("availability_utc_hour_next_day"))
        total = len(entities) * ((end - start).days + 1)
        print(f"{name}: {len(values)}/{total} observed series-days")


if __name__ == "__main__":
    main()
