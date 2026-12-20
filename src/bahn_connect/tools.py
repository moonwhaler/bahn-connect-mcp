"""MCP tool definitions: input validation, quota and result envelopes."""

from __future__ import annotations

import functools
import logging
import time
import traceback
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from .access import AccessControl
from .config import Settings
from .journeys import BERLIN, Json
from .motis import SOURCE, Motis, UpstreamError
from .places import Place, PlaceError, PlaceResolver
from .planner import LiveDataMissing, Planner, TripEnded
from .trains import (
    DEFAULT_TYPES,
    TrainFinder,
    TrainType,
    board_matches,
    board_view,
    deduplicate,
    is_long_distance,
    modes_for,
    normalize_train,
    run_view,
)
from .travel import Preferences, TravelError, TravelStore, Trip

log = logging.getLogger(__name__)

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=True, idempotentHint=True)
SAVES = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False, idempotentHint=True)
DELETES = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False, idempotentHint=True)

LIVE_WINDOW = timedelta(hours=24)
MAX_LIVE_TRIPS = 3

INSTRUCTIONS = """\
German rail and local transport (also covers neighbouring countries), with live delays.
- Places can be names ("Köln", "Berlin Hbf"), street addresses, "lat,lon" or a saved place ("home").
  Names are resolved by every tool; use find_station only when a name is ambiguous.
- Times are local ISO times like 2026-12-21T09:00. "planned" is the timetable, "expected" the live forecast.
  live=false means there is no live data for that train: say so, never call it on time.
- Transfer ratings: comfortable, tight, at_risk (shorter than the recommended transfer time), missed, cancelled.
  Mention every transfer that is not comfortable.
- Every planned trip has a short "trip" reference. Pass it to train_status to check the trip again,
  to rescue_trip when something goes wrong, and to save_travel to keep it.
- There are no ticket prices. Give the user both links to see fares and book:
  db_navigator_url opens the DB Navigator app on a phone, bahn_de_url the website.
- End answers with the time of the data and the source: transitous.org/sources
"""

PlaceText = Annotated[str, Field(min_length=1, max_length=200)]
When = Annotated[str | None, Field(description="Local time YYYY-MM-DDTHH:MM; omit for now")]
TripText = Annotated[str, Field(max_length=60, description="Trip reference from a result, or the name of a saved trip")]
Name = Annotated[str, Field(min_length=1, max_length=60)]
MaxChanges = Annotated[int | None, Field(ge=0, le=10, description="0 = direct only")]
MinTransfer = Annotated[int | None, Field(ge=0, le=60, description="Minimum time for each change")]
LocalOnly = Annotated[bool | None, Field(description="Only local and regional transport")]
StepFree = Annotated[bool | None, Field(description="Step-free walking routes")]
LanguageCode = Annotated[
    str | None, Field(pattern="^[a-z]{2}$", description="Language of names and alerts, e.g. de; omit for the server default")
]


def _when(value: str | None, field: str, now: datetime) -> datetime:
    if not value:
        return now
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        raise ToolError(f"{field} must be a local time like 2026-12-21T09:00") from None
    parsed = parsed if parsed.tzinfo else parsed.replace(tzinfo=BERLIN)
    if parsed < now - timedelta(days=1):
        raise ToolError(f"{field} is in the past")
    return parsed


def _day(value: str | None, now: datetime) -> date:
    if not value:
        return now.astimezone(BERLIN).date()
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise ToolError("date must look like 2026-12-21") from None


def _now() -> datetime:
    return datetime.now(BERLIN)


def _answer(**content: Any) -> Json:
    kept = {k: v for k, v in content.items() if v not in (None, [], {})}
    return {**kept, "as_of": _now().strftime("%Y-%m-%dT%H:%M"), "source": SOURCE}


def _guard(access: AccessControl) -> Callable[[Callable[..., Awaitable[Json]]], Callable[..., Awaitable[Json]]]:
    """Turn every failure into a ToolError and note its category. Logs never contain the message."""

    def decorate(tool: Callable[..., Awaitable[Json]]) -> Callable[..., Awaitable[Json]]:
        @functools.wraps(tool)
        async def run(*args: Any, **kwargs: Any) -> Json:
            try:
                return await tool(*args, **kwargs)
            except ToolError:
                raise
            except (PlaceError, TravelError) as exc:
                access.failed("place not clear" if isinstance(exc, PlaceError) else "invalid request")
                raise ToolError(str(exc)) from None
            except UpstreamError as exc:
                access.failed(exc.category)
                raise ToolError(f"{exc} Do not guess times; bahn.de and DB Navigator have live data.") from None
            except Exception as exc:
                frames = "".join(traceback.format_tb(exc.__traceback__))
                log.error("%s failed with %s\n%s", tool.__name__, type(exc).__name__, frames)
                access.failed("internal error")
                raise ToolError("Something went wrong on this server.") from None

        return run

    return decorate


def register_tools(
    server: MCPServer, motis: Motis, travel: TravelStore, settings: Settings, access: AccessControl
) -> None:
    places = PlaceResolver(motis)
    planner = Planner(motis, places, travel)
    finder = TrainFinder(motis, places)
    guard = _guard(access)

    def lang(value: str | None) -> str:
        return value or settings.default_language

    async def resolve(user_id: int, text: str, language: str) -> Place:
        saved = travel.place(user_id, text)
        return await (places.restore(saved, language) if saved else places.resolve(text, language))

    async def resolve_station(user_id: int, text: str, language: str) -> Place:
        place = await resolve(user_id, text, language)
        if place.stop_id is None:
            raise PlaceError(f"“{text}” is not a station. Give the name of a station.")
        return place

    def lookup(user_id: int, text: str) -> Trip:
        trip = travel.by_ref(user_id, text) or travel.trip(user_id, text)
        if trip is None:
            raise TravelError("Unknown trip. References expire after 48 hours; plan the trip again or use a saved name.")
        return trip

    @server.tool(
        title="Plan a trip",
        description=(
            "Find train and local transport connections between two places, with live delays, platforms, "
            "disruptions and a safety rating for every transfer. No ticket prices."
        ),
        annotations=READ_ONLY,
    )
    @guard
    async def plan_trip(
        origin: PlaceText,
        destination: PlaceText,
        depart_at: When = None,
        arrive_by: Annotated[str | None, Field(description="Latest arrival YYYY-MM-DDTHH:MM, instead of depart_at")] = None,
        via: Annotated[list[PlaceText] | None, Field(max_length=2, description="Stations to travel through, in order")] = None,
        max_changes: MaxChanges = None,
        min_transfer_minutes: MinTransfer = None,
        deutschlandticket_only: LocalOnly = None,
        step_free: StepFree = None,
        include_coaches: Annotated[bool, Field(description="Also long-distance coaches such as FlixBus")] = False,
        limit: Annotated[int, Field(ge=1, le=6)] = 4,
        language: LanguageCode = None,
    ) -> Json:
        user, now = access.require_user(), _now()
        if depart_at and arrive_by:
            raise ToolError("Give either depart_at or arrive_by, not both")
        when = _when(arrive_by or depart_at, "arrive_by" if arrive_by else "depart_at", now)
        start = await resolve(user.id, origin, lang(language))
        end = await resolve(user.id, destination, lang(language))
        stops = [await resolve_station(user.id, text, lang(language)) for text in via or ()]
        access.describe(f"{start.public_name} → {end.public_name} {when:%Y-%m-%d}")
        options = travel.preferences(user.id).override(
            deutschlandticket_only=deutschlandticket_only, min_transfer_minutes=min_transfer_minutes,
            max_changes=max_changes, step_free=step_free,
        )
        access.charge(1)
        found = await planner.search(
            start.query, end.query, when, options=options, limit=limit, language=lang(language),
            arrive_by=bool(arrive_by), via=stops, include_coaches=include_coaches,
        )
        notes = []
        if not found:
            notes.append("No connection found. Try another time or fewer filters; timetables reach only some months ahead.")
        if options.deutschlandticket_only:
            notes.append("Regional and local transport only. A few such trains do not accept the Deutschlandticket.")
        if options.step_free:
            notes.append("Step-free data is incomplete and does not cover broken lifts. Confirm with the station.")
        return _answer(
            origin=start.summary(),
            destination=end.summary(),
            via=[stop.name for stop in stops],
            applied_options=options.model_dump(exclude_none=True),
            trips=[planner.present(user.id, it, start.name, end) for it in found],
            notes=notes,
        )

    @server.tool(
        title="Station board",
        description="Live departures or arrivals at a station with delays, platforms and cancellations.",
        annotations=READ_ONLY,
    )
    @guard
    async def station_board(
        station: PlaceText,
        at: When = None,
        arrivals: bool = False,
        line: Annotated[str | None, Field(max_length=20, description="Only this line or train, e.g. RE7, S12, ICE 521")] = None,
        direction: Annotated[str | None, Field(max_length=80, description="Final destination (or origin for arrivals)")] = None,
        types: Annotated[
            list[TrainType] | None, Field(description="Default: all trains. local = underground, tram, bus, ferry")
        ] = None,
        window_minutes: Annotated[int, Field(ge=10, le=720)] = 60,
        limit: Annotated[int, Field(ge=1, le=40)] = 12,
        language: LanguageCode = None,
    ) -> Json:
        user, now = access.require_user(), _now()
        when = _when(at, "at", now)
        place = await resolve_station(user.id, station, lang(language))
        access.describe(place.public_name)
        access.charge(1)
        raw = await motis.board(
            stopId=place.stop_id, time=when, window=window_minutes * 60, n=1,
            arriveBy=arrivals or None, direction="LATER", mode=modes_for(types or DEFAULT_TYPES),
            withAlerts=True, language=lang(language),
        )
        matching = [
            item for item in deduplicate(raw)
            if board_matches(item, line=line, direction=direction, arrivals=arrivals)
        ]
        return _answer(
            station=place.summary(),
            board="arrivals" if arrivals else "departures",
            from_time=when.strftime("%Y-%m-%dT%H:%M"),
            trains=[board_view(item, arrivals) for item in matching[:limit]],
            more_trains=max(0, len(matching) - limit),
            notes=[] if matching else ["No matching trains in this time window."],
        )

    @server.tool(
        title="Train status",
        description=(
            "Live status of one train (all stops, delays, where it is now), or of a whole planned or saved trip "
            "including its transfers. Give either train or trip."
        ),
        annotations=READ_ONLY,
    )
    @guard
    async def train_status(
        train: Annotated[str | None, Field(max_length=20, description="e.g. ICE 521, RE7, or a train number")] = None,
        trip: TripText | None = None,
        station: Annotated[
            PlaceText | None, Field(description="A station the train serves. Required for regional trains, faster for all")
        ] = None,
        date: Annotated[str | None, Field(description="YYYY-MM-DD, default today")] = None,
        language: LanguageCode = None,
    ) -> Json:
        user, now = access.require_user(), _now()
        if bool(train) == bool(trip):
            raise ToolError("Give either train or trip")
        if trip:
            access.describe("planned trip")
            saved = lookup(user.id, trip)
            access.charge(1)
            refreshed = await planner.refresh(saved, lang(language))
            return _answer(trip=trip, origin=saved.origin, destination=saved.destination["name"], status=refreshed.view)

        wanted, on = normalize_train(train or ""), _day(date, now)
        if not any(c.isdigit() for c in wanted):
            raise ToolError("train needs a number, e.g. ICE 521 or RE7")
        if not station and not is_long_distance(wanted):
            raise ToolError(f"For {train}, give a station the train serves.")
        place = await resolve_station(user.id, station, lang(language)) if station else None
        access.describe(on.isoformat())
        access.charge(1)
        trip_id = (
            await finder.at_station(wanted, place, on, now, lang(language))
            if place else await finder.at_hubs(wanted, on, lang(language))
        )
        if trip_id is None:
            access.failed("not found")
            where = place.name if place else "the large stations checked"
            raise ToolError(
                f"{train} was not found at {where} on {on}. This does not mean it does not run: "
                "give another station the train serves."
            )
        status = run_view(await motis.trip(trip_id, language=lang(language)), now)
        access.describe(f"{status['train']} {on}")
        return _answer(**status)

    @server.tool(
        title="Rescue a trip",
        description=(
            "When a train is late, cancelled or a connection is missed: works out where the traveller is, checks whether "
            "the original trip still works and finds the best ways on to the destination. Saved limits on changes and "
            "transfer time do not apply here; pass them to set them."
        ),
        annotations=READ_ONLY,
    )
    @guard
    async def rescue_trip(
        trip: TripText,
        current_location: Annotated[
            PlaceText | None, Field(description="Where the traveller is now, if known; otherwise inferred from live data")
        ] = None,
        new_destination: PlaceText | None = None,
        max_changes: MaxChanges = None,
        min_transfer_minutes: MinTransfer = None,
        deutschlandticket_only: LocalOnly = None,
        step_free: StepFree = None,
        limit: Annotated[int, Field(ge=1, le=6)] = 4,
        language: LanguageCode = None,
    ) -> Json:
        user = access.require_user()
        access.describe("planned trip")
        planned = lookup(user.id, trip)
        here = await resolve(user.id, current_location, lang(language)) if current_location else None
        target = await resolve(user.id, new_destination, lang(language)) if new_destination else None
        access.charge(2)
        options = travel.preferences(user.id).for_rescue().override(
            deutschlandticket_only=deutschlandticket_only, min_transfer_minutes=min_transfer_minutes,
            max_changes=max_changes, step_free=step_free,
        )
        try:
            result = await planner.rescue(
                user.id, planned, here=here, destination=target, options=options, limit=limit, now=_now(),
                language=lang(language),
            )
        except LiveDataMissing:
            raise ToolError("There is no live data for this trip. Ask where the traveller is and pass current_location.") from None
        except TripEnded:
            raise ToolError("This trip has already arrived. Pass current_location to search from somewhere else.") from None
        return _answer(
            destination=target.name if target else planned.destination["name"],
            applied_options=options.model_dump(exclude_none=True),
            **result,
            notes=[] if result["ways_on"] else ["No way on found. Try a later time with plan_trip."],
        )

    @server.tool(
        title="Find station",
        description="Look up stations by name. Only needed when another tool reports an ambiguous or unknown name.",
        annotations=READ_ONLY,
    )
    @guard
    async def find_station(query: PlaceText, language: LanguageCode = None) -> Json:
        access.require_user()
        ranked = await places.stations(query, lang(language))
        access.describe(f"{len(ranked)} stations")
        return _answer(
            stations=[{**place.summary(), "country": place.country} for _, place in ranked[:8]],
            notes=[] if ranked else ["No station matches. Check the spelling or add the city."],
        )

    @server.tool(
        title="My travel",
        description=(
            "The user's saved trips with live status, saved places and travel preferences. "
            "Trips departing within 24 hours are checked live as far as the quota allows."
        ),
        annotations=READ_ONLY,
    )
    @guard
    async def my_travel(
        live: Annotated[bool, Field(description="false = no live check, costs no quota")] = True,
        language: LanguageCode = None,
    ) -> Json:
        user, now = access.require_user(), time.time()
        saved = travel.trips(user.id)
        horizon = now + LIVE_WINDOW.total_seconds()
        current = [t for t in saved if live and t.departs_at < horizon and t.arrives_at > now - 7200][:MAX_LIVE_TRIPS]
        access.describe(f"{len(saved)} trips")
        checked = current[:min(access.remaining(), motis.budget.remaining())]
        access.charge(len(checked))
        notes = [] if saved else ["No saved trips."]
        if unchecked := len(current) - len(checked):
            notes.append(f"{unchecked} trips were not checked live because today's request limit is reached.")
        trips = []
        for item in saved:
            view: Json = {"name": item.name, "origin": item.origin, "destination": item.destination["name"]}
            if item in checked:
                view["status"] = (await planner.refresh(item, lang(language))).view
            else:
                view |= {"as_first_planned": item.planned, "over": item.arrives_at < now}
            trips.append(view)
        return _answer(
            trips=trips,
            places={name: place["name"] for name, place in travel.places(user.id).items()},
            preferences=travel.preferences(user.id).model_dump(exclude_none=True),
            notes=notes,
        )

    @server.tool(
        title="Save travel data",
        description=(
            "Save a planned trip (trip + name), a place such as home or work (location + name), or travel preferences. "
            "Saving an existing name replaces it. Trips are deleted "
            f"{settings.trip_retention_days} days after arrival."
        ),
        annotations=SAVES,
    )
    @guard
    async def save_travel(
        name: Annotated[Name | None, Field(description="Name for the trip or place")] = None,
        trip: Annotated[str | None, Field(max_length=60, description="Trip reference from a result")] = None,
        location: Annotated[PlaceText | None, Field(description="Station, address or lat,lon")] = None,
        preferences: Annotated[Preferences | None, Field(description="Only the given values change")] = None,
        language: LanguageCode = None,
    ) -> Json:
        user = access.require_user()
        if sum(value is not None for value in (trip, location, preferences)) != 1:
            raise ToolError("Give exactly one of trip, location or preferences")
        if preferences:
            access.describe("preferences")
            return _answer(preferences=travel.update_preferences(user.id, preferences).model_dump(exclude_none=True))
        if not name:
            raise ToolError("name is required for trips and places")
        if trip:
            access.describe("trip")
            travel.save_trip(user.id, name, lookup(user.id, trip))
            return _answer(saved_trip=name)
        access.describe("place")
        place = await places.resolve(location or "", lang(language))
        travel.save_place(user.id, name, place)
        return _answer(saved_place=name, location=place.summary())

    @server.tool(
        title="Delete travel data",
        description=(
            "Delete one saved trip or place by name, one preference by its field name (e.g. max_changes), "
            "or all preferences when no name is given."
        ),
        annotations=DELETES,
    )
    @guard
    async def delete_travel(kind: Literal["trip", "place", "preferences"], name: Name | None = None) -> Json:
        user = access.require_user()
        access.describe(kind)
        if kind == "preferences":
            deleted = travel.delete_preference(user.id, name) if name else travel.delete_preferences(user.id)
        elif not name:
            raise ToolError("name is required for trips and places")
        else:
            deleted = (travel.delete_trip if kind == "trip" else travel.delete_place)(user.id, name)
        if not deleted:
            raise ToolError("Nothing saved under this name.")
        return _answer(deleted=name or kind)
