import csv
from datetime import date, datetime, timedelta

import pytest

from tools.prepare_cross_dataset import eia_values


def test_eia_utc_day_includes_midnight_ending_hour_and_excludes_incomplete_days(tmp_path):
    source = tmp_path / "balance.csv"
    midnight = datetime(2024, 3, 10)
    with source.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["Balancing Authority", "UTC Time at End of Hour", "Demand (MW)", "Demand (MW) (Adjusted)"])
        for hour in range(1, 49):
            ending = (midnight + timedelta(hours=hour)).strftime("%m/%d/%Y %I:%M:%S %p")
            writer.writerow(["ERCO", ending, "" if hour == 25 else hour, 100])
    daily = eia_values([source], ("ERCO",), midnight.date(), date(2024, 3, 11))
    assert daily == {(midnight.date(), "ERCO"): sum(range(1, 25))}


def test_eia_rejects_duplicate_utc_hours_across_archives(tmp_path):
    first = tmp_path / "first.csv"
    second = tmp_path / "second.csv"
    content = 'Balancing Authority,UTC Time at End of Hour,Demand (MW)\nERCO,03/10/2024 01:00:00 AM,100\n'
    first.write_text(content, encoding="utf-8")
    second.write_text(content, encoding="utf-8")
    day = date(2024, 3, 10)
    with pytest.raises(ValueError, match="duplicate UTC hour"):
        eia_values([first, second], ("ERCO",), day, day)
