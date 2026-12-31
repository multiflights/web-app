import asyncio
import os
from datetime import date, datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("SERPAPI_KEY", "test-serpapi-key")

import main as backend_main
from FlightCache import FlightCache

SEARCH_BODY = {"origins": ["JFK"], "destinations": ["LAX"], "departure_dates": ["2026-06-12"]}
ROUND_TRIP_BODY = {**SEARCH_BODY, "return_dates": ["2026-06-20"]}


def itinerary(**overrides):
    return {
        "flights": [
            {
                "departure_airport": {"id": "JFK", "time": "2026-06-12 08:00"},
                "arrival_airport": {"id": "LAX", "time": "2026-06-12 11:00"},
                "airline": "Delta",
            }
        ],
        "total_duration": 360,
        "price": 200,
        **overrides,
    }


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(backend_main, "flight_cache", FlightCache())
    monkeypatch.setattr(backend_main, "earliest_searchable_date", lambda: date(2026, 6, 12))
    return TestClient(backend_main.app)


@pytest.fixture
def stub_serpapi(monkeypatch):
    """Answer SerpApi calls with respond(params) -> (status, json); records the params."""

    def install(respond):
        calls = []

        async def fake_get(_client, url, params):
            calls.append(params)
            status, body = respond(params)
            return httpx.Response(status, json=body, request=httpx.Request("GET", url))

        monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
        return calls

    return install


def test_search_returns_booking_token_without_looking_up_links(client, stub_serpapi):
    calls = stub_serpapi(lambda _: (200, {"best_flights": [itinerary(booking_token="tok")]}))

    response = client.post("/search", json=SEARCH_BODY)

    assert response.status_code == 200
    assert response.json()[0]["flights"][0]["booking_token"] == "tok"
    assert backend_main.QUOTA_LIMITED_ROUTES_HEADER not in response.headers
    assert len(calls) == 1


def test_search_skips_past_departure_dates(client, stub_serpapi):
    calls = stub_serpapi(lambda _: (200, {"best_flights": [itinerary()]}))

    response = client.post(
        "/search",
        json={**SEARCH_BODY, "departure_dates": ["2026-06-11", "2026-06-12"]},
    )

    assert response.status_code == 200
    assert [params["outbound_date"] for params in calls] == ["2026-06-12"]


def test_search_rejects_only_past_departure_dates(client, stub_serpapi):
    calls = stub_serpapi(lambda _: (200, {}))

    response = client.post("/search", json={**SEARCH_BODY, "departure_dates": ["2026-06-11"]})

    assert response.status_code == 400
    assert "in the past" in response.json()["detail"]
    assert calls == []


@pytest.mark.parametrize(
    ("utc_hour", "expected"),
    [(11, date(2026, 6, 11)), (12, date(2026, 6, 12))],
)
def test_earliest_searchable_date_waits_for_the_last_time_zone(monkeypatch, utc_hour, expected):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 6, 12, utc_hour, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(backend_main, "datetime", FixedDatetime)

    assert backend_main.earliest_searchable_date() == expected


def test_search_reports_quota_error_when_nothing_was_found(client, stub_serpapi):
    stub_serpapi(lambda _: (429, {"error": "Out of searches."}))

    response = client.post("/search", json=SEARCH_BODY)

    assert response.status_code == 429
    assert "limit has been reached" in response.json()["detail"]


def test_search_keeps_partial_results_and_counts_quota_limited_routes(client, stub_serpapi):
    stub_serpapi(
        lambda params: (200, {"best_flights": [itinerary()]})
        if params["arrival_id"] == "LAX"
        else (429, {"error": "limit"})
    )

    response = client.post(
        "/search",
        json={**SEARCH_BODY, "destinations": ["LAX", "SFO"]},
        headers={"Origin": "https://example.com"},
    )

    assert response.status_code == 200
    assert len(response.json()) == 1
    assert response.headers["X-Quota-Limited-Routes"] == "1"
    assert "X-Quota-Limited-Routes" in response.headers["access-control-expose-headers"]


def test_round_trip_missing_return_flights_is_flagged_and_not_cached(client, stub_serpapi):
    def respond(params):
        if params.get("departure_token") == "ok":
            return 200, {"best_flights": [itinerary(booking_token="tok")]}
        if "departure_token" in params:
            return 429, {"error": "limit"}
        return 200, {
            "best_flights": [itinerary(departure_token="ok"), itinerary(departure_token="limited")]
        }

    calls = stub_serpapi(respond)

    first = client.post("/search", json=ROUND_TRIP_BODY)
    assert len(first.json()) == 1
    assert first.json()[0]["flights"][0]["booking_token"] == "tok"
    assert first.headers["X-Quota-Limited-Routes"] == "1"

    client.post("/search", json=ROUND_TRIP_BODY)
    assert len(calls) == 6


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_booking_lookup_is_not_blocked_by_a_full_search_queue(monkeypatch, anyio_backend):
    monkeypatch.setattr(backend_main, "serpapi_search_slots", asyncio.Semaphore(10))
    release_searches = asyncio.Event()
    active_searches = 0

    async def fake_get(_client, url, params):
        nonlocal active_searches
        if "booking_token" not in params:
            active_searches += 1
            await release_searches.wait()
        return httpx.Response(200, json={}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    searches = [
        asyncio.create_task(backend_main.fetch_serpapi_json({"departure_id": "JFK"}))
        for _ in range(12)
    ]
    try:
        async with asyncio.timeout(5):
            while active_searches < 10:
                await asyncio.sleep(0)
            assert await backend_main.fetch_booking_request("tok") is None
        assert active_searches == 10
    finally:
        release_searches.set()
        await asyncio.gather(*searches)


def test_call_log_has_timing_but_no_secrets(client, stub_serpapi, capsys):
    stub_serpapi(lambda _: (200, {}))

    client.post("/booking/redirect", data={"booking_token": "private-token"})

    log = capsys.readouterr().out
    assert "kind=booking outcome=200 wait_ms=" in log
    assert "duration_ms=" in log
    assert "private-token" not in log
    assert os.environ["SERPAPI_KEY"] not in log


def booking_options(**request):
    return {"booking_options": [{"together": {"booking_request": request}}]}


def test_booking_redirect_follows_get_link(client, stub_serpapi):
    stub_serpapi(lambda _: (200, booking_options(url='https://partner.example/?a=1&b="x"')))

    page = client.post("/booking/redirect", data={"booking_token": "tok"}).text

    assert 'href="https://partner.example/?a=1&amp;b=&quot;x&quot;"' in page
    assert "location.replace" in page


def test_booking_redirect_submits_escaped_post_form(client, stub_serpapi):
    stub_serpapi(
        lambda _: (200, booking_options(url="https://partner.example/go", post_data="u=%22%3E%3Cscript%3E"))
    )

    page = client.post("/booking/redirect", data={"booking_token": "tok"}).text

    assert 'action="https://partner.example/go" method="post"' in page
    assert 'name="u" value="&quot;&gt;&lt;script&gt;"' in page


@pytest.mark.parametrize(
    ("status", "body", "message", "can_retry"),
    [
        (429, {"error": "limit"}, "limit has been reached", False),
        (500, {}, "could not be loaded", True),
        (200, {}, "No booking link is available", False),
        (200, booking_options(url="javascript:alert(1)"), "No booking link is available", False),
    ],
)
def test_booking_redirect_explains_failures(client, stub_serpapi, status, body, message, can_retry):
    stub_serpapi(lambda _: (status, body))

    page = client.post("/booking/redirect", data={"booking_token": '"><b>'}).text

    assert message in page
    assert ("Try again" in page) is can_retry
    assert '"><b>' not in page
    assert "javascript:" not in page


def test_booking_redirect_times_out(client, monkeypatch):
    async def never_responds(_client, _url, params):
        await asyncio.Event().wait()

    monkeypatch.setattr(httpx.AsyncClient, "get", never_responds)
    monkeypatch.setattr(backend_main, "BOOKING_LOOKUP_TIMEOUT_SECONDS", 0.01)

    page = client.post("/booking/redirect", data={"booking_token": "tok"}).text

    assert "took too long" in page
    assert "Try again" in page
