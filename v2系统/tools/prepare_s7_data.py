"""Prepare the two preregistered UCI archives as mapped daily CSV sources."""

from collections import Counter, defaultdict
import csv
from datetime import date, datetime
from hashlib import file_digest
import io
import json
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZipFile

from metricpilot_v2.config import project_root


SOURCES = {
    "uci_bike_sharing": ("uci_275.zip", "day.csv", "utf-8"),
    "uci_seoul_bike": ("uci_560.zip", "SeoulBikeData.csv", "cp1252"),
}


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def nonnegative(text):
    value = int(text)
    if value < 0:
        raise ValueError("negative bicycle count")
    return value


def washington(rows):
    days = {}
    for row in rows:
        day = date.fromisoformat(row["dteday"])
        casual, registered, total = (nonnegative(row[key]) for key in ("casual", "registered", "cnt"))
        if day in days or total != casual + registered:
            raise ValueError(f"duplicate day or inconsistent total at {day}")
        days[day] = (total, casual, registered)
    return ("date", "total", "casual", "registered"), [(day, *days[day]) for day in sorted(days)], {}


def seoul(rows):
    days = defaultdict(dict)
    for row in rows:
        day = datetime.strptime(row["Date"], "%d/%m/%Y").date()
        hour = int(row["Hour"])
        functioning = row["Functioning Day"]
        if not 0 <= hour <= 23 or hour in days[day] or functioning not in ("Yes", "No"):
            raise ValueError(f"invalid or duplicate hour at {day} {hour}")
        days[day][hour] = nonnegative(row["Rented Bike Count"]), functioning
    output, quality = [], Counter()
    for day, hours in sorted(days.items()):
        total = sum(value for value, _ in hours.values())
        states = {state for _, state in hours.values()}
        if len(hours) != 24:
            status = "partial"
            quality["incomplete_hour_span"] += 1
        elif states == {"No"}:
            if total:
                raise ValueError(f"non-functioning hours report rentals at {day}")
            status, total = "non_trading", None
        elif states == {"Yes"}:
            status = "observed"
        else:
            status = "partial"
            quality["mixed_functioning_day"] += 1
        output.append((day, total, status))
        quality[status] += 1
    return ("date", "rentals", "quality"), output, dict(quality)


def prepare(root: Path):
    registry = json.loads((root / "configs/datasets/registry.json").read_text())
    result = {}
    for spec in registry["datasets"]:
        name = spec["dataset_id"]
        if name not in SOURCES:
            continue
        archive_name, member, encoding = SOURCES[name]
        raw = root / "data/raw" / name
        raw.mkdir(parents=True, exist_ok=True)
        archive = raw / archive_name
        if not archive.exists():
            with urlopen(spec["download_url"], timeout=45) as response:
                content = response.read(5_000_001)
            if len(content) > 5_000_000:
                raise ValueError("unexpected archive size")
            with ZipFile(io.BytesIO(content)) as package:
                package.getinfo(member)
            archive.write_bytes(content)
        with ZipFile(archive) as package:
            original = package.read(member)
        (raw / member).write_bytes(original)
        rows = tuple(csv.DictReader(io.StringIO(original.decode(encoding), newline="")))
        columns, daily, quality = washington(rows) if name == "uci_bike_sharing" else seoul(rows)
        first, last = daily[0][0], daily[-1][0]
        if len(daily) != (last - first).days + 1:
            raise ValueError(f"unexpected missing date in {name}")
        for start, end in spec["split_dates_inclusive"].values():
            if not first <= date.fromisoformat(start) <= date.fromisoformat(end) <= last:
                raise ValueError(f"preregistered split exceeds source date coverage for {name}")
        derived = root / "data/processed" / f"{name}_daily.csv"
        derived.parent.mkdir(parents=True, exist_ok=True)
        with derived.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow(columns)
            writer.writerows(daily)
        result[name] = {
            "source_url": spec["source_url"], "download_url": spec["download_url"], "doi": spec["doi"],
            "license": spec["license"], "attribution": spec["attribution"], "archive_sha256": digest(archive),
            "raw_csv_sha256": digest(raw / member), "daily_csv_sha256": digest(derived),
            "input_rows": len(rows), "daily_rows": len(daily), "encoding": encoding,
            "daily_start": first.isoformat(), "daily_end": last.isoformat(),
            "daily_path": derived.relative_to(root).as_posix(), "quality_counts": quality,
        }
    return result


if __name__ == "__main__":
    print(json.dumps(prepare(project_root()), indent=2, ensure_ascii=False))
