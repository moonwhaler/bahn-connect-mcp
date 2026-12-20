"""Finding trains by number, boards and the position of a train."""

from datetime import UTC, datetime, timedelta

import pytest

from bahn_connect.trains import (
    board_matches,
    board_view,
    deduplicate,
    is_long_distance,
    normalize_train,
    run_view,
    train_keys,
)
from tests.transitous import ride, stop

NINE = datetime(2026, 12, 21, 8, 0, tzinfo=UTC)


def entry(train, *, headsign="Rheine", minutes=0, **extra):
    place = stop("Köln Hbf", at=NINE + timedelta(minutes=minutes), **extra.pop("place", {}))
    return {"displayName": train, "headsign": headsign, "tripId": f"trip-{train}", "realTime": True, "place": place, **extra}


@pytest.mark.parametrize(
    ("typed", "train", "found"),
    [
        ("ICE 521", {"displayName": "ICE 521"}, True),
        ("ice521", {"displayName": "ICE 521"}, True),
        ("521", {"displayName": "ICE 521", "tripShortName": "521"}, True),
        ("ICE 521", {"displayName": "ICE 1521"}, False),
        ("ICE 52", {"displayName": "ICE 521"}, False),
        ("RE7", {"displayName": "RE7 (17410)"}, True),
        ("RE 17410", {"displayName": "RE7 (17410)", "tripShortName": "17410"}, True),
        ("RE7 (17410)", {"displayName": "RE7 (17410)", "tripShortName": "17410"}, True),
        ("RE7", {"displayName": "RE70 (123)"}, False),
    ],
)
def test_train_names(typed, train, found):
    assert (normalize_train(typed) in train_keys(train)) is found


def test_long_distance_names():
    assert all(is_long_distance(name) for name in ("ICE521", "IC2023", "FLX30", "NJ40", "521"))
    assert not any(is_long_distance(name) for name in ("RE7", "S12", "RB48", "ERB59"))


def test_duplicates_keep_the_live_entry():
    stale = entry("RE7 (17410)", realTime=False)
    live = entry("RE7 (17410)", headsign="Rheine, Bahnhof")
    assert deduplicate([stale, live, entry("RE7 (17412)", minutes=60)])[0] is live
    assert len(deduplicate([stale, live, entry("RE7 (17412)", minutes=60)])) == 2


def test_board_filters():
    item = entry("RE7 (17410)", headsign="Krefeld Hbf", tripFrom={"name": "Rheine"}, tripTo={"name": "Krefeld Hbf"})
    assert board_matches(item, line="re 7", direction="Krefeld", arrivals=False)
    assert not board_matches(item, line="RE7", direction="Rheine", arrivals=False)
    assert board_matches(item, line=None, direction="Rheine", arrivals=True)


def test_cancelled_board_entry():
    view = board_view(entry("S6", cancelled=True, place={"track": "10"}), arrivals=False)
    assert view["cancelled"] and view["platform"] == "10" and view["direction"] == "Rheine"


@pytest.mark.parametrize(
    ("minutes", "position"), [(-5, "not started"), (10, "next stop Hannover Hbf"), (63, "at Hannover Hbf"), (200, "arrived")]
)
def test_position_of_a_train(minutes, position):
    middle = stop("Hannover Hbf", at=NINE + timedelta(minutes=60), event="arrival")
    middle |= stop("Hannover Hbf", at=NINE + timedelta(minutes=65))
    leg = ride("ICE 1", NINE, NINE + timedelta(minutes=180), intermediateStops=[middle])
    view = run_view({"legs": [leg]}, NINE + timedelta(minutes=minutes))
    assert view["position"] == position
    assert [s["station"] for s in view["stops"]] == ["Köln Hbf", "Hannover Hbf", "Berlin Hbf"]


def test_train_that_continues_under_another_number():
    hour = timedelta(hours=1)
    trip = {"legs": [
        ride("IC 1", NINE, NINE + hour, to="Hannover Hbf"),
        ride("IC 2", NINE + hour + timedelta(minutes=5), NINE + 2 * hour, origin="Hannover Hbf", delay=2),
    ]}
    view = run_view(trip, NINE + hour + timedelta(minutes=3))
    assert [s["station"] for s in view["stops"]] == ["Köln Hbf", "Hannover Hbf", "Berlin Hbf"]
    joint = view["stops"][1]
    assert joint["arrival"]["delay_min"] == 0 and joint["departure"]["delay_min"] == 2
    assert view["position"] == "at Hannover Hbf"
