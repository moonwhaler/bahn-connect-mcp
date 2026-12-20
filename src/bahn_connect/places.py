"""Turns what people type into a routable place: saved place, coordinates, station or address."""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import asdict, dataclass
from typing import Any

from .motis import Motis

RAIL_MODES = frozenset(
    {"HIGHSPEED_RAIL", "LONG_DISTANCE", "NIGHT_RAIL", "REGIONAL_FAST_RAIL", "REGIONAL_RAIL", "SUBURBAN"}
)
# Two stations in different cities closer than this in score are a question for the user.
AMBIGUITY_MARGIN = 0.5

_COORDINATES = re.compile(r"^\s*(-?\d{1,2}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)\s*$")
_DROPPED = {"bf", "bhf", "bahnhof", "station"}


class PlaceError(Exception):
    """No usable match; the message is for the user and may quote their input."""


@dataclass(frozen=True)
class Place:
    name: str
    kind: str  # station | address | place | coordinates
    lat: float
    lon: float
    city: str | None = None
    country: str | None = None
    stop_id: str | None = None

    @property
    def query(self) -> str:
        """Value for MOTIS fromPlace/toPlace."""
        return self.stop_id or f"{self.lat},{self.lon}"

    @property
    def public_name(self) -> str:
        """City-level description that is safe for the activity log."""
        return self.city or ("a station" if self.kind == "station" else "a place")

    def summary(self) -> dict[str, Any]:
        return {k: v for k, v in (("name", self.name), ("type", self.kind), ("city", self.city)) if v}

    def to_dict(self) -> dict[str, Any]:
        """Persistable form. Stop IDs change with every timetable, so they are left out."""
        return {k: v for k, v in asdict(self).items() if k != "stop_id"}


def tokens(text: str) -> frozenset[str]:
    folded = unicodedata.normalize("NFKD", text.lower().replace("ß", "ss"))
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    folded = folded.replace("hauptbahnhof", "hbf")
    words = []
    for word in re.findall(r"[a-z0-9]+", folded):
        if word == "hb":
            word = "hbf"
        elif word != "hbf" and word not in _DROPPED:
            word = re.sub(r"(bahnhof|bhf|bf)$", "", word)
        if word not in _DROPPED and (len(word) > 1 or word.isdigit()):
            words.append(word)
    return frozenset(words)


def _city(match: dict[str, Any]) -> str | None:
    return next((a["name"] for a in match.get("areas") or [] if a.get("default")), None)


def _to_place(match: dict[str, Any]) -> Place:
    kind = {"STOP": "station", "ADDRESS": "address"}.get(match["type"], "place")
    city = _city(match)
    name = match["name"]
    if kind != "station" and city and city not in name:
        name = f"{name}, {city}"
    return Place(
        name=name,
        kind=kind,
        lat=match["lat"],
        lon=match["lon"],
        city=city,
        country=match.get("country"),
        stop_id=match["id"] if kind == "station" else None,
    )


def _score(query: frozenset[str], match: dict[str, Any]) -> float | None:
    """Relevance of a station, or None when the query is not contained in its name and city."""
    name, city = tokens(match["name"]), tokens(_city(match) or "")
    if not query <= name | city:
        return None
    score = math.log10((match.get("importance") or 0) + 1e-6)
    if name - {"hbf"} <= query | city:
        score += 2
    if match.get("country") == "DE":
        score += 1.5
    if RAIL_MODES & set(match.get("modes") or ()):
        score += 1
    return score


def rank_stations(query: str, matches: list[dict[str, Any]]) -> list[tuple[float, Place]]:
    """Matching stations, best first, one entry per station name and city."""
    wanted = tokens(query)
    best: dict[tuple[frozenset[str], str | None], tuple[float, Place]] = {}
    for match in matches:
        score = _score(wanted, match) if wanted else None
        if score is None:
            continue
        key = (tokens(match["name"]), _city(match))
        if key not in best or score > best[key][0]:
            best[key] = (score, _to_place(match))
    return sorted(best.values(), key=lambda item: -item[0])


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    east = math.radians(lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
    return 6_371_000 * math.hypot(east, math.radians(lat2 - lat1))


def _pick(text: str, ranked: list[tuple[float, Place]]) -> Place | None:
    """The best station, unless stations of other cities fit about as well."""
    if not ranked:
        return None
    (score, place), *others = ranked
    rivals = [p for s, p in others if score - s < AMBIGUITY_MARGIN and p.city != place.city]
    if rivals:
        names = "; ".join(f"{p.name} ({p.city or p.country})" for p in [place, *rivals][:5])
        raise PlaceError(f"“{text}” matches several stations: {names}. Ask which one is meant.")
    return place


class PlaceResolver:
    def __init__(self, motis: Motis) -> None:
        self.motis = motis

    async def stations(self, text: str, language: str) -> list[tuple[float, Place]]:
        matches = await self.motis.geocode(text, stops_only=True, language=language)
        if "hbf" not in tokens(text):
            # A bare city name often misses its own main station.
            matches = matches + await self.motis.geocode(f"{text} Hbf", stops_only=True, language=language)
        return rank_stations(text, matches)

    async def station(self, text: str, language: str) -> Place:
        place = _pick(text, await self.stations(text, language))
        if place is None:
            raise PlaceError(f"No station found for “{text}”. Check the spelling or add the city.")
        return place

    async def resolve(self, text: str, language: str) -> Place:
        """Coordinates, then street addresses (recognised by a number), then stations, then anything else."""
        if match := _COORDINATES.match(text):
            lat, lon = float(match[1]), float(match[2])
            return Place(name=f"{lat}, {lon}", kind="coordinates", lat=lat, lon=lon)
        if any(c.isdigit() for c in text) and (address := await self._other(text, language, kinds=("ADDRESS",))):
            return address
        if station := _pick(text, await self.stations(text, language)):
            return station
        if place := await self._other(text, language, kinds=("ADDRESS", "PLACE")):
            return place
        raise PlaceError(f"Nothing found for “{text}”. Check the spelling or add the city.")

    async def restore(self, saved: dict[str, Any], language: str) -> Place:
        """A saved place, with a current stop ID if it is a station that can still be found nearby."""
        place = Place(**saved)
        if place.kind != "station":
            return place
        query = place.name if not place.city or place.city in place.name else f"{place.name} {place.city}"
        for _, station in await self.stations(query, language):
            if distance_m(station.lat, station.lon, place.lat, place.lon) < 500:
                return station
        return place

    async def _other(self, text: str, language: str, kinds: tuple[str, ...]) -> Place | None:
        wanted = tokens(text)
        for match in await self.motis.geocode(text, stops_only=False, language=language):
            known = tokens(" ".join(filter(None, (match["name"], match.get("zip"), _city(match)))))
            if match["type"] in kinds and wanted <= known:
                return _to_place(match)
        return None
