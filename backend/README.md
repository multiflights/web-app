# Backend

FastAPI service for flight search. It queries SerpApi's Google Flights engine and exposes HTTP endpoints for the frontend.

## Setup

```bash
cd backend
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Copy the example environment file and fill in your SerpApi API key:

```bash
cp environment.env.example environment.env
```

```env
SERPAPI_KEY=your_api_key
```

The backend automatically loads `backend/environment.env` for local development. Values already exported in your shell take priority over values in the file. `export KEY=value` lines are also accepted.

`SERPAPI_KEY` is required. If it is missing, the backend emits a `MissingConfigurationWarning` (via Python's `warnings` module) on startup and `/search` returns HTTP 503 (rather than silently returning an empty result list). Because it is a real warning, it can be caught in tests or escalated to a hard startup failure with `warnings.simplefilter("error", MissingConfigurationWarning)`. The legacy `AMADEUS_*` variables are deprecated and no longer read.

## Notes

- Searches are one-way when `return_dates` is omitted and round-trip when it is provided.
- `/search` skips past departure dates and returns HTTP 422 if all of them are in the past. A date counts as past only once it is over in every time zone.
- Search results carry a `booking_token` instead of a booking link, because each link costs a separate SerpApi call. `POST /booking/redirect` looks the link up when the user presses `Select`, then forwards the browser to it.
- SerpApi calls are limited to 10 at a time for searches and 2 for booking lookups. The limits are per backend instance.
- Every SerpApi call logs its kind, outcome, time spent waiting for a slot (`wait_ms`) and duration (`duration_ms`).

## Search responses

`POST /search` tells a failed search apart from a search without flights. The cause of a failure is only written to the log.

| Response | Meaning |
| --- | --- |
| `200` with a list | Every route was checked. An empty list means that there are no flights. |
| `200` with a list and `X-Search-Incomplete: true` | Some lookups failed, so flights may be missing. |
| `422` | The query is invalid, all departure dates are in the past, or SerpApi rejected every route as invalid. |
| `502` | Every route failed, for example because of a timeout or an outage. Retrying soon can help. |
| `503` | Every route failed, at least one because of the SerpApi quota, rate limit or key, or `SERPAPI_KEY` is missing. |

## Run

```bash
uvicorn main:app --reload
```

The API will be available at `http://localhost:8000`.

## Test

Install the development dependencies, then run the pytest unit tests:

```bash
pip install -r requirements-dev.txt
python -m pytest
```

Run the tests with a coverage report:

```bash
python -m pytest --cov=main --cov=FlightCache --cov=data --cov-report=term-missing --cov-report=html
```
