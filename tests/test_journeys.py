"""Delays, transfer ratings and what a planned trip looks like."""

from datetime import UTC, datetime, timedelta

import pytest

from bahn_connect.journeys import deutschlandticket_ok, rate_transfer, stop_time, train_name, trip_view
from tests.transitous import iso, itinerary, ride, stop, walk

NINE = datetime(2026, 12, 21, 8, 0, tzinfo=UTC)  # 09:00 in Germany


def at(minutes):
    return NINE + timedelta(minutes=minutes)


def connection(gap, allowance=5, distance=0, **second):
    """Two trains with `gap` minutes to change in Hannover."""
    return itinerary(
        ride("ICE 1", NINE, at(60), to="Hannover Hbf"),
        walk(allowance, distance),
        ride("ICE 2", at(60 + gap), at(180), origin="Hannover Hbf", **second),
    )


@pytest.mark.parametrize(
    ("margin", "rating"), [(-1, "at_risk"), (0, "tight"), (4, "tight"), (5, "comfortable"), (-6, "missed")]
)
def test_rating_by_margin(margin, rating):
    assert rate_transfer(5 + margin, 5) == rating


def test_distance_that_cannot_be_walked_is_missed():
    assert rate_transfer(3, 5, distance=200) == "at_risk"
    assert rate_transfer(3, 5, distance=900) == "missed"


def test_on_time_change_below_the_allowance_is_at_risk_not_missed():
    view = trip_view(connection(gap=4))
    assert view["transfers"][0] | {"gap_min": 4, "min_transfer_min": 5, "rating": "at_risk"} == view["transfers"][0]
    assert view["status"] == "connection_at_risk"


def test_missed_transfer_names_the_next_later_train():
    options = [
        [walk(2), ride("ICE 0", at(30), at(150), origin="Hannover Hbf"), walk(2)],
        [walk(2), ride("ICE 4", at(130), at(250), origin="Hannover Hbf"), walk(2)],
        [walk(2), ride("ICE 3", at(95), at(215), origin="Hannover Hbf"), walk(2)],
    ]
    trip = connection(gap=10, alternatives=options)
    trip["legs"][0]["endTime"] = iso(at(80))
    transfer = trip_view(trip)["transfers"][0]
    assert transfer["rating"] == "missed" and transfer["gap_min"] == -10
    assert transfer["next_alternative"]["train"] == "ICE 3"


def test_alternative_that_leaves_before_the_arrival_is_skipped():
    options = [[ride(f"ICE {n}", at(start), at(start + 120), origin="Hannover Hbf")] for n, start in ((3, 95), (4, 123), (5, 150))]
    trip = connection(gap=10, alternatives=options)
    trip["legs"][0]["endTime"] = iso(at(120))
    alternative = trip_view(trip)["transfers"][0]["next_alternative"]
    assert (alternative["train"], alternative["rating"]) == ("ICE 4", "at_risk")
    trip["legs"][0]["endTime"] = iso(at(160))
    assert "next_alternative" not in trip_view(trip)["transfers"][0]


def test_cancelled_leg_overrides_the_rating():
    view = trip_view(connection(gap=30, cancelled=True))
    assert view["transfers"][0]["rating"] == "cancelled" and view["status"] == "cancelled"


def test_without_live_data_there_is_no_delay():
    planned_only = stop_time(stop("Köln Hbf", at=NINE, live=False), "departure", True)
    assert planned_only == {"planned": "2026-12-21T09:00", "live": False}
    late = stop_time(stop("Köln Hbf", at=NINE, delay=7), "departure", True)
    assert late == {"planned": "2026-12-21T09:00", "expected": "2026-12-21T09:07", "delay_min": 7, "live": True}


def test_night_train_across_the_clock_change():
    start = datetime(2026, 10, 24, 22, 30, tzinfo=UTC)  # 00:30 summer time
    view = trip_view(itinerary(ride("NJ 40", start, start + timedelta(hours=4))))
    assert view["departure"]["planned"] == "2026-10-25T00:30"
    assert view["arrival"]["planned"] == "2026-10-25T03:30"  # clocks went back one hour
    assert view["duration_min"] == 240


def test_platform_change_operator_and_alerts():
    leg = ride("FLX 30", NINE, at(60), agencyName="FlixTrain", alerts=[
        {"headerText": "Bauarbeiten", "descriptionText": "Halt entfällt"},
        {"headerText": "Bauarbeiten", "descriptionText": "Halt entfällt"},
    ])
    leg["from"] |= {"track": "5", "scheduledTrack": "7"}
    view = trip_view(itinerary(leg))
    first = view["legs"][0]
    assert (first["from"]["platform"], first["from"]["platform_planned"]) == ("5", "7")
    assert first["operator"] == "FlixTrain" and "FlixTrain" in view["note"]
    assert first["alerts"] == ["Bauarbeiten: Halt entfällt"]


def test_walks_to_and_from_the_station():
    view = trip_view(itinerary(walk(4, 300), ride("S 6", NINE, at(20)), walk(0)))
    assert view["walk_to_first_station_min"] == 4 and "walk_from_last_station_min" not in view


def test_deutschlandticket_filter():
    regional = {"mode": "REGIONAL_RAIL"}
    assert deutschlandticket_ok(itinerary(ride("RE7", NINE, at(60), **regional)))
    assert not deutschlandticket_ok(itinerary(ride("WB 969", NINE, at(60), agencyName="WESTbahn", **regional)))
    assert not deutschlandticket_ok(itinerary(ride("ICE 1", NINE, at(60))))


def test_brand_names_get_their_number():
    assert train_name({"displayName": "Intercity", "tripShortName": "IC 02023"}) == "Intercity 2023"
    assert train_name({"displayName": "ICE 521", "tripShortName": "521"}) == "ICE 521"
