# Seatline

[![PostgreSQL tests](https://github.com/Ritikesh11/seatline/actions/workflows/test.yml/badge.svg)](https://github.com/Ritikesh11/seatline/actions/workflows/test.yml) · [Try the browser simulation](https://ritikesh11.github.io/#bookings)

Seatline is a FastAPI and PostgreSQL ticket API. It handles immediate purchases, five-minute holds, lost responses and concurrent cancellations. The workshop starts with 12 seats.

## What the tests demonstrate

| Scenario | Expected database result |
| --- | --- |
| 24 buyers compete for 12 seats | 12 purchases and 12 conflicts |
| 12 clients retry one three-seat hold | One booking ID, one deadline, nine seats left |
| 10 confirmations arrive for one hold | One confirmed booking, no second debit |
| 16 buyers race for four expired seats | Four purchases and 12 conflicts |
| A client times out waiting for the event lock | 503 with a retry hint, then one hold with the same key |

[Integration tests](test_bookings.py) run in-process with a real database. Each test gets its own disposable schema and checks inventory at teardown. These are correctness checks, not throughput measurements.

## Run locally

Use Python 3.13, Docker Compose and a POSIX shell. To use your own disposable PostgreSQL database, skip Compose and set both connection variables yourself. Tests require permission to create schemas.

```sh
docker compose up -d --wait
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
export DATABASE_URL=postgresql://demo:local-demo@127.0.0.1:55432/seatline
export TEST_DATABASE_URL="$DATABASE_URL"
python -m pytest -q
python main.py
python -m uvicorn main:app --host 127.0.0.1
```

Open [the API explorer](http://127.0.0.1:8000/docs) or [check database readiness](http://127.0.0.1:8000/ready). The initializer upgrades the original schema in place and preserves existing bookings. Run it with the API stopped. Stop Uvicorn with Ctrl+C and use `docker compose down` to stop the database.

## Try a hold

In a second terminal, run this against a fresh workshop. The first two requests use the same key to simulate a lost response. Inspect the second response for `Idempotency-Replayed: true`.

```sh
api=http://127.0.0.1:8000
customer="X-Demo-Customer: $(python3 -c 'import uuid; print(uuid.uuid4())')"
key="Idempotency-Key: $(python3 -c 'import uuid; print(uuid.uuid4())')"
hold_seats() {
  curl -sS "$@" "$api/holds" -H "$customer" -H "$key" \
    -H 'Content-Type: application/json' -d '{"event":"workshop","quantity":3}'
}
id=$(hold_seats | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
hold_seats -i
curl -sS "$api/events/workshop"
curl -sS -X POST "$api/bookings/$id/confirm" -H "$customer"
curl -sS "$api/bookings/$id" -H "$customer"
curl -sS -X DELETE "$api/bookings/$id" -H "$customer"
curl -sS "$api/events/workshop"
```

The remaining count goes from 12 to nine, stays at nine through confirmation and returns to 12 on cancellation. To see expiry, run a fresh order and wait five minutes before confirming. A late confirmation returns 409 with state `expired`. To buy immediately, use `POST /bookings` instead of `POST /holds` with a new key.

## API contract

| Request | Behavior |
| --- | --- |
| `POST /holds` or `POST /bookings` | Supply UUIDs in `X-Demo-Customer` and `Idempotency-Key`, an event code and an integer quantity from 1 to 8. Returns 201 on creation, 200 on replay or 409 on conflict. |
| `GET /bookings/{id}` | Returns the latest state. All booking ID operations require the original customer header and return 404 for other customers. |
| `POST /bookings/{id}/confirm` | Confirms a hold or returns an existing confirmation. Expired, cancelled and rejected orders return 409. |
| `DELETE /bookings/{id}` | Releases held or confirmed seats once. Repeated cancellations return 200. Expired and rejected orders return 409. |
| `GET /events/{code}` | Reclaims expired holds before returning availability. |
| `GET /ready` | Checks database connectivity and the required schema. |

A key belongs to one customer, event, quantity and operation. A retry returns the current state without extending the original deadline. A sold-out decision persists even when seats later become available. Use a new key for a new order. Invalid inputs and unknown events do not consume keys.

## Inventory and concurrency

Every operation locks one event row before modifying any booking, then reads PostgreSQL's clock **after** the lock wait. It marks due holds expired and returns their seats in the same transaction. Idle events need no worker. Their stored counts can be stale until the next API operation. Only the `held` state has an active deadline.

The unique customer and request ID pair prevents repeated debits. Confirming a hold moves its quantity between two reserved states. A cancellation or expiry adds it back exactly once.

```text
capacity = remaining + held quantities + confirmed quantities
```

A popular event serializes reads and writes on one row. Each process has a pool of up to eight connections, a three-second checkout limit and a two-second event lock limit. On 503, wait for `Retry-After` and reuse the same order key. A busy production service would need load measurements and a strategy for hot events.

This AI-assisted learning project uses a caller-supplied demo identity. Keep the server local. There is no authentication, payment processing or real customer data.
