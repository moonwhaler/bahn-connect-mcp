"""The tools over the real MCP endpoint, with a fake Transitous behind them."""

import json
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from bahn_connect.server import quiet_request_logs
from bahn_connect.trains import HUBS
from tests.conftest import call, connect, payload, rpc
from tests.transitous import itinerary, match, ride, stop, walk

pytestmark = pytest.mark.anyio
ADDRESS = "Geheimgasse 17, Köln"


def soon(minutes):
    return datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(minutes=minutes)


def trip(start=20, **first):
    return itinerary(
        ride("ICE 1", soon(start), soon(start + 60), to="Hannover Hbf", **first),
        walk(5),
        ride("ICE 2", soon(start + 75), soon(start + 180), origin="Hannover Hbf"),
    )


@pytest.fixture
async def alice(env):
    """Calls tools as a signed-in user."""
    env.add_user("alice")
    token = (await connect(env.public))["access_token"]
    return lambda tool, **arguments: call(env.public, token, tool, **arguments)


async def planned(env, caller, **first):
    env.transitous.plan = [trip(**first)]
    return (await caller("plan_trip", origin="Köln", destination="Berlin"))["trips"][0]["trip"]


async def test_tool_annotations(env):
    env.add_user("alice")
    token = (await connect(env.public))["access_token"]
    listed = payload(await rpc(env.public, token, "tools/list"))["result"]["tools"]
    writing = {t["name"] for t in listed if not t["annotations"]["readOnlyHint"]}
    assert len(listed) == 8 and writing == {"save_travel", "delete_travel"}


async def test_plan_trip(env, alice):
    env.transitous.plan = [trip(delay=12)]
    result = await alice("plan_trip", origin="Köln", destination="Berlin", max_changes=2)
    first = result["trips"][0]
    assert result["origin"]["name"] == "Köln Hbf" and result["applied_options"] == {"max_changes": 2}
    assert first["departure"]["delay_min"] == 12 and first["transfers"][0]["rating"] == "at_risk"
    assert len(first["trip"]) == 8 and first["bahn_de_url"].startswith("https://www.bahn.de/")
    assert "transitous.org" in result["source"] and result["as_of"]
    rows, _ = env.c.users.activity(kind="tool")
    assert rows[0]["summary"].startswith("Köln → Berlin ")
    assert env.c.users.usage_today(env.c.users.by_username("alice").id) == 1


async def test_preferences_apply_and_arguments_win(env, alice):
    await alice("save_travel", preferences={"max_changes": 1, "min_transfer_minutes": 10})
    await alice("save_travel", preferences={"step_free": True})
    result = await alice("plan_trip", origin="Köln", destination="Berlin", max_changes=3)
    assert result["applied_options"] == {"max_changes": 3, "min_transfer_minutes": 10, "step_free": True}
    query = env.transitous.paths("plan")[0].url.params
    assert (query["maxTransfers"], query["minTransferTime"], query["pedestrianProfile"]) == ("3", "10", "WHEELCHAIR")


async def test_one_preference_can_be_deleted(env, alice):
    await alice("save_travel", preferences={"max_changes": 0, "step_free": True})
    assert (await alice("delete_travel", kind="preferences", name="max_changes"))["deleted"] == "max_changes"
    assert (await alice("my_travel"))["preferences"] == {"step_free": True}
    assert "Nothing saved" in (await alice("delete_travel", kind="preferences", name="max_changes"))["error"]
    await alice("delete_travel", kind="preferences")
    assert "preferences" not in await alice("my_travel")


async def test_station_board(env, alice):
    place = stop("Köln Hbf", at=soon(5), delay=3)
    env.transitous.board = [
        {"displayName": "RE7 (1)", "headsign": "Krefeld", "tripId": "a", "realTime": True, "place": place},
        {"displayName": "S6", "headsign": "Essen", "tripId": "b", "realTime": True, "place": place},
    ]
    result = await alice("station_board", station="Köln", line="RE7")
    assert [t["train"] for t in result["trains"]] == ["RE7 (1)"] and result["trains"][0]["delay_min"] == 3


async def test_train_status(env, alice):
    env.transitous.geocode = [match(hub, city=hub.removesuffix(" Hbf")) for hub in HUBS]
    env.transitous.board = [
        {"displayName": "ICE 1", "headsign": "Berlin", "tripId": "t", "realTime": True,
         "place": stop("Köln Hbf", at=datetime.now(UTC))},
    ]
    env.transitous.trip = {"legs": [ride("ICE 1", soon(-10), soon(60))]}
    assert (await alice("train_status", train="ICE 1"))["position"] == "next stop Berlin Hbf"
    assert "give a station" in (await alice("train_status", train="RE7"))["error"]
    missing = await alice("train_status", train="ICE 999")
    assert "does not mean it does not run" in missing["error"]


async def test_saved_trip_and_rescue(env, alice):
    ref = await planned(env, alice)
    assert (await alice("save_travel", name="Oma besuchen", trip=ref))["saved_trip"] == "Oma besuchen"
    env.transitous.refresh = trip(start=-10)
    mine = await alice("my_travel")
    assert mine["trips"][0]["name"] == "Oma besuchen" and mine["trips"][0]["status"]["changes"] == 1

    env.transitous.plan = [itinerary(walk(5), ride("ICE 7", soon(60), soon(200), origin="Hannover Hbf"))]
    result = await alice("rescue_trip", trip="oma BESUCHEN")
    assert result["assumed_position"] == "on board ICE 1, next stop Hannover Hbf"
    assert result["original_trip_works"] is True
    way = result["ways_on"][0]
    assert way["first_change"]== {"gap_min": 10, "min_transfer_min": 5, "rating": "comfortable"}
    assert way["arrival_vs_plan_min"] == 0
    assert (await alice("delete_travel", kind="trip", name="Oma besuchen"))["deleted"]
    assert "trips" not in await alice("my_travel")


async def test_rescue_ignores_comfort_preferences(env, alice):
    ref = await planned(env, alice)
    env.transitous.refresh = trip()
    await alice("save_travel", preferences={"max_changes": 0, "min_transfer_minutes": 20, "deutschlandticket_only": True})
    await alice("rescue_trip", trip=ref)
    result = await alice("rescue_trip", trip=ref, max_changes=2, deutschlandticket_only=False)
    saved, explicit = (request.url.params for request in env.transitous.paths("plan")[-2:])
    assert "maxTransfers" not in saved and "minTransferTime" not in saved
    assert "HIGHSPEED_RAIL" not in saved["transitModes"] and "HIGHSPEED_RAIL" in explicit["transitModes"]
    assert result["applied_options"] == {"max_changes": 2, "deutschlandticket_only": False}


async def test_rescue_compares_arrivals_including_the_walk(env, alice):
    walked = trip()
    walked["legs"].append(walk(12))
    env.transitous.plan, env.transitous.refresh = [walked], walked
    ref = (await alice("plan_trip", origin="Köln", destination="Berlin"))["trips"][0]["trip"]
    assert (await alice("rescue_trip", trip=ref))["ways_on"][0]["arrival_vs_plan_min"] == 0
    env.transitous.plan = [trip()]
    assert (await alice("rescue_trip", trip=ref))["ways_on"][0]["arrival_vs_plan_min"] == -12


@pytest.mark.parametrize("limit", ["user quota", "server budget"])
async def test_saved_trips_are_listed_when_requests_run_out(env, alice, limit):
    ref = await planned(env, alice)
    for name in ("A", "B", "C"):
        await alice("save_travel", name=name, trip=ref)
    if limit == "user quota":
        env.c.db.execute("UPDATE users SET daily_quota = 2")
    else:
        env.c.motis.budget.limit = 2
    result = await alice("my_travel")
    assert [("status" in t) for t in result["trips"]] == [True, False, False]
    assert result["notes"][0].startswith("2 trips were not checked live")


async def test_rescue_without_live_data_needs_a_location(env, alice):
    ref = await planned(env, alice)
    status = (await alice("train_status", trip=ref))["status"]
    assert status["live_data"] == "unavailable" and status["as_first_planned"]["changes"] == 1
    assert "current_location" in (await alice("rescue_trip", trip=ref))["error"]
    result = await alice("rescue_trip", trip=ref, current_location="Köln")
    assert result["original_trip_works"] is False and result["ways_on"]


async def test_server_budget(env, alice):
    env.c.motis.budget.limit = 1
    ref = await planned(env, alice)
    assert "used up its routing requests" in (await alice("rescue_trip", trip=ref, current_location="Köln"))["error"]
    assert len(env.transitous.paths("plan")) == 1


async def test_users_cannot_reach_each_others_data(env, alice):
    ref = await planned(env, alice)
    await alice("save_travel", name="Home", location="Köln")
    await alice("save_travel", name="Trip", trip=ref)
    env.add_user("bob")
    token = (await connect(env.public, "bob"))["access_token"]

    async def bob(tool, **arguments):
        return await call(env.public, token, tool, **arguments)

    assert "Unknown trip" in (await bob("train_status", trip=ref))["error"]
    assert "Unknown trip" in (await bob("rescue_trip", trip="Trip"))["error"]
    assert {"trips", "places"}.isdisjoint(await bob("my_travel"))
    for kind, name in (("trip", "Trip"), ("place", "Home")):
        assert "Nothing saved" in (await bob("delete_travel", kind=kind, name=name))["error"]
    assert (await alice("my_travel", live=False))["places"] == {"Home": "Köln Hbf"}


async def test_deleting_a_user_deletes_their_travel_data(env, alice):
    ref = await planned(env, alice)
    await alice("save_travel", name="Home", location="Köln")
    await alice("save_travel", name="Trip", trip=ref)
    await alice("save_travel", preferences={"max_changes": 1})
    env.c.users.delete(env.c.users.by_username("alice").id)
    for table in ("trip_refs", "saved_trips", "saved_places", "preferences"):
        assert env.c.db.one(f"SELECT COUNT(*) AS n FROM {table}")["n"] == 0


async def test_old_data_is_pruned(env, alice):
    ref = await planned(env, alice)
    await alice("save_travel", name="Trip", trip=ref)
    env.c.travel.prune(retention_days=30)
    user = env.c.users.by_username("alice").id
    assert env.c.travel.by_ref(user, ref) and env.c.travel.trip(user, "Trip")
    env.c.db.execute("UPDATE trip_refs SET created_at = created_at - 200000")
    env.c.db.execute("UPDATE saved_trips SET arrives_at = arrives_at - 40 * 86400")
    env.c.travel.prune(retention_days=30)
    assert env.c.travel.by_ref(user, ref) is None and env.c.travel.trip(user, "Trip") is None


@pytest.mark.parametrize("outcome", ["ok", "not found", "upstream error", "internal error"])
async def test_addresses_never_reach_the_logs(env, alice, outcome, caplog, monkeypatch):
    quiet_request_logs()
    found = [match("Geheimgasse 17", kind="ADDRESS", city="Köln")]
    env.transitous.geocode = [] if outcome == "not found" else found
    env.transitous.plan = [trip()]
    if outcome == "upstream error":
        env.transitous.replies = [httpx.ConnectError(ADDRESS)] * 2
    if outcome == "internal error":
        def explode(*args, **kwargs):
            raise RuntimeError(ADDRESS)
        monkeypatch.setattr(env.c.travel, "preferences", explode)
    with caplog.at_level(logging.INFO):
        result = await alice("plan_trip", origin=ADDRESS, destination=ADDRESS)
        await alice("plan_trip", origin=ADDRESS * 20, destination=ADDRESS)
    assert ("error" in result) is (outcome != "ok")
    activity = json.dumps([dict(row) for row in env.c.users.activity()[0]], default=str)
    assert "Geheimgasse" not in caplog.text + activity
