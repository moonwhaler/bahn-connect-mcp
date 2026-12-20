"""Trip search, live refresh and rescue on top of MOTIS."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .journeys import (
    LOCAL_MODES,
    TRAIN_MODES,
    Json,
    deutschlandticket_ok,
    is_ride,
    local,
    minutes,
    parse_time,
    rate_transfer,
    trip_view,
)
from .links import search_links
from .motis import BudgetExhausted, Motis, UpstreamError
from .places import Place, PlaceResolver
from .rescue import Position, locate
from .travel import Preferences, TravelStore, Trip

# Assumed time for leaving a train when the timetable gives no transfer time.
DEFAULT_TRANSFER_MIN = 5


class TripEnded(Exception):
    pass


class LiveDataMissing(Exception):
    pass


@dataclass(frozen=True)
class Refreshed:
    raw: Json | None
    view: Json


class Planner:
    def __init__(self, motis: Motis, places: PlaceResolver, travel: TravelStore) -> None:
        self.motis = motis
        self.places = places
        self.travel = travel

    async def search(
        self,
        start: str,
        end: str,
        when: datetime,
        *,
        options: Preferences,
        limit: int,
        language: str,
        arrive_by: bool = False,
        via: list[Place] | None = None,
        include_coaches: bool = False,
    ) -> list[Json]:
        """Itineraries with at least one ride, in order of departure."""
        local_only = bool(options.deutschlandticket_only)
        modes = LOCAL_MODES if local_only else (*TRAIN_MODES, "COACH") if include_coaches else TRAIN_MODES
        params: dict[str, Any] = {
            "fromPlace": start,
            "toPlace": end,
            "time": when,
            "arriveBy": arrive_by or None,
            "transitModes": modes,
            "via": [place.stop_id for place in via] if via else None,
            "maxTransfers": options.max_changes,
            "minTransferTime": options.min_transfer_minutes,
            "numItineraries": limit + 3 if local_only else limit,
            "numLegAlternatives": 3,
            "pedestrianProfile": "WHEELCHAIR" if options.step_free else None,
            "language": language,
        }
        found = [it for it in await self.motis.plan(**params) if any(map(is_ride, it["legs"]))]
        if local_only:
            found = [it for it in found if deutschlandticket_ok(it)]
        return found[-limit:] if arrive_by else found[:limit]

    def present(self, user_id: int, itinerary: Json, origin: str, destination: Place) -> Json:
        """Result for Claude, with a reference for checking this exact trip again."""
        view = trip_view(itinerary)
        rides = [leg for leg in itinerary["legs"] if is_ride(leg)]
        departure = parse_time(rides[0].get("scheduledStartTime") or rides[0]["startTime"])
        arrival = parse_time(rides[-1].get("scheduledEndTime") or rides[-1]["endTime"])
        ref = self.travel.remember(
            user_id,
            Trip(
                itinerary_id=itinerary["id"],
                origin=origin,
                destination=destination.to_dict(),
                departs_at=int(departure.timestamp()),
                arrives_at=int(arrival.timestamp()),
                planned=view,
            ),
        )
        links = search_links(
            rides[0]["from"],
            rides[-1]["to"],
            datetime.fromisoformat(view["departure"]["planned"]),
        )
        return {"trip": ref, **view, **links}

    async def refresh(self, trip: Trip, language: str) -> Refreshed:
        """The trip with live data, or as first planned when Transitous cannot rebuild it."""
        try:
            raw = await self.motis.refresh(trip.itinerary_id, language=language)
        except BudgetExhausted:
            raise
        except UpstreamError:
            return Refreshed(None, {"live_data": "unavailable", "as_first_planned": trip.planned})
        return Refreshed(raw, trip_view(raw))

    async def rescue(
        self,
        user_id: int,
        trip: Trip,
        *,
        here: Place | None,
        destination: Place | None,
        options: Preferences,
        limit: int,
        now: datetime,
        language: str,
    ) -> Json:
        self.motis.budget.ensure(2)
        current = await self.refresh(trip, language)
        position: Position | None = None
        if here:
            start, ready, text = here.query, now, f"at {here.name}, as stated"
        elif current.raw is None:
            raise LiveDataMissing
        else:
            position = locate(current.raw["legs"], now)
            if position is None:
                raise TripEnded
            start, ready, text = position.stop["stopId"], position.ready_at, position.text

        target = destination or await self.places.restore(trip.destination, language)
        found = await self.search(start, target.query, ready, options=options, limit=limit, language=language)
        origin = here.name if here else position.stop["name"]
        ways = []
        for itinerary in found:
            view = self.present(user_id, itinerary, origin, target)
            if destination is None:
                last_ride = [leg for leg in itinerary["legs"] if is_ride(leg)][-1]
                view["arrival_vs_plan_min"] = minutes(
                    at_destination(datetime.fromtimestamp(trip.arrives_at, ready.tzinfo), trip.planned),
                    at_destination(parse_time(last_ride["endTime"]), view),
                )
            if position and position.changing:
                view |= first_change(itinerary["legs"], position)
            ways.append(view)
        return {
            "assumed_position": text,
            "searched_from": local(ready.isoformat()),
            "original_trip": current.view,
            "original_trip_works": current.raw is not None
            and current.view.get("status") not in ("cancelled", "connection_missed"),
            "ways_on": ways,
        }


def at_destination(last_arrival: datetime, view: Json) -> datetime:
    """When the traveller is there, including the walk from the last station."""
    return last_arrival + timedelta(minutes=view.get("walk_from_last_station_min", 0))


def first_change(legs: list[Json], position: Position) -> Json:
    """How safely the traveller gets from the current train into the first one of a new itinerary."""
    index = next(i for i, leg in enumerate(legs) if is_ride(leg))
    ride = legs[index]
    if ride["tripId"] == position.on_trip:
        return {"stay_on_board": True}
    allowance = sum(round(leg["duration"] / 60) for leg in legs[:index]) or DEFAULT_TRANSFER_MIN
    distance = sum(leg.get("distance") or 0 for leg in legs[:index])
    gap = minutes(position.ready_at, parse_time(ride["startTime"]))
    return {"first_change": {"gap_min": gap, "min_transfer_min": allowance, "rating": rate_transfer(gap, allowance, distance)}}
