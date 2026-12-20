"""Turns raw MOTIS itineraries into compact results with delays and transfer ratings."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

BERLIN = ZoneInfo("Europe/Berlin")
COMFORTABLE_MARGIN = 5
WALKING_SPEED = 1.5  # m/s, brisk

LOCAL_MODES = ("REGIONAL_FAST_RAIL", "REGIONAL_RAIL", "SUBURBAN", "SUBWAY", "TRAM", "BUS", "FERRY")
TRAIN_MODES = ("HIGHSPEED_RAIL", "LONG_DISTANCE", "NIGHT_RAIL", *LOCAL_MODES)

# Operators that appear as regional trains but do not accept the Deutschlandticket.
_NO_DEUTSCHLANDTICKET = re.compile(r"westbahn|flix|thalys|eurostar", re.IGNORECASE)
_FLIXTRAIN = re.compile(r"flix", re.IGNORECASE)
_LIVE_REASONS = {"OBSERVED", "PROPAGATED", "PREDICTED"}

Json = dict[str, Any]


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def local(value: str, tz: str | None = None) -> str:
    return parse_time(value).astimezone(ZoneInfo(tz) if tz else BERLIN).strftime("%Y-%m-%dT%H:%M")


def minutes(start: datetime, end: datetime) -> int:
    return int((end - start).total_seconds() // 60)


def is_ride(leg: Json) -> bool:
    return bool(leg.get("tripId"))


def is_cancelled(leg: Json) -> bool:
    return bool(leg.get("cancelled") or leg["from"].get("cancelled") or leg["to"].get("cancelled"))


def train_number(short_name: str | None) -> str:
    digits = re.findall(r"\d+", short_name or "")
    return digits[-1].lstrip("0") if digits else ""


def train_name(item: Json) -> str:
    """Line name; trains that only carry a brand ("Intercity") get their number appended."""
    name = item.get("displayName") or item.get("routeShortName") or ""
    number = train_number(item.get("tripShortName"))
    return f"{name} {number}".strip() if number and not re.search(r"\d", name) else name


def stop_time(stop: Json, event: str, real_time: bool) -> Json | None:
    """`event` is "arrival" or "departure". Without live data only the timetable time is given."""
    expected = stop.get(event)
    planned = stop.get(f"scheduled{event.capitalize()}") or expected
    if not planned:
        return None
    result: Json = {"planned": local(planned, stop.get("tz"))}
    reason = stop.get(f"{event}TimestampReason")
    live = reason in _LIVE_REASONS if reason else real_time
    if live and expected:
        result["expected"] = local(expected, stop.get("tz"))
        result["delay_min"] = minutes(parse_time(planned), parse_time(expected))
    result["live"] = live
    return result


def platform(stop: Json) -> Json:
    track, planned = stop.get("track"), stop.get("scheduledTrack")
    result: Json = {}
    if track or planned:
        result["platform"] = track or planned
    if track and planned and track != planned:
        result["platform_planned"] = planned
    return result


def alert_texts(alerts: Iterable[Json], limit: int = 4) -> list[str]:
    texts: list[str] = []
    for alert in alerts:
        head = " ".join((alert.get("headerText") or "").split())
        body = " ".join((alert.get("descriptionText") or "").split())
        text = f"{head}: {body}" if head and body and not body.startswith(head) else body or head
        text = text if len(text) <= 300 else text[:300] + " …"
        if text and text not in texts:
            texts.append(text)
    return texts[:limit]


def stop_view(stop: Json, event: str, real_time: bool) -> Json:
    return {"station": stop["name"], **(stop_time(stop, event, real_time) or {}), **platform(stop)}


def leg_view(leg: Json) -> Json:
    live = bool(leg.get("realTime"))
    view: Json = {
        "train": train_name(leg),
        "direction": leg.get("headsign"),
        "operator": leg.get("agencyName"),
        "from": stop_view(leg["from"], "departure", live),
        "to": stop_view(leg["to"], "arrival", live),
    }
    if is_cancelled(leg):
        view["cancelled"] = True
    if leg.get("reservation") == "COMPULSORY":
        view["reservation_required"] = True
    alerts = alert_texts([*(leg.get("alerts") or ()), *(leg["from"].get("alerts") or ()), *(leg["to"].get("alerts") or ())])
    if alerts:
        view["alerts"] = alerts
    return view


def rate_transfer(gap: int, allowance: int, distance: float = 0) -> str:
    """Rate a change of trains.

    `allowance` is the timetable's minimum transfer time, which is generous: a shorter gap is risky
    but often still works. Only a negative gap or an impossible walk counts as missed.
    """
    if gap < 0 or gap * 60 < distance / WALKING_SPEED:
        return "missed"
    margin = gap - allowance
    if margin < 0:
        return "at_risk"
    return "comfortable" if margin >= COMFORTABLE_MARGIN else "tight"


def _next_alternative(leg: Json, arrival: datetime, allowance: int, distance: float) -> Json | None:
    """The first later train that can still be caught after arriving at `arrival`."""
    departure = parse_time(leg["from"].get("scheduledDeparture") or leg["startTime"])
    later = [
        ride
        for option in leg.get("alternatives") or ()
        for ride in option
        if is_ride(ride) and not is_cancelled(ride)
        and parse_time(ride["from"].get("scheduledDeparture") or ride["startTime"]) > departure
    ]
    for ride in sorted(later, key=lambda r: parse_time(r["startTime"])):
        rating = rate_transfer(minutes(arrival, parse_time(ride["startTime"])), allowance, distance)
        if rating != "missed":
            break
    else:
        return None
    return {
        "train": train_name(ride),
        "rating": rating,
        "departure": local(ride["startTime"], ride["from"].get("tz")),
        "arrival": local(ride["endTime"], ride["to"].get("tz")),
        "to": ride["to"]["name"],
    }


def transfers(legs: list[Json]) -> list[Json]:
    result = []
    previous: Json | None = None
    allowance, distance = 0, 0.0
    for leg in legs:
        if not is_ride(leg):
            allowance += round(leg["duration"] / 60)
            distance += leg.get("distance") or 0
            continue
        if previous:
            arrival = parse_time(previous["endTime"])
            gap = minutes(arrival, parse_time(leg["startTime"]))
            rating = "cancelled" if is_cancelled(previous) or is_cancelled(leg) else rate_transfer(gap, allowance, distance)
            view: Json = {
                "at": previous["to"]["name"],
                "from_train": train_name(previous),
                "to_train": train_name(leg),
                "gap_min": gap,
                "min_transfer_min": allowance,
                "rating": rating,
            }
            if leg["from"]["name"] != previous["to"]["name"]:
                view["walk_to"] = leg["from"]["name"]
            if distance:
                view["walk_m"] = round(distance)
            if rating not in ("comfortable", "tight"):
                if alternative := _next_alternative(leg, arrival, allowance, distance):
                    view["next_alternative"] = alternative
            result.append(view)
        previous, allowance, distance = leg, 0, 0.0
    return result


def walks(legs: list[Json]) -> Json:
    """Walking minutes before the first and after the last ride (door-to-door trips only)."""
    result: Json = {}
    for key, leg in (("walk_to_first_station_min", legs[0]), ("walk_from_last_station_min", legs[-1])):
        if not is_ride(leg) and leg["duration"] >= 60:
            result[key] = round(leg["duration"] / 60)
    return result


def trip_view(itinerary: Json) -> Json:
    """Compact form of an itinerary that contains at least one ride."""
    legs = itinerary["legs"]
    rides = [leg for leg in legs if is_ride(leg)]
    first, last = rides[0], rides[-1]
    changes = transfers(legs)
    view: Json = {
        "departure": stop_time(first["from"], "departure", bool(first.get("realTime"))),
        "arrival": stop_time(last["to"], "arrival", bool(last.get("realTime"))),
        "duration_min": round(itinerary["duration"] / 60),
        "changes": len(changes),
        **walks(legs),
        "legs": [leg_view(leg) for leg in rides],
    }
    if changes:
        view["transfers"] = changes
    if any(is_cancelled(leg) for leg in rides):
        view["status"] = "cancelled"
    elif any(change["rating"] == "missed" for change in changes):
        view["status"] = "connection_missed"
    elif any(change["rating"] == "at_risk" for change in changes):
        view["status"] = "connection_at_risk"
    if any(_FLIXTRAIN.search(leg.get("agencyName") or "") for leg in rides):
        view["note"] = "Uses FlixTrain or FlixBus, which bahn.de may not sell."
    return view


def deutschlandticket_ok(itinerary: Json) -> bool:
    return all(
        leg["mode"] in LOCAL_MODES and not _NO_DEUTSCHLANDTICKET.search(leg.get("agencyName") or "")
        for leg in itinerary["legs"]
        if is_ride(leg)
    )
