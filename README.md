# Seatline

What happens when 24 people try to buy the last 12 tickets? This small FastAPI service makes PostgreSQL the authority for every sale, even if a client times out and retries.

**Local integration result** · PostgreSQL 16.2, Python 3.13, 13 pytest cases passed. A barrier released 24 clients for a 12-seat event. Exactly 12 requests succeeded and 12 received HTTP 409. A separate test replayed one order 12 times and verified one booking ID. These are controlled in-process tests using a real database. They do not measure network throughput.

## Run locally

Use Python 3.13, Docker Compose and a POSIX shell. For an existing PostgreSQL instance, set the two connection variables to a disposable database you control and skip Compose.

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

Open [the local API explorer](http://127.0.0.1:8000/docs). Tests use a fresh schema per test and require schema creation privileges. The initializer seeds one workshop without resetting existing bookings. Stop the server with Ctrl+C and run `docker compose down` when finished.

## Try an ambiguous retry

Run this in a second terminal. Repeat the POST with the same headers and body. Read availability again, then change only the quantity to see a conflict.

```sh
curl -i http://127.0.0.1:8000/bookings \
  -H 'Content-Type: application/json' \
  -H 'X-Demo-Customer: 11111111-1111-4111-8111-111111111111' \
  -H 'Idempotency-Key: 22222222-2222-4222-8222-222222222222' \
  -d '{"event":"workshop","quantity":2}'
curl http://127.0.0.1:8000/events/workshop
```

Use `DELETE /bookings/{id}` with the original customer header to return seats. A replay of the original POST returns the latest state, including cancellation. Insufficient inventory is saved as a rejection. A later purchase needs a fresh key. Unknown events and validation failures do not consume keys.

## Why this holds

1. One transaction inserts the order with a unique pair of customer and request ID. Two retries contend on that pair.
2. A conditional update decrements the event only when enough seats remain. PostgreSQL serializes competing writes on that row. The default READ COMMITTED isolation level lets each waiting update recheck the predicate.
3. Cancellation locks the booking before returning inventory. Only a confirmed booking may restore seats. Every test checks that remaining seats plus confirmed quantities equal capacity.

The tradeoff is a hot row for popular events. A connection per request is simple for a demo. A busier service would need a bounded pool, timeouts and measurements of lock waits. The caller-supplied demo identity is **not authentication**. Keep this local until identity verification, rate limits and data retention policies are in place. No payments or real customer records are involved.

This is an AI-assisted reference project. Its concurrency claims are executable in [test_bookings.py](test_bookings.py).
