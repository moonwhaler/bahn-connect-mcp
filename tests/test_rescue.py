"""Where the traveller is assumed to be."""

from datetime import UTC, datetime, timedelta

from bahn_connect.planner import first_change
from bahn_connect.rescue import locate
from tests.transitous import ride, stop, walk

NINE = datetime(2026, 12, 21, 8, 0, tzinfo=UTC)


def at(minutes):
    return NINE + timedelta(minutes=minutes)


def legs(first=None, second=None):
    middle = stop("Dortmund Hbf", at=at(30), event="arrival")
    return [
        ride("ICE 1", at(0), at(60), to="Hannover Hbf", intermediateStops=[middle], **(first or {})),
        walk(5),
        ride("ICE 2", at(75), at(180), origin="Hannover Hbf", **(second or {})),
    ]


def test_before_departure():
    early = locate(legs(), at(-120))
    assert early.stop["name"] == "Köln Hbf" and early.ready_at == at(-30) and not early.changing
    assert locate(legs(), at(-10)).ready_at == at(-10)


def test_on_board_means_the_next_stop():
    position = locate(legs(), at(10))
    assert position.stop["name"] == "Dortmund Hbf" and position.ready_at == at(30)
    assert position.on_trip == "trip-ICE 1" and position.changing
    assert locate(legs(), at(45)).stop["name"] == "Hannover Hbf"


def test_cancelled_stop_is_skipped():
    trip = legs()
    trip[0]["intermediateStops"][0]["cancelled"] = True
    assert locate(trip, at(10)).stop["name"] == "Hannover Hbf"


def test_waiting_at_the_transfer():
    position = locate(legs(), at(65))
    assert position.stop["name"] == "Hannover Hbf" and position.ready_at == at(65) and position.changing


def test_missed_connection():
    position = locate(legs(first={"arrival_delay": 30}), at(95))
    assert position.stop["name"] == "Hannover Hbf" and "missed" in position.text


def test_cancelled_train():
    position = locate(legs(second={"cancelled": True}), at(62))
    assert position.stop["name"] == "Hannover Hbf" and "ICE 2 is cancelled" in position.text
    assert locate(legs(first={"cancelled": True}), at(10)).stop["name"] == "Köln Hbf"


def test_arrived():
    assert locate(legs(), at(200)) is None


def test_first_change_is_rated_unless_staying_on_board():
    position = locate(legs(), at(10))
    same = [ride("ICE 1", at(31), at(60), origin="Dortmund Hbf")]
    other = [walk(5), ride("ICE 9", at(33), at(100), origin="Dortmund Hbf")]
    assert first_change(same, position) == {"stay_on_board": True}
    assert first_change(other, position)["first_change"] == {"gap_min": 3, "min_transfer_min": 5, "rating": "at_risk"}
