"""Station boards and finding a single train by its number."""

from __future__ import annotations

import re
import time
from datetime import date, datetime
from typing import Any, Literal

from .journeys import (
    BERLIN,
    Json,
    alert_texts,
    is_cancelled,
    parse_time,
    platform,
    stop_time,
    train_name,
    train_number,
)
from .motis import Motis
from .places import Place, PlaceResolver, tokens

TrainType = Literal["long_distance", "regional", "suburban", "local"]
TYPE_MODES: dict[str, tuple[str, ...]] = {
    "long_distance": ("HIGHSPEED_RAIL", "LONG_DISTANCE", "NIGHT_RAIL"),
    "regional": ("REGIONAL_FAST_RAIL", "REGIONAL_RAIL"),
    "suburban": ("SUBURBAN",),
    "local": ("SUBWAY", "TRAM", "BUS", "FERRY"),
}
DEFAULT_TYPES: tuple[TrainType, ...] = ("long_distance", "regional", "suburban")

# Ordered by how many trains each one adds; together they see about 93 % of German long-distance trains.
HUBS = (
    "Frankfurt (Main) Hbf", "Berlin Hbf", "München Hbf", "Köln Hbf", "Hannover Hbf", "Stuttgart Hbf", "Leipzig Hbf",
    "Hamburg Hbf",
)
HUB_TTL = 6 * 3600

_LONG_DISTANCE = re.compile(r"^(ICE|ICD|IC|EC|ECE|EN|NJ|RJ|RJX|TGV|FLX|EST|ES|D)(?=\d|$)")


def modes_for(types: list[TrainType] | tuple[TrainType, ...]) -> list[str]:
    return [mode for kind in types for mode in TYPE_MODES[kind]]


def normalize_train(text: str) -> str:
    """"ice  521" -> "ICE521", "RE7 (17413)" -> "RE17413"."""
    if numbered := re.fullmatch(r"\s*([A-Za-z]*).*\((\d+)\)\s*", text):
        text = "".join(numbered.groups())
    return re.sub(r"[^A-Z0-9]", "", text.upper())


def train_keys(item: Json) -> set[str]:
    """All names a traveller may use: line ("RE7"), category and number ("RE17410"), number alone."""
    display = item.get("displayName") or item.get("routeShortName") or ""
    number = train_number(item.get("tripShortName")) or train_number(display)
    line = normalize_train(re.sub(r"\(.*?\)", "", display))
    category = re.match(r"[A-Z]*", line)[0]
    return {key for key in (line, f"{category}{number}" if number else "", number) if key}


def is_long_distance(train: str) -> bool:
    return bool(_LONG_DISTANCE.match(train)) or train.isdigit()


def board_key(item: Json) -> tuple[str, str, str | None]:
    """Coupled trains and trains present in two data sets share line, destination and planned time."""
    line = re.split(r"[\s(]", (item.get("displayName") or item.get("routeShortName") or "").lower())[0]
    headsign = re.split(r"[\s,(/]", (item.get("headsign") or "").lower())[0]
    place = item["place"]
    return line, headsign, place.get("scheduledDeparture") or place.get("scheduledArrival")


def deduplicate(items: list[Json]) -> list[Json]:
    def quality(item: Json) -> int:
        return 2 * bool(item.get("realTime")) + bool(item["place"].get("track"))

    best: dict[Any, Json] = {}
    for item in items:
        key = board_key(item)
        if key not in best or quality(item) > quality(best[key]):
            best[key] = item
    return list(best.values())


def board_view(item: Json, arrivals: bool) -> Json:
    event = "arrival" if arrivals else "departure"
    stop = item["place"]
    other_end = (item.get("tripFrom") or {}).get("name") if arrivals else item.get("headsign")
    view: Json = {
        "train": train_name(item),
        ("from" if arrivals else "direction"): other_end,
        **(stop_time(stop, event, bool(item.get("realTime"))) or {}),
        **platform(stop),
    }
    if item.get("cancelled") or item.get("tripCancelled") or stop.get("cancelled"):
        view["cancelled"] = True
    if alerts := alert_texts(stop.get("alerts") or (), limit=2):
        view["alerts"] = alerts
    return view


def board_matches(item: Json, *, line: str | None, direction: str | None, arrivals: bool) -> bool:
    if line and normalize_train(line) not in train_keys(item):
        return False
    if direction:
        far_end = (item.get("tripFrom" if arrivals else "tripTo") or {}).get("name") or ""
        headsign = "" if arrivals else item.get("headsign") or ""
        return tokens(direction) <= tokens(f"{far_end} {headsign}")
    return True


def run_view(trip: Json, now: datetime) -> Json:
    """One train with all stops and where it is now."""
    legs = [leg for leg in trip["legs"] if leg.get("tripId")]
    raw: list[Json] = []
    for leg in legs:
        for stop in (leg["from"], *(leg.get("intermediateStops") or ()), leg["to"]):
            stop = {"realTime": leg.get("realTime"), **stop}
            if raw and raw[-1]["name"] == stop["name"]:  # the train continues under another number
                raw[-1] = {**stop, **raw[-1]}
            else:
                raw.append(stop)
    view: Json = {
        "train": train_name(legs[0]),
        "direction": legs[-1].get("headsign"),
        "operator": legs[0].get("agencyName"),
        "position": _position(raw, now),
        "position_is_live": any(leg.get("realTime") for leg in legs),
        "stops": [_run_stop(stop) for stop in raw],
    }
    if any(is_cancelled(leg) for leg in legs):
        view["cancelled"] = any(leg.get("cancelled") for leg in legs) or "partly"
    if alerts := alert_texts([a for leg in legs for a in leg.get("alerts") or ()], limit=6):
        view["alerts"] = alerts
    return view


def _run_stop(stop: Json) -> Json:
    view: Json = {"station": stop["name"], **platform(stop)}
    for event in ("arrival", "departure"):
        if times := stop_time(stop, event, bool(stop["realTime"])):
            view[event] = times
    if stop.get("cancelled"):
        view["cancelled"] = True
    return view


def _position(stops: list[Json], now: datetime) -> str:
    served = [s for s in stops if not s.get("cancelled")]
    if not served:
        return "does not run"
    for stop in served:
        if stop.get("arrival") and parse_time(stop["arrival"]) > now:
            return f"next stop {stop['name']}" if stop is not served[0] else "not started"
        if stop.get("departure") and parse_time(stop["departure"]) > now:
            return f"at {stop['name']}" if stop is not served[0] else "not started"
    return "arrived"


class TrainFinder:
    """Finds the MOTIS trip ID of a train. Boards of large hubs are indexed per day and reused."""

    def __init__(self, motis: Motis, places: PlaceResolver) -> None:
        self.motis = motis
        self.places = places
        self._hubs: dict[tuple[str, date], tuple[float, dict[str, str]]] = {}

    async def at_station(self, train: str, station: Place, day: date, now: datetime, language: str) -> str | None:
        """The next run of `train` at `station` on `day`, or the last one if all have left."""
        types: tuple[TrainType, ...] = DEFAULT_TYPES if train.startswith("S") else ("long_distance", "regional")
        for arrivals in (False, True):  # a train that ends here is only on the arrivals board
            runs = [
                item for item in await self._day_board(station, day, types, language, arrivals=arrivals)
                if train in train_keys(item)
            ]
            upcoming = [item for item in runs if _board_time(item) >= now]
            if chosen := upcoming[:1] or runs[-1:]:
                return chosen[0]["tripId"]
        return None

    async def at_hubs(self, train: str, day: date, language: str) -> str | None:
        for hub in HUBS:
            if trip_id := (await self._hub_index(hub, day, language)).get(train):
                return trip_id
        return None

    async def _hub_index(self, hub: str, day: date, language: str) -> dict[str, str]:
        cached = self._hubs.get((hub, day))
        if cached and cached[0] > time.monotonic():
            return cached[1]
        station = await self.places.station(hub, language)
        index: dict[str, str] = {}
        for item in await self._day_board(station, day, ("long_distance",), language):
            for key in train_keys(item):
                index.setdefault(key, item["tripId"])
        self._hubs = {k: v for k, v in self._hubs.items() if v[0] > time.monotonic()}
        self._hubs[(hub, day)] = (time.monotonic() + HUB_TTL, index)
        return index

    async def _day_board(
        self, station: Place, day: date, types: tuple[TrainType, ...], language: str, *, arrivals: bool = False
    ) -> list[Json]:
        board = await self.motis.board(
            stopId=station.stop_id,
            time=datetime.combine(day, datetime.min.time(), BERLIN),
            window=86400,
            n=1,  # the minimum; the window decides
            direction="LATER",
            arriveBy=arrivals or None,
            mode=modes_for(types),
            language=language,
        )
        return [item for item in board if _board_day(item) == day]


def _board_time(item: Json) -> datetime:
    place = item["place"]
    return parse_time(place.get("departure") or place["arrival"])


def _board_day(item: Json) -> date:
    place = item["place"]
    planned = place.get("scheduledDeparture") or place.get("scheduledArrival")
    return parse_time(planned).astimezone(BERLIN).date()
