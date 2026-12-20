"""bahn.de links carry the DB station numbers of both ends."""

from datetime import datetime
from urllib.parse import parse_qs, urlparse

import pytest

from bahn_connect.links import SEARCH_URL, db_station, search_link

KOELN = {"name": "Köln Hbf", "lat": 50.943134, "lon": 6.95809}
BERLIN = {"name": "S+U Berlin Hauptbahnhof", "lat": 52.525, "lon": 13.3694}


@pytest.mark.parametrize(
    ("stop", "eva"),
    [
        (KOELN, 8000207),
        (BERLIN, 8011160),
        ({"name": "Frankfurt (Main) Hauptbahnhof", "lat": 50.1071, "lon": 8.6638}, 8000105),
        ({"name": "München Hbf", "lat": 48.1402, "lon": 11.5583}, 8000261),
    ],
)
def test_db_station_number(stop, eva):
    assert db_station(stop).eva == eva


def test_search_link():
    link = search_link(KOELN, BERLIN, datetime(2026, 12, 21, 9, 0))
    fields = {key: value[0] for key, value in parse_qs(urlparse(link).fragment).items()}
    assert (fields["so"], fields["zo"], fields["hd"]) == ("Köln Hbf", "Berlin Hbf", "2026-12-21T09:00:00")
    assert "@L=8000207@" in fields["soid"] and "@L=8011160@" in fields["zoid"]


def test_unknown_stop_opens_the_empty_search():
    assert search_link(KOELN, {"name": "Nowhere", "lat": 0.0, "lon": 0.0}, datetime(2026, 12, 21)) == SEARCH_URL
