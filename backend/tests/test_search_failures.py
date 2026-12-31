import asyncio
import os

import httpx
import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("SERPAPI_KEY", "test-serpapi-key")

import main as backend_main
from FlightCache import FlightCache
from main import SEARCH_INCOMPLETE_HEADER

API_KEY = "super-secret-serpapi-key"
NO_RESULTS = {
    "search_metadata": {"status": "Success"},
    "error": "Google Flights hasn't returned any results for this query.",
}
SEARCH_ERROR = {"search_metadata": {"status": "Error"}, "error": "Please try again later."}


def itinerary(origin="JFK", destination="LAX", **extra):
    return {
        "flights": [
            {
                "departure_airport": {"id": origin, "time": "2027-06-12 08:00"},
                "arrival_airport": {"id": destination, "time": "2027-06-12 11:00"},
                "airline": "JetBlue",
            }
        ],
        "total_duration": 180,
        "price": 249,
        **extra,
    }


FLIGHTS = {"search_metadata": {"status": "Success"}, "best_flights": [itinerary()]}


@pytest.fixture
def serpapi(monkeypatch):
    """Answer SerpApi requests by departure token or, without one, by origin.

    An answer is a payload, an (HTTP status, payload) pair or an exception class.
    """
    answers = {}
    requests = []

    async def fake_get(_client, url, params):
        requests.append(params)
        request = httpx.Request("GET", url, params=params)
        answer = answers[params.get("departure_token") or params["departure_id"]]
        if isinstance(answer, type):
            raise answer(f"failed for {request.url}", request=request)
        status_code, payload = answer if isinstance(answer, tuple) else (200, answer)
        return httpx.Response(status_code, json=payload, request=request)

    monkeypatch.setenv("SERPAPI_KEY", API_KEY)
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    monkeypatch.setattr(backend_main, "SERPAPI_RETRY_BACKOFF_SECONDS", 0)
    monkeypatch.setattr(backend_main, "flight_cache", FlightCache())
    # Each test client has its own event loop, and a semaphore belongs to one loop.
    monkeypatch.setattr(backend_main, "serpapi_request_semaphore", asyncio.Semaphore(4))
    answers["requests"] = requests
    return answers


def search(*origins, return_dates=None):
    query = {"origins": origins, "destinations": ["LAX"], "departure_dates": ["2027-06-12"]}
    if return_dates:
        query["return_dates"] = return_dates
    return TestClient(backend_main.app).post(
        "/search", json=query, headers={"Origin": "https://frontend.example"}
    )


def test_genuine_empty_result_is_not_a_failure(serpapi):
    serpapi["JFK"] = NO_RESULTS

    response = search("JFK")

    assert response.status_code == 200
    assert response.json() == []
    assert SEARCH_INCOMPLETE_HEADER not in response.headers


def test_complete_search_is_not_marked_incomplete(serpapi):
    serpapi["JFK"] = FLIGHTS

    response = search("JFK")

    assert response.status_code == 200
    assert len(response.json()) == 1
    assert SEARCH_INCOMPLETE_HEADER not in response.headers


@pytest.mark.parametrize(
    ("answer", "expected_status"),
    [
        ((429, {"error": "Your account has run out of searches."}), 503),
        ((401, {"error": "Invalid API key."}), 503),
        ((403, {"error": "Forbidden."}), 503),
        ((503, SEARCH_ERROR), 502),
        ((200, SEARCH_ERROR), 502),
        ((200, {"error": "No status."}), 502),
        ((200, ["unexpected"]), 502),
        (httpx.ReadTimeout, 502),
        (httpx.ConnectError, 502),
        ((400, {"error": "`outbound_date` cannot be in the past."}), 422),
    ],
)
def test_failure_of_all_routes_sets_status_without_leaking_details(
    serpapi, capsys, answer, expected_status
):
    serpapi["JFK"] = answer

    response = search("JFK")
    captured = capsys.readouterr()

    assert response.status_code == expected_status
    assert "SerpApi" not in response.text
    assert "error" not in response.json()
    assert "SerpApi error for JFK->LAX" in captured.out
    assert API_KEY not in response.text + captured.out + captured.err


@pytest.mark.parametrize(
    ("first", "second", "expected_status"),
    [
        (httpx.ReadTimeout, (429, {"error": "Out of searches."}), 503),
        ((400, {"error": "Bad."}), (429, {"error": "Out of searches."}), 503),
        ((400, {"error": "Bad."}), httpx.ReadTimeout, 502),
    ],
)
def test_mixed_causes_use_the_most_relevant_status(serpapi, first, second, expected_status):
    serpapi.update({"JFK": first, "BOS": second})

    assert search("JFK", "BOS").status_code == expected_status


@pytest.mark.parametrize(("answered", "result_count"), [(FLIGHTS, 1), (NO_RESULTS, 0)])
def test_partial_failure_keeps_the_list_and_sets_the_header(serpapi, answered, result_count):
    serpapi.update({"JFK": answered, "BOS": (429, {"error": "Out of searches."})})

    response = search("JFK", "BOS")

    assert response.status_code == 200
    assert len(response.json()) == result_count
    assert response.headers[SEARCH_INCOMPLETE_HEADER] == "true"
    # Without this the browser hides the header from the frontend.
    assert SEARCH_INCOMPLETE_HEADER in response.headers["access-control-expose-headers"]


def test_cached_route_with_failed_route_is_incomplete(serpapi):
    serpapi["JFK"] = FLIGHTS
    search("JFK")
    serpapi.update({"JFK": httpx.ReadTimeout, "BOS": httpx.ReadTimeout})

    response = search("JFK", "BOS")

    assert len(response.json()) == 1
    assert response.headers[SEARCH_INCOMPLETE_HEADER] == "true"


def test_incomplete_round_trip_is_marked_and_not_cached(serpapi, capsys):
    serpapi["JFK"] = {
        "best_flights": [itinerary(departure_token="works"), itinerary(departure_token="fails")]
    }
    serpapi["works"] = {"best_flights": [itinerary("LAX", "JFK")]}
    serpapi["fails"] = httpx.ReadTimeout

    incomplete = search("JFK", return_dates=["2027-06-20"])

    assert len(incomplete.json()[0]["flights"]) == 1
    assert incomplete.headers[SEARCH_INCOMPLETE_HEADER] == "true"
    captured = capsys.readouterr()
    assert "SerpApi return flights failed for JFK->LAX" in captured.out
    assert API_KEY not in captured.out + captured.err

    serpapi["fails"] = {"best_flights": [itinerary("LAX", "JFK")]}
    complete = search("JFK", return_dates=["2027-06-20"])

    assert len(complete.json()[0]["flights"]) == 2
    assert SEARCH_INCOMPLETE_HEADER not in complete.headers

    request_count = len(serpapi["requests"])
    assert search("JFK", return_dates=["2027-06-20"]).json() == complete.json()
    assert len(serpapi["requests"]) == request_count


def test_round_trip_without_any_return_lookup_is_a_failure(serpapi):
    serpapi["JFK"] = {"best_flights": [itinerary(departure_token="fails")]}
    serpapi["fails"] = (429, {"error": "Out of searches."})

    assert search("JFK", return_dates=["2027-06-20"]).status_code == 503


def test_missing_key_is_reported_as_unavailable(serpapi, monkeypatch):
    monkeypatch.delenv("SERPAPI_KEY")

    response = search("JFK")

    assert response.status_code == 503
    assert "SERPAPI_KEY" not in response.text


def test_unexpected_error_does_not_expose_its_message(serpapi, monkeypatch):
    def fail(_outcomes):
        raise ValueError("internal detail")

    monkeypatch.setattr(backend_main, "total_failure_response", fail)
    serpapi["JFK"] = NO_RESULTS

    response = search("JFK")

    assert response.status_code == 500
    assert "internal detail" not in response.text
