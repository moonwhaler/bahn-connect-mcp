"""Works out where a traveller is during a trip, from the trip's live data."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .journeys import Json, is_cancelled, is_ride, parse_time, train_name

# Before the trip starts, search from a little before the planned departure.
LEAD = timedelta(minutes=30)


@dataclass(frozen=True)
class Position:
    stop: Json
    ready_at: datetime
    text: str
    on_trip: str | None = None  # trip ID of the train the traveller sits in
    changing: bool = False  # has to get from one train to another


def locate(legs: list[Json], now: datetime) -> Position | None:
    """Current position, or None after the last arrival."""
    arrived: datetime | None = None  # expected arrival of the previous train
    for leg in filter(is_ride, legs):
        train, stop = train_name(leg), leg["from"]
        departure, arrival = parse_time(leg["startTime"]), parse_time(leg["endTime"])
        ready = max(now, arrived or departure - LEAD)
        if is_cancelled(leg):
            return Position(stop, ready, f"at {stop['name']}, because {train} is cancelled", changing=bool(arrived))
        if arrived and arrived > departure:
            text = f"at {stop['name']}, because the connection to {train} is missed"
            return Position(stop, ready, text, changing=True)
        if now < departure:
            return Position(stop, ready, f"at {stop['name']}, before {train} departs", changing=bool(arrived))
        if now < arrival:
            following = next(
                s for s in (*(leg.get("intermediateStops") or ()), leg["to"])
                if s is leg["to"] or (not s.get("cancelled") and parse_time(s["arrival"]) > now)
            )
            return Position(
                following, parse_time(following["arrival"]),
                f"on board {train}, next stop {following['name']}", on_trip=leg["tripId"], changing=True,
            )
        arrived = arrival
    return None
