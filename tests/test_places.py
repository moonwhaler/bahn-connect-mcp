"""Place ranking against recorded geocoder answers, and resolving order."""

import json
from pathlib import Path

import httpx
import pytest

from bahn_connect.motis import Motis, RoutingBudget
from bahn_connect.places import Place, PlaceError, PlaceResolver, tokens
from tests.transitous import FakeTransitous, match

pytestmark = pytest.mark.anyio
RECORDED = json.loads((Path(__file__).parent / "fixtures/geocode.json").read_text())


@pytest.fixture
def resolver(memory_db):
    """Builds a resolver whose requests are answered by the given handler."""

    def build(handler) -> PlaceResolver:
        return PlaceResolver(
            Motis(base_url="https://transitous.test", contact_url="https://example.test",
                  budget=RoutingBudget(memory_db, 10, "Europe/Berlin"), transport=httpx.MockTransport(handler))
        )

    return build


@pytest.fixture
def recorded(resolver) -> PlaceResolver:
    return resolver(lambda request: httpx.Response(200, json=RECORDED.get(request.url.params["text"], [])))


@pytest.mark.parametrize(
    ("text", "city"),
    [
        ("Köln", "Köln"), ("Berlin", "Berlin"), ("Frankfurt", "Frankfurt am Main"),
        ("Frankfurt Hbf", "Frankfurt am Main"), ("Halle", "Halle (Saale)"), ("Freiburg", "Freiburg im Breisgau"),
        ("München Hauptbahnhof", "München"),
    ],
)
async def test_city_name_means_its_main_station(recorded, text, city):
    place = await recorded.station(text, "de")
    assert place.city == city and tokens(place.name) & {"hbf"}


async def test_other_station_of_a_city(recorded):
    assert "Altona" in (await recorded.station("Hamburg Altona", "de")).name


async def test_ambiguous_name_asks_instead_of_guessing(recorded):
    with pytest.raises(PlaceError, match="several stations.*Dresden.*Magdeburg"):
        await recorded.resolve("Neustadt", "de")


def test_spellings_are_equal():
    assert tokens("Köln Hauptbahnhof") == tokens("köln hbf") == tokens("KÖLN HB")
    assert tokens("München Ostbahnhof") == tokens("München Ost")


async def test_coordinates_need_no_request(resolver):
    fake = FakeTransitous()
    place = await resolver(fake).resolve("50.94, 6.96", "de")
    assert place.query == "50.94,6.96" and not fake.requests


async def test_number_means_street_address(resolver):
    fake = FakeTransitous()
    fake.geocode = [match("Domkloster 4", kind="ADDRESS", city="Köln")]
    place = await resolver(fake).resolve("Domkloster 4, Köln", "de")
    assert place.kind == "address" and place.name == "Domkloster 4, Köln" and place.public_name == "Köln"


async def test_saved_station_gets_a_current_stop_id(resolver):
    saved = Place("Köln Hbf", "station", 50.94, 6.96, city="Köln", country="DE", stop_id="old").to_dict()
    assert "stop_id" not in saved
    fake = FakeTransitous()
    assert (await resolver(fake).restore(saved, "de")).stop_id == "de_Köln Hbf"
    fake.geocode = []
    assert (await resolver(fake).restore(saved, "de")).query == "50.94,6.96"
