"""Retries, rate limits, caching and the routing budget."""

import logging
import time
from datetime import datetime, timedelta, timezone

import anyio
import httpx
import pytest

from bahn_connect.motis import BudgetExhausted, Motis, NotFound, RoutingBudget, UpstreamBusy, UpstreamError
from tests.transitous import FakeTransitous

pytestmark = pytest.mark.anyio
LIMITED = httpx.Response(429, text="<html>429</html>", headers={"Retry-After": "3"})


@pytest.fixture
def fake() -> FakeTransitous:
    return FakeTransitous()


@pytest.fixture
def motis(fake, memory_db) -> Motis:
    return Motis(
        base_url="https://transitous.test", contact_url="https://example.test/contact",
        budget=RoutingBudget(memory_db, 2, "Europe/Berlin"), transport=httpx.MockTransport(fake),
    )


async def test_identifies_itself_and_formats_parameters(motis, fake):
    when = datetime(2026, 12, 21, 9, 0, 0, 123456, tzinfo=timezone(timedelta(hours=1)))
    await motis.plan(time=when, via=None, transitModes=("A", "B"))
    request = fake.requests[0]
    assert request.headers["user-agent"].startswith("bahn-connect-mcp/")
    assert "https://example.test/contact" in request.headers["user-agent"]
    assert dict(request.url.params) == {"detailedLegs": "false", "time": "2026-12-21T08:00:00Z", "transitModes": "A,B"}


@pytest.mark.parametrize("first", [LIMITED, httpx.Response(502), httpx.ConnectError("secret street")])
async def test_one_retry_recovers(motis, fake, first):
    fake.replies = [first]
    assert await motis.board(stopId="x") == []
    assert len(fake.requests) == 2


@pytest.mark.parametrize(
    ("reply", "error"),
    [(LIMITED, UpstreamBusy), (httpx.Response(503), UpstreamError), (httpx.ConnectError("secret street"), UpstreamError)],
)
async def test_gives_up_after_the_second_failure(motis, fake, reply, error, caplog):
    fake.replies = [reply, reply]
    with caplog.at_level(logging.DEBUG, logger="bahn_connect"), pytest.raises(error) as caught:
        await motis.board(stopId="secret street")
    assert len(fake.requests) == 2
    assert "secret" not in str(caught.value) + caplog.text


async def test_unknown_stop_and_unreadable_answer(motis, fake):
    fake.replies = [httpx.Response(404, json={"error": "unknown feed id"})]
    with pytest.raises(NotFound):
        await motis.board(stopId="de_2025_old")
    fake.replies = [httpx.Response(200, text="<html>")]
    with pytest.raises(UpstreamError, match="unreadable"):
        await motis.board(stopId="x")


async def test_budget_counts_only_uncached_routing(motis, fake):
    for _ in range(3):
        await motis.plan(fromPlace="a")
        await motis.board(stopId="a")
    assert motis.budget.used() == 1 and len(fake.requests) == 2
    with pytest.raises(BudgetExhausted):
        motis.budget.ensure(2)
    await motis.plan(fromPlace="b")
    with pytest.raises(BudgetExhausted):
        await motis.plan(fromPlace="c")
    assert len(fake.requests) == 3


async def test_identical_simultaneous_requests_are_sent_once(motis, fake):
    async with anyio.create_task_group() as tasks:
        for _ in range(4):
            tasks.start_soon(lambda: motis.plan(fromPlace="a"))
    assert motis.budget.used() == 1 and len(fake.requests) == 1


async def test_expired_answers_leave_the_memory(motis, monkeypatch):
    await motis.board(stopId="a")
    await motis.geocode("Köln", stops_only=True, language="de")
    later = time.monotonic() + 61
    monkeypatch.setattr("bahn_connect.motis.time.monotonic", lambda: later)
    await motis.board(stopId="b")
    assert [key.split("{")[0] for key in motis._cache] == ["/api/v1/geocode", "/api/v6/stoptimes"]
