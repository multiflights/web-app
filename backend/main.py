import asyncio
import html
import os
import time
import warnings
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum, auto
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List
from urllib.parse import parse_qsl, urlparse

import httpx
import uvicorn
from fastapi import FastAPI, Form, HTTPException, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

from FlightCache import FlightCache
from data.FlightRoute import FlightRoute
from data.FlightSearchQuery import FlightSearchQuery
from data.FlightSearchResult import BookingRequest, Flight, FlightSearchResult, FlightSegment

SERPAPI_SEARCH_URL = "https://serpapi.com/search.json"
SERPAPI_CONNECT_TIMEOUT_SECONDS = 10
SERPAPI_READ_TIMEOUT_SECONDS = 45
SERPAPI_READ_TIMEOUT_RETRIES = 1
SERPAPI_RETRY_BACKOFF_SECONDS = 0.5
SERPAPI_MAX_CONCURRENT_SEARCHES = 10
SERPAPI_MAX_CONCURRENT_BOOKINGS = 2
SERPAPI_FLIGHT_LIMIT = 5
# SerpApi sets this status even when Google has no results, and then adds an "error" text.
SERPAPI_STATUS_SUCCESS = "Success"
SEARCH_INCOMPLETE_HEADER = "X-Search-Incomplete"
# Covers waiting for a slot as well as the SerpApi call, because a user is watching.
BOOKING_LOOKUP_TIMEOUT_SECONDS = 15
# The last time zone to reach a new day.
LATEST_TIME_ZONE = timezone(timedelta(hours=-12))

# Booking clicks have their own slots so that a large search cannot delay them.
serpapi_search_slots = asyncio.Semaphore(SERPAPI_MAX_CONCURRENT_SEARCHES)
serpapi_booking_slots = asyncio.Semaphore(SERPAPI_MAX_CONCURRENT_BOOKINGS)


class MissingConfigurationWarning(UserWarning):
    """Emitted when required configuration is absent.

    Emitted (not raised) so the server still starts, but callers can catch or
    escalate it, e.g. ``warnings.simplefilter("error", MissingConfigurationWarning)``
    to turn it into a hard startup failure later.
    """


class SearchFailureKind(Enum):
    """Why a SerpApi lookup failed, as far as it matters to the visitor."""

    TEMPORARY = auto()  # Timeout or outage: retrying soon can help.
    UNAVAILABLE = auto()  # Quota, rate limit or API key: only the operator can help.
    INVALID_REQUEST = auto()  # SerpApi rejected the airports or dates.


SERPAPI_FAILURE_KIND_BY_STATUS = {
    status.HTTP_400_BAD_REQUEST: SearchFailureKind.INVALID_REQUEST,
    status.HTTP_401_UNAUTHORIZED: SearchFailureKind.UNAVAILABLE,
    status.HTTP_403_FORBIDDEN: SearchFailureKind.UNAVAILABLE,
    status.HTTP_429_TOO_MANY_REQUESTS: SearchFailureKind.UNAVAILABLE,
}


class SerpApiError(RuntimeError):
    """A failed SerpApi lookup. The message is for the log, never for a response."""

    def __init__(self, message: str, kind: SearchFailureKind = SearchFailureKind.TEMPORARY):
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class RouteOutcome:
    """Keeps a route without flights distinguishable from a route that failed."""

    result: Dict[str, Any] | None = None
    failures: tuple[SearchFailureKind, ...] = ()
    # False when nothing is known about the route because its lookups failed.
    answered: bool = True


def load_environment_file() -> None:
    """Load local backend env values without overriding shell-provided config."""
    env_path = Path(__file__).with_name("environment.env")
    if not env_path.exists():
        return

    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        # Tolerate shell-style `export KEY=value` lines so the key name does not
        # end up as the literal "export KEY".
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip().strip('"').strip("'")

        if key:
            os.environ.setdefault(key, value)


def required_environment_value(name: str) -> str:
    value = os.environ.get(name)
    if value:
        return value

    raise RuntimeError(
        f"Missing required environment variable {name}. "
        "Set it in backend/environment.env or export it before starting uvicorn."
    )


def redact_sensitive_params(params):
    if not isinstance(params, dict):
        return params

    redacted = {}
    for key, value in params.items():
        if any(secret in str(key).lower() for secret in ("secret", "token", "password", "key")):
            redacted[key] = "[redacted]"
        else:
            redacted[key] = value
    return redacted

load_environment_file()


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not os.environ.get("SERPAPI_KEY"):
        warnings.warn(
            "SERPAPI_KEY is not set. Flight searches will return HTTP 503 until it "
            "is configured in backend/environment.env or exported in the environment.",
            MissingConfigurationWarning,
            stacklevel=2,
        )
    cleanup_task = asyncio.create_task(cache_cleaner())
    yield

    cleanup_task.cancel()
    try:
        await cleanup_task
    except asyncio.CancelledError:
        print("Background cache cleaner cancelled.")


app = FastAPI(title="Flight Search Engine", lifespan=lifespan)
flight_cache = FlightCache()


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[SEARCH_INCOMPLETE_HEADER],
)


@app.get("/status")
async def get_status():
    """Validates the backend is running."""
    return {
        "status": "online",
        "service": "flight-search-backend",
        "version": "2.0.0",
    }


BOOKING_PAGE_START = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width, initial-scale=1">'
    "<title>Opening booking page</title></head>"
    '<body><p id="pending" role="status">Finding your booking link…</p>'
)
BOOKING_PAGE_END = "</body></html>"
HIDE_PENDING_MESSAGE = "<style>#pending{display:none}</style>"


@app.post("/booking/redirect")
async def booking_redirect(booking_token: str = Form(..., min_length=1)) -> StreamingResponse:
    """Look up a flight's booking link and forward the browser to it."""
    return StreamingResponse(
        stream_booking_page(booking_token),
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


async def stream_booking_page(booking_token: str) -> AsyncIterator[str]:
    # Sent before the lookup so the new tab is not blank while SerpApi responds.
    yield BOOKING_PAGE_START
    yield await render_booking_outcome(booking_token)
    yield BOOKING_PAGE_END


async def render_booking_outcome(booking_token: str) -> str:
    try:
        booking_request = await asyncio.wait_for(
            fetch_booking_request(booking_token),
            timeout=BOOKING_LOOKUP_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        return render_booking_error("Finding the booking link took too long.", retry_token=booking_token)
    except Exception as error:
        # The response has already started, so the page itself must report the failure.
        print(f"Booking lookup failed: {error}", flush=True)
        if failure_kind(error) is SearchFailureKind.UNAVAILABLE:
            return render_booking_error("Booking is currently unavailable. Please try again later.")
        return render_booking_error("The booking link could not be loaded.", retry_token=booking_token)

    if booking_request is None or not is_https_url(booking_request.url):
        return render_booking_error("No booking link is available for this flight.")

    return render_booking_handoff(booking_request)


def is_https_url(url: str) -> bool:
    try:
        parsed_url = urlparse(url)
    except ValueError:
        return False
    return parsed_url.scheme == "https" and bool(parsed_url.netloc)


def render_booking_handoff(booking_request: BookingRequest) -> str:
    escaped_url = html.escape(booking_request.url, quote=True)
    if booking_request.method == "GET":
        return (
            f'<p><a id="booking-handoff" href="{escaped_url}">Continue to booking</a></p>'
            "<script>location.replace(document.getElementById('booking-handoff').href);</script>"
        )

    form_fields = "".join(
        f'<input type="hidden" name="{html.escape(key, quote=True)}" '
        f'value="{html.escape(value, quote=True)}">'
        for key, value in parse_qsl(booking_request.post_data or "", keep_blank_values=True)
    )
    return (
        f'<form id="booking-handoff" action="{escaped_url}" method="post">{form_fields}'
        "<button>Continue to booking</button></form>"
        "<script>document.getElementById('booking-handoff').submit();</script>"
    )


def render_booking_error(message: str, retry_token: str | None = None) -> str:
    retry_form = ""
    if retry_token:
        retry_form = (
            '<form method="post"><input type="hidden" name="booking_token" '
            f'value="{html.escape(retry_token, quote=True)}"><button>Try again</button></form>'
        )
    return (
        f'{HIDE_PENDING_MESSAGE}<p role="alert">{html.escape(message)} '
        f"You can also close this tab and choose another flight.</p>{retry_form}"
    )


def describe_serpapi_call(params: Dict[str, Any]) -> str:
    if "booking_token" in params:
        return "booking"
    if "departure_token" in params:
        return "return"
    return "search"


async def send_serpapi_request(
    params: Dict[str, Any],
    timeout: httpx.Timeout,
    slots: asyncio.Semaphore,
) -> httpx.Response:
    """Send one request within the slot limit and log how long it waited and ran."""
    queued_at = time.perf_counter()
    async with slots:
        started_at = time.perf_counter()
        outcome = "cancelled"
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.get(SERPAPI_SEARCH_URL, params=params)
            outcome = str(response.status_code)
            return response
        except httpx.HTTPError as error:
            outcome = type(error).__name__
            raise
        finally:
            print(
                f"SerpApi call: kind={describe_serpapi_call(params)} outcome={outcome} "
                f"wait_ms={(started_at - queued_at) * 1000:.0f} "
                f"duration_ms={(time.perf_counter() - started_at) * 1000:.0f}",
                flush=True,
            )


async def fetch_serpapi_json(
    params: Dict[str, Any],
    *,
    force_fresh: bool = True,
    slots: asyncio.Semaphore | None = None,
) -> Dict[str, Any]:
    request_params = {
        **params,
        "engine": "google_flights",
        "api_key": required_environment_value("SERPAPI_KEY"),
    }
    if force_fresh:
        request_params["no_cache"] = "true"

    timeout = httpx.Timeout(
        connect=SERPAPI_CONNECT_TIMEOUT_SECONDS,
        read=SERPAPI_READ_TIMEOUT_SECONDS,
        write=SERPAPI_CONNECT_TIMEOUT_SECONDS,
        pool=SERPAPI_CONNECT_TIMEOUT_SECONDS,
    )
    attempts = SERPAPI_READ_TIMEOUT_RETRIES + 1
    response = None

    for attempt in range(attempts):
        try:
            response = await send_serpapi_request(
                request_params,
                timeout,
                slots or serpapi_search_slots,
            )
            response.raise_for_status()
            break
        except httpx.ReadTimeout as error:
            if attempt + 1 < attempts:
                await asyncio.sleep(SERPAPI_RETRY_BACKOFF_SECONDS * (attempt + 1))
                continue
            raise_serpapi_request_error(error, request_params)
        except httpx.HTTPError as error:
            raise_serpapi_request_error(error, request_params)

    if response is None:
        raise SerpApiError("SerpApi request ended without a response.")

    payload = response.json()
    search_status = (payload.get("search_metadata") or {}).get("status")
    if payload.get("error") and search_status != SERPAPI_STATUS_SUCCESS:
        sanitized = redact_sensitive_params(request_params)
        raise SerpApiError(f"SerpApi returned an error; params={sanitized}; error={payload['error']}")

    return payload


def raise_serpapi_request_error(
    error: httpx.HTTPError,
    request_params: Dict[str, Any],
) -> None:
    sanitized = redact_sensitive_params(request_params)
    response = getattr(error, "response", None)
    response_body = None
    status_code = None
    if response is not None:
        status_code = response.status_code
        try:
            response_body = response.text
        except Exception:
            response_body = None

    # Leave out the httpx message: it contains the full request URL and so the API key.
    details = (
        "SerpApi request failed; "
        f"params={sanitized}; "
        f"error_type={type(error).__name__}; "
        f"status_code={status_code}"
    )
    if response_body:
        details += f"; response_body={response_body}"

    kind = SERPAPI_FAILURE_KIND_BY_STATUS.get(status_code, SearchFailureKind.TEMPORARY)
    # "from None" keeps the httpx error, and so the API key, out of tracebacks.
    raise SerpApiError(details, kind) from None


async def fetch_booking_request(
    booking_token: str,
) -> BookingRequest | None:
    params = {
        "booking_token": booking_token,
        "currency": "USD",
        "hl": "en",
        "gl": "us",
    }

    payload = await fetch_serpapi_json(
        params,
        force_fresh=False,
        slots=serpapi_booking_slots,
    )
    booking_request = find_booking_request(payload.get("booking_options"))
    if not booking_request:
        return None

    url = booking_request.get("url")
    if not isinstance(url, str) or not url:
        return None

    post_data = booking_request.get("post_data")
    method = "POST" if isinstance(post_data, str) and post_data else "POST" if post_data else "GET"

    return BookingRequest(
        method=method,
        url=url,
        post_data=post_data if isinstance(post_data, str) and post_data else None,
    )


def find_booking_request(value: Any) -> Dict[str, Any] | None:
    if isinstance(value, dict):
        booking_request = value.get("booking_request")
        if isinstance(booking_request, dict):
            return booking_request

        for child in value.values():
            result = find_booking_request(child)
            if result:
                return result

    if isinstance(value, list):
        for item in value:
            result = find_booking_request(item)
            if result:
                return result

    return None


def parse_serpapi_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value.replace(" ", "T"))


def convert_string_to_datetime(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def convert_string_to_date(s: str) -> date:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).date()


def iso_duration_to_minutes(d: str) -> int:
    if not d or not d.startswith("PT"):
        raise ValueError(f"Bad duration: {d}")

    s = d[2:]
    hours = 0
    mins = 0

    if "H" in s:
        h_part, s = s.split("H", 1)
        hours = int(h_part) if h_part else 0

    if "M" in s:
        m_part = s.split("M", 1)[0]
        mins = int(m_part) if m_part else 0

    return hours * 60 + mins


def earliest_searchable_date() -> date:
    """Return the oldest date that is still today somewhere.

    The user's time zone is unknown, so using the server's own date could reject
    a search for the user's today.
    """
    return datetime.now(LATEST_TIME_ZONE).date()


def parse_query(q: FlightSearchQuery):
    for origin in q.origins:
        for destination in q.destinations:
            for departure_date in q.departure_dates:
                if not q.return_dates:
                    yield (origin.upper().strip(), destination.upper().strip(), departure_date, None)
                    continue

                for return_date in q.return_dates:
                    if return_date >= departure_date:
                        yield (
                            origin.upper().strip(),
                            destination.upper().strip(),
                            departure_date,
                            return_date,
                        )

def parse_serpapi_results(
    serpapi_payload: Dict[str, Any],
    route: FlightRoute,
) -> FlightSearchResult | None:
    itineraries = (serpapi_payload.get("best_flights") or []) + (serpapi_payload.get("other_flights") or [])
    flights: List[Flight] = []

    for itinerary in itineraries[:SERPAPI_FLIGHT_LIMIT]:
        segments_raw = itinerary.get("flights") or []
        if not segments_raw:
            continue

        try:
            segments = [
                FlightSegment(
                    origin=segment["departure_airport"]["id"],
                    destination=segment["arrival_airport"]["id"],
                    start_time=parse_serpapi_datetime(segment["departure_airport"]["time"]),
                    end_time=parse_serpapi_datetime(segment["arrival_airport"]["time"]),
                )
                for segment in segments_raw
            ]
        except (KeyError, TypeError, ValueError):
            continue

        price = itinerary.get("price")
        duration_minutes = itinerary.get("total_duration")
        if not isinstance(price, (int, float)) or not isinstance(duration_minutes, int):
            continue

        booking_token = itinerary.get("booking_token")

        first_segment = segments_raw[0]
        airline = first_segment.get("airline")
        if not isinstance(airline, str) or not airline:
            airline = "Unknown airline"

        airline_logo_url = itinerary.get("airline_logo") or first_segment.get("airline_logo")
        if not isinstance(airline_logo_url, str):
            airline_logo_url = None

        outbound_segment_count = itinerary.get("_outbound_segment_count")
        return_segments = None
        if route.return_date and isinstance(outbound_segment_count, int):
            return_segments = segments[outbound_segment_count:]
            segments = segments[:outbound_segment_count]

        flights.append(
            Flight(
                airline=airline,
                airline_logo_url=airline_logo_url,
                price=float(price),
                segments=segments,
                return_segments=return_segments,
                duration_minutes=duration_minutes,
                booking_token=booking_token if isinstance(booking_token, str) and booking_token else None,
            )
        )

    if not flights:
        return None

    flights.sort(key=lambda flight: flight.price)

    return FlightSearchResult(
        date=route.date,
        return_date=route.return_date,
        origin=route.origin,
        destination=route.destination,
        flights=flights,
    )


def failure_kind(error: Exception) -> SearchFailureKind:
    return error.kind if isinstance(error, SerpApiError) else SearchFailureKind.TEMPORARY


async def fetch_single_route(
    origin: str,
    dest: str,
    outbound_date: str,
    route: FlightRoute,
    return_date: str | None = None,
) -> RouteOutcome:
    failures: tuple[SearchFailureKind, ...] = ()
    try:
        search_params = {
            "departure_id": origin,
            "arrival_id": dest,
            "outbound_date": outbound_date,
            "currency": "USD",
            "type": "1" if return_date else "2",
            "hl": "en",
            "gl": "us",
        }
        if return_date:
            search_params["return_date"] = return_date

        search_payload = await fetch_serpapi_json(search_params)

        if return_date:
            outbound_itineraries = (
                (search_payload.get("best_flights") or [])
                + (search_payload.get("other_flights") or [])
            )[:SERPAPI_FLIGHT_LIMIT]
            return_payloads = await asyncio.gather(
                *(
                    fetch_serpapi_json(
                        {
                            **search_params,
                            "departure_token": itinerary["departure_token"],
                        },
                        force_fresh=False,
                    )
                    for itinerary in outbound_itineraries
                    if isinstance(itinerary.get("departure_token"), str)
                ),
                return_exceptions=True,
            )

            return_errors = [payload for payload in return_payloads if isinstance(payload, Exception)]
            for error in return_errors:
                print(f"SerpApi return flights failed for {origin}->{dest}: {error}")
            failures = tuple(failure_kind(error) for error in return_errors)
            if return_errors and len(return_errors) == len(return_payloads):
                return RouteOutcome(failures=failures, answered=False)

            combined_itineraries = []
            for outbound_itinerary, return_payload in zip(
                [
                    itinerary
                    for itinerary in outbound_itineraries
                    if isinstance(itinerary.get("departure_token"), str)
                ],
                return_payloads,
            ):
                if isinstance(return_payload, Exception):
                    continue
                return_itineraries = (
                    (return_payload.get("best_flights") or [])
                    + (return_payload.get("other_flights") or [])
                )
                for return_itinerary in return_itineraries:
                    outbound_duration = outbound_itinerary.get("total_duration")
                    inbound_duration = return_itinerary.get("total_duration")
                    combined_itineraries.append({
                        **return_itinerary,
                        "flights": (
                            (outbound_itinerary.get("flights") or [])
                            + (return_itinerary.get("flights") or [])
                        ),
                        "airline_logo": (
                            return_itinerary.get("airline_logo")
                            or outbound_itinerary.get("airline_logo")
                        ),
                        "total_duration": (
                            (outbound_duration if isinstance(outbound_duration, int) else 0)
                            + (inbound_duration if isinstance(inbound_duration, int) else 0)
                        ),
                        "_outbound_segment_count": len(outbound_itinerary.get("flights") or []),
                    })

            combined_itineraries.sort(
                key=lambda itinerary: itinerary.get("price")
                if isinstance(itinerary.get("price"), (int, float))
                else float("inf")
            )
            search_payload = {"best_flights": combined_itineraries[:SERPAPI_FLIGHT_LIMIT]}

        flights = parse_serpapi_results(search_payload, route)
        if not flights:
            return RouteOutcome(failures=failures)

        flight_dicts = flights.model_dump()
        # A cached incomplete result would come back without its warning and
        # keep a retry from finding the missing flights.
        if not failures:
            flight_cache.set(route, flight_dicts)
        return RouteOutcome(result=flight_dicts, failures=failures)

    except Exception as error:
        print(f"SerpApi error for {origin}->{dest}: {error}")
        return RouteOutcome(failures=(*failures, failure_kind(error)), answered=False)


def total_failure_response(outcomes: List[RouteOutcome]) -> HTTPException | None:
    """Return the error to send when no route was answered, otherwise None."""
    if not outcomes or any(outcome.answered for outcome in outcomes):
        return None

    kinds = {kind for outcome in outcomes for kind in outcome.failures}
    if SearchFailureKind.UNAVAILABLE in kinds:
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Flight search is currently unavailable.",
        )
    if kinds == {SearchFailureKind.INVALID_REQUEST}:
        return HTTPException(status_code=422, detail="The search was rejected as invalid.")
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="The flight search failed temporarily.",
    )


@app.post("/search")
async def search_flights(query: FlightSearchQuery, response: Response):
    if not os.environ.get("SERPAPI_KEY"):
        print("Search rejected: SERPAPI_KEY is not configured on the server.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Flight search is currently unavailable.",
        )
    earliest_date = earliest_searchable_date()
    departure_dates = [day for day in query.departure_dates if day >= earliest_date]
    if not departure_dates:
        raise HTTPException(status_code=422, detail="All departure dates are in the past.")
    query = query.model_copy(update={"departure_dates": departure_dates})

    try:
        tasks = []
        outcomes: List[RouteOutcome] = []
        all_routes = list(parse_query(query))

        for origin, dest, departure_date, return_date in all_routes:
            route = FlightRoute(origin, dest, departure_date, return_date)
            cached_data = flight_cache.get(route)

            if cached_data:
                outcomes.append(RouteOutcome(result=cached_data))
                continue

            task = asyncio.create_task(
                fetch_single_route(
                    origin,
                    dest,
                    departure_date.isoformat(),
                    route,
                    return_date.isoformat() if return_date else None,
                )
            )
            tasks.append(task)
            await asyncio.sleep(0.1)

        if tasks:
            outcomes.extend(await asyncio.gather(*tasks))

        total_failure = total_failure_response(outcomes)
        if total_failure:
            raise total_failure
        if any(outcome.failures for outcome in outcomes):
            response.headers[SEARCH_INCOMPLETE_HEADER] = "true"

        results = [outcome.result for outcome in outcomes if outcome.result is not None]
        results.sort(key=lambda result: result["flights"][0]["price"])
        return results[:6]

    except HTTPException:
        raise
    except Exception as error:
        print(f"Error: {error}")
        raise HTTPException(status_code=500, detail="The flight search failed.") from None


async def cache_cleaner():
    """Run cleanup every hour."""
    while True:
        try:
            await asyncio.sleep(3600)
            flight_cache.cleanup()
        except asyncio.CancelledError:
            break
        except Exception as error:
            print(f"Error in cache cleaner: {error}")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    uvicorn.run(app, host="0.0.0.0", port=port)
