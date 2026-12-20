#!/usr/bin/env python3
"""Rebuild src/bahn_connect/data/stations.csv from the Trainline station list (ODbL).

    python3 scripts/update_stations.py
"""

from __future__ import annotations

import csv
import io
import urllib.request
from pathlib import Path

SOURCE = "https://raw.githubusercontent.com/trainline-eu/stations/master/stations.csv"
TARGET = Path(__file__).resolve().parent.parent / "src/bahn_connect/data/stations.csv"


def main() -> None:
    with urllib.request.urlopen(SOURCE, timeout=120) as response:
        rows = csv.DictReader(io.TextIOWrapper(response, encoding="utf-8"), delimiter=";")
        stations = sorted(
            (int(row["db_id"]), row["name"], row["latitude"], row["longitude"])
            for row in rows
            if row["db_id"] and row["db_is_enabled"] == "t" and row["latitude"]
        )
    TARGET.parent.mkdir(exist_ok=True)
    with TARGET.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(("eva", "name", "lat", "lon"))
        writer.writerows(stations)
    print(f"{len(stations)} stations")


if __name__ == "__main__":
    main()
