"""Stand-in for api.transitous.org: answers like MOTIS, without network."""

from datetime import datetime, timedelta

import httpx

UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def iso(moment: datetime) -> str:
    return moment.strftime(UTC_FORMAT)


def stop(name, *, at=None, event="departure", delay=0, live=True, **extra):
    result = {"name": name, "stopId": f"de_{name}", "lat": 50.0, "lon": 7.0, "tz": "Europe/Berlin", **extra}
    if at:
        result[f"scheduled{event.capitalize()}"] = iso(at)
        result[event] = iso(at + timedelta(minutes=delay))
        result[f"{event}TimestampReason"] = "PREDICTED" if live else "NO_RT_DATA"
    return result


def ride(train, start, end, *, origin="Köln Hbf", to="Berlin Hbf", delay=0, arrival_delay=None, live=True, **extra):
    arrival_delay = delay if arrival_delay is None else arrival_delay
    return {
        "mode": "HIGHSPEED_RAIL",
        "tripId": f"trip-{train}",
        "displayName": train,
        "headsign": to,
        "agencyName": "DB Fernverkehr AG",
        "realTime": live,
        "from": stop(origin, at=start, delay=delay, live=live),
        "to": stop(to, at=end, event="arrival", delay=arrival_delay, live=live),
        "startTime": iso(start + timedelta(minutes=delay)),
        "endTime": iso(end + timedelta(minutes=arrival_delay)),
        "scheduledStartTime": iso(start),
        "scheduledEndTime": iso(end),
        "duration": int((end - start).total_seconds()),
        **extra,
    }


def walk(minutes, distance=0):
    return {"mode": "WALK", "from": {"name": "a"}, "to": {"name": "b"}, "duration": minutes * 60, "distance": distance}


def itinerary(*legs, id_="itinerary-1"):
    rides = [leg for leg in legs if leg.get("tripId")]
    start, end = rides[0]["startTime"], rides[-1]["endTime"]
    seconds = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
    return {"id": id_, "legs": list(legs), "startTime": start, "endTime": end, "duration": int(seconds)}


def match(name, *, kind="STOP", city=None, importance=0.01, country="DE", **extra):
    return {
        "type": kind, "id": f"de_{name}", "name": name, "lat": 50.94, "lon": 6.96, "country": country,
        "importance": importance, "modes": ["HIGHSPEED_RAIL"] if kind == "STOP" else [],
        "areas": [{"name": city or name.split()[0], "default": True}], **extra,
    }


class FakeTransitous:
    """Set the attributes to choose the answers; `requests` holds what was asked."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.geocode = [match("Köln Hbf"), match("Berlin Hbf")]
        self.plan: list[dict] = []
        self.refresh: dict | None = None
        self.board: list[dict] = []
        self.trip: dict | None = None
        self.replies: list[httpx.Response | Exception] = []

    def paths(self, name: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith(name)]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.replies:
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint == "geocode":
            return httpx.Response(200, json=self.geocode)
        if endpoint == "plan":
            return httpx.Response(200, json={"itineraries": self.plan})
        if endpoint == "stoptimes":
            return httpx.Response(200, json={"stopTimes": self.board})
        answer = self.refresh if endpoint == "refresh-itinerary" else self.trip
        return httpx.Response(200, json=answer) if answer else httpx.Response(404, json={"error": "unknown"})
