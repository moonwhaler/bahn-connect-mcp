"""Client for the MOTIS 2 API of Transitous: caching, pacing, retries and a daily routing budget."""

from __future__ import annotations

import json
import logging
import time
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

import anyio
import httpx

from . import __version__
from .db import Database

log = logging.getLogger(__name__)

SOURCE = "https://transitous.org/sources/"
MAX_CONCURRENT = 2
MIN_SPACING = 0.12
RETRY_DELAY = 1.5
MAX_RETRY_AFTER = 6.0
GEOCODE_TTL = 3600


class UpstreamError(Exception):
    """Transitous could not answer. Messages never contain request data."""

    category = "upstream error"


class UpstreamBusy(UpstreamError):
    category = "rate limited"


class NotFound(UpstreamError):
    """Transitous does not know the requested stop, trip or itinerary."""

    category = "not found"


class BudgetExhausted(UpstreamError):
    category = "server budget"


class RoutingBudget:
    """Server-wide number of routing requests per day, shared by all users."""

    def __init__(self, db: Database, limit: int, timezone: str) -> None:
        self.db = db
        self.limit = limit
        self.tz = ZoneInfo(timezone)

    def _today(self) -> str:
        return datetime.now(self.tz).date().isoformat()

    def used(self) -> int:
        row = self.db.one("SELECT count FROM routing_usage WHERE day = ?", (self._today(),))
        return int(row["count"]) if row else 0

    def remaining(self) -> int:
        return max(0, self.limit - self.used())

    def ensure(self, amount: int) -> None:
        """Fail early when a multi-request operation could not finish."""
        if amount > self.remaining():
            raise BudgetExhausted("This server has used up its routing requests for today. The limit resets at midnight.")

    def spend(self) -> None:
        with self.db.transaction() as conn:
            conn.execute("INSERT OR IGNORE INTO routing_usage (day, count) VALUES (?, 0)", (self._today(),))
            self.ensure(1)
            conn.execute("UPDATE routing_usage SET count = count + 1 WHERE day = ?", (self._today(),))


class Motis:
    def __init__(
        self,
        *,
        base_url: str,
        contact_url: str,
        budget: RoutingBudget,
        cache_ttl: int = 60,
        cache_size: int = 256,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.budget = budget
        self._cache_ttl = cache_ttl
        self._cache_size = cache_size
        self._cache: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._locks: WeakValueDictionary[str, anyio.Lock] = WeakValueDictionary()
        self._limiter = anyio.CapacityLimiter(MAX_CONCURRENT)
        self._next_start = 0.0
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"User-Agent": f"bahn-connect-mcp/{__version__} (+{contact_url})", "Accept": "application/json"},
            timeout=20,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- endpoints ---------------------------------------------------------

    async def geocode(self, text: str, *, stops_only: bool, language: str) -> list[dict[str, Any]]:
        params = {"text": text, "language": language, "numResults": 10}
        if stops_only:
            params["type"] = "STOP"
        return await self._get("/api/v1/geocode", params, ttl=GEOCODE_TTL if self._cache_ttl else 0)

    async def plan(self, **params: Any) -> list[dict[str, Any]]:
        data = await self._get("/api/v6/plan", {"detailedLegs": False, **params}, routing=True)
        return data.get("itineraries") or []

    async def refresh(self, itinerary_id: str, *, language: str) -> dict[str, Any]:
        params = {"itineraryId": itinerary_id, "detailedLegs": False, "numLegAlternatives": 3, "language": language}
        return await self._get("/api/v6/refresh-itinerary", params, routing=True)

    async def board(self, **params: Any) -> list[dict[str, Any]]:
        return (await self._get("/api/v6/stoptimes", params)).get("stopTimes") or []

    async def trip(self, trip_id: str, *, language: str) -> dict[str, Any]:
        return await self._get("/api/v6/trip", {"tripId": trip_id, "detailedLegs": False, "language": language})

    # -- transport ---------------------------------------------------------

    async def _get(self, path: str, params: dict[str, Any], *, routing: bool = False, ttl: int | None = None) -> Any:
        query = {k: _encode(v) for k, v in params.items() if v is not None}
        key = path + json.dumps(query, sort_keys=True)
        lock = self._locks.setdefault(key, anyio.Lock())
        async with lock:  # identical requests wait for the first one and use its answer
            hit = self._cache.get(key)
            if hit and hit[0] > time.monotonic():
                self._cache.move_to_end(key)
                return hit[1]
            if routing:
                self.budget.spend()
            async with self._limiter:
                data = await self._fetch(path, query)
            self._remember(key, data, self._cache_ttl if ttl is None else ttl)
            return data

    def _remember(self, key: str, data: Any, ttl: int) -> None:
        now = time.monotonic()
        for expired in [k for k, (until, _) in self._cache.items() if until <= now]:
            del self._cache[expired]
        if ttl > 0:
            self._cache[key] = (now + ttl, data)
            if len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)

    async def _pace(self) -> None:
        now = time.monotonic()
        start = max(now, self._next_start)
        self._next_start = start + MIN_SPACING
        await anyio.sleep(start - now)

    async def _fetch(self, path: str, query: dict[str, str]) -> Any:
        try:
            return await self._attempt(path, query)
        except _Retry as retry:
            await anyio.sleep(retry.delay)
        try:
            return await self._attempt(path, query)
        except _Retry as retry:
            raise retry.error from None

    async def _attempt(self, path: str, query: dict[str, str]) -> Any:
        await self._pace()
        try:
            response = await self._client.get(path, params=query)
        except httpx.HTTPError as exc:
            log.warning("Transitous %s failed: %s", path, type(exc).__name__)
            raise _Retry(UpstreamError("The timetable service Transitous could not be reached."), RETRY_DELAY) from None
        status = response.status_code
        if status == 429:
            log.warning("Transitous %s is rate limiting", path)
            raise _Retry(
                UpstreamBusy("The timetable service is busy. Try again in a minute."),
                _retry_after(response.headers.get("retry-after")),
            )
        if status >= 500:
            log.warning("Transitous %s answered HTTP %d", path, status)
            raise _Retry(UpstreamError(f"The timetable service Transitous has a problem (HTTP {status})."), RETRY_DELAY)
        if status in (400, 404):
            raise NotFound("The timetable service does not know this stop or trip (any more).")
        if status != 200:
            raise UpstreamError(f"The timetable service Transitous refused the request (HTTP {status}).")
        try:
            return response.json()
        except ValueError:
            raise UpstreamError("The timetable service Transitous returned an unreadable answer.") from None


class _Retry(Exception):
    def __init__(self, error: UpstreamError, delay: float) -> None:
        self.error = error
        self.delay = delay


def _retry_after(value: str | None) -> float:
    return min(float(value), MAX_RETRY_AFTER) if value and value.isdigit() else RETRY_DELAY


def _encode(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):  # MOTIS misreads fractions of a second
        return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, (list, tuple)):
        return ",".join(map(str, value))
    return str(value)
