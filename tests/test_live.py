"""A few requests to the real Transitous API: pytest -m live"""

from datetime import datetime, timedelta

import pytest

from bahn_connect.config import DEFAULT_CONTACT_URL, DEFAULT_TRANSITOUS_URL
from bahn_connect.journeys import BERLIN, trip_view
from bahn_connect.motis import Motis, RoutingBudget
from bahn_connect.places import PlaceResolver
from bahn_connect.planner import Planner
from bahn_connect.trains import TrainFinder, normalize_train, run_view
from bahn_connect.travel import Preferences, TravelStore

pytestmark = [pytest.mark.anyio, pytest.mark.live]


async def test_plan_refresh_board_and_trip(memory_db):
    motis = Motis(
        base_url=DEFAULT_TRANSITOUS_URL, contact_url=DEFAULT_CONTACT_URL, budget=RoutingBudget(memory_db, 5, "Europe/Berlin")
    )
    places = PlaceResolver(motis)
    now = datetime.now(BERLIN)
    start, end = await places.station("Köln", "de"), await places.station("Berlin", "de")
    found = await Planner(motis, places, TravelStore(memory_db)).search(
        start.query, end.query, now + timedelta(hours=1), options=Preferences(), limit=3, language="de"
    )
    again = await motis.refresh(found[0]["id"], language="de")
    assert [leg["train"] for leg in trip_view(again)["legs"]] == [leg["train"] for leg in trip_view(found[0])["legs"]]

    ride = next(leg for it in found for leg in it["legs"] if leg["mode"] == "HIGHSPEED_RAIL")
    board_station = await places.station(ride["from"]["name"], "de")
    day = datetime.fromisoformat(ride["scheduledStartTime"]).astimezone(BERLIN).date()
    train = normalize_train(ride["displayName"])
    trip_id = await TrainFinder(motis, places).at_station(train, board_station, day, now, "de")
    assert run_view(await motis.trip(trip_id, language="de"), now)["train"] == ride["displayName"]
    await motis.aclose()
