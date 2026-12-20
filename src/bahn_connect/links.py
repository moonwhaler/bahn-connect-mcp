"""Prefilled connection search on bahn.de and in the DB Navigator app."""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from importlib.resources import files
from typing import Any
from urllib.parse import quote, urlencode

from .places import distance_m, tokens

SEARCH_URL = "https://www.bahn.de/buchung/fahrplan/suche"
APP_URL = "https://www.bahn.de/buchung/start"  # phones open this path in DB Navigator if it is installed
MAX_DISTANCE_M = 600


@dataclass(frozen=True)
class DbStation:
    """A station as bahn.de knows it. `eva` is its DB station number."""

    eva: int
    name: str
    lat: float
    lon: float

    @property
    def location_id(self) -> str:
        return f"A=1@O={self.name}@X={round(self.lon * 1e6)}@Y={round(self.lat * 1e6)}@U=80@L={self.eva}@B=1@"


@cache
def _stations() -> dict[tuple[int, int], list[DbStation]]:
    """All stations, grouped by cells of 0.01 degrees."""
    cells: dict[tuple[int, int], list[DbStation]] = {}
    with (files(__package__) / "data/stations.csv").open(encoding="utf-8") as file:
        for row in csv.DictReader(file):
            station = DbStation(int(row["eva"]), row["name"], float(row["lat"]), float(row["lon"]))
            cells.setdefault(_cell(station.lat, station.lon), []).append(station)
    return cells


def _cell(lat: float, lon: float) -> tuple[int, int]:
    return math.floor(lat * 100), math.floor(lon * 100)


def db_station(stop: dict[str, Any]) -> DbStation | None:
    """The DB station at a MOTIS stop: the best name match nearby, then the closest."""
    row, column = _cell(stop["lat"], stop["lon"])
    name = tokens(stop["name"])
    nearby = [
        (-len(name & tokens(station.name)), distance, station.eva, station)
        for r in (row - 1, row, row + 1)
        for c in (column - 1, column, column + 1)
        for station in _stations().get((r, c), ())
        if (distance := distance_m(stop["lat"], stop["lon"], station.lat, station.lon)) < MAX_DISTANCE_M
    ]
    return min(nearby)[-1] if nearby else None


def search_links(origin: dict[str, Any], destination: dict[str, Any], when: datetime) -> dict[str, str]:
    """One adult, 2nd class, no BahnCard. Only the empty search page if bahn.de does not know a stop."""
    start, end = db_station(origin), db_station(destination)
    if not start or not end:
        return {"bahn_de_url": SEARCH_URL}
    fields = {
        "sts": "true",
        "so": start.name,
        "zo": end.name,
        "kl": "2",
        "r": "13:16:KLASSENLOS:1",
        "soid": start.location_id,
        "zoid": end.location_id,
        "sot": "ST",
        "zot": "ST",
        "soei": start.eva,
        "zoei": end.eva,
        "hd": when.strftime("%Y-%m-%dT%H:%M:%S"),
        "hza": "D",
        "hz": "[]",
        "ar": "false",
        "s": "true",
        "d": "false",
        "vm": "00,01,02,03,04,05,06,07,08,09",
        "fm": "false",
        "bp": "false",
    }
    search = urlencode(fields, quote_via=quote, safe=":,")
    return {"bahn_de_url": f"{SEARCH_URL}#{search}", "db_navigator_url": f"{APP_URL}#{search}"}
