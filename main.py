"""Seatline local demo. A trusted gateway would supply the customer identity."""

import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout, TooManyRequests
from pydantic import BaseModel, ConfigDict, Field

Customer = Annotated[UUID, Header(alias="X-Demo-Customer")]
RequestKey = Annotated[UUID, Header(alias="Idempotency-Key")]
HOLD_SECONDS = 300
POOL_SIZE = 8


class Order(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event: str = Field(pattern=r"^[a-z0-9-]{1,40}$")
    quantity: int = Field(strict=True, ge=1, le=8)


BookingState = Literal["held", "confirmed", "sold_out", "expired", "cancelled"]


class BookingChange(BaseModel):
    state: BookingState
    recorded_at: datetime
    available_delta: int | None = Field(
        description="Change in free seats. Null for a snapshot imported during upgrade."
    )


class Booking(Order):
    id: UUID
    state: BookingState
    hold_until: datetime | None = None


class Event(BaseModel):
    code: str
    capacity: int
    remaining: int


def connect():
    """Standalone connection for schema setup and test fixtures."""
    return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, connect_timeout=5)


def initialize():
    with connect() as db:
        db.execute(Path(__file__).with_name("schema.sql").read_text())


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Keep each transaction inside its synchronous endpoint. A yielded pool
    # connection across separate threadpool tasks could starve cleanup under load.
    with ConnectionPool(
        os.environ["DATABASE_URL"],
        min_size=1,
        max_size=POOL_SIZE,
        max_waiting=32,
        timeout=3,
        kwargs={"row_factory": dict_row, "connect_timeout": 3},
        open=False,
    ) as pool:
        # Scope the pool to this ASGI lifespan, including overlapping test clients.
        yield {"pool": pool}


app = FastAPI(
    title="Seatline",
    version="2.1.0",
    description="Local booking demo. X-Demo-Customer is a simulated identity.",
    lifespan=lifespan,
    responses={503: {"description": "Database busy or unavailable. Retry with the same key."}},
)


@app.exception_handler(psycopg.OperationalError)
@app.exception_handler(PoolTimeout)
@app.exception_handler(TooManyRequests)
def unavailable(request: Request, exc: Exception):
    return JSONResponse(
        status_code=503,
        content={"detail": "Database busy or unavailable"},
        headers={"Retry-After": "1"},
    )


def pool_for(request: Request) -> ConnectionPool:
    return request.state.pool


Pool = Annotated[ConnectionPool, Depends(pool_for)]


@app.get("/ready")
def ready(pool: Pool):
    """Check connectivity and whether the booking history schema is installed."""
    with pool.connection() as db:
        try:
            db.execute("SELECT hold_until FROM bookings LIMIT 0")
            db.execute("SELECT remaining FROM events LIMIT 0")
            db.execute(
                "SELECT seq,booking_id,state,recorded_at,available_delta FROM booking_history LIMIT 0"
            )
            if not db.execute(
                """SELECT 1 FROM pg_trigger WHERE tgrelid='bookings'::regclass
                   AND tgname='booking_change' AND tgenabled IN ('O','A')"""
            ).fetchone():
                raise HTTPException(503, "Run the schema initializer")
        except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
            raise HTTPException(503, "Run the schema initializer") from None
    return {"ready": True}


def lock_event(db, code: str):
    """Serialize one event, then expire due holds using a single database timestamp."""
    db.execute("SET LOCAL lock_timeout = '2s'")
    event = db.execute(
        "SELECT code,capacity,remaining FROM events WHERE code=%s FOR UPDATE", (code,)
    ).fetchone()
    if event is None:
        raise HTTPException(404, "Unknown event")

    # now() would return the transaction start, potentially before a lock wait.
    now = db.execute("SELECT clock_timestamp() AS instant").fetchone()["instant"]
    released = db.execute(
        """WITH due AS (
               UPDATE bookings SET state='expired'
               WHERE event=%s AND state='held' AND hold_until <= %s
               RETURNING quantity
           ) SELECT coalesce(sum(quantity),0) AS seats FROM due""",
        (code, now),
    ).fetchone()["seats"]
    if released:
        db.execute("UPDATE events SET remaining=remaining+%s WHERE code=%s", (released, code))
        event["remaining"] += released
    return event


@app.get("/events/{code}")
def availability(code: str, pool: Pool) -> Event:
    with pool.connection() as db:
        return Event(**lock_event(db, code))


def order_seats(order: Order, customer: UUID, key: UUID, response: Response, pool, *, hold: bool):
    with pool.connection() as db:
        event = lock_event(db, order.event)
        available = event["remaining"] >= order.quantity
        state = ("held" if hold else "confirmed") if available else "sold_out"
        # Keep the original deadline, even for a terminal state, to distinguish
        # hold keys from direct purchases. Retrying never extends a deadline.
        row = db.execute(
            """INSERT INTO bookings (id,customer,request_id,event,quantity,state,hold_until)
               VALUES (%s,%s,%s,%s,%s,%s,
                       CASE WHEN %s THEN clock_timestamp() + make_interval(secs => %s) END)
               ON CONFLICT (customer,request_id) DO NOTHING
               RETURNING id,event,quantity,state,hold_until""",
            (uuid4(), customer, key, order.event, order.quantity, state, hold, HOLD_SECONDS),
        ).fetchone()
        if row is None:
            row = db.execute(
                """SELECT id,event,quantity,state,hold_until FROM bookings
                   WHERE customer=%s AND request_id=%s""",
                (customer, key),
            ).fetchone()
            original = (row["event"], row["quantity"], row["hold_until"] is not None)
            if original != (order.event, order.quantity, hold):
                raise HTTPException(409, "Key already used with another payload or operation")
            response.headers["Idempotency-Replayed"] = "true"
            response.status_code = 200
        elif available:
            db.execute(
                "UPDATE events SET remaining=remaining-%s WHERE code=%s",
                (order.quantity, order.event),
            )
        if row["state"] == "sold_out":
            # Persist the rejection so a retry cannot silently buy returned seats.
            response.status_code = 409
        return Booking(**row)


order_responses = {
    200: {"model": Booking, "description": "Replay of an existing order"},
    404: {"description": "Unknown event"},
    409: {"description": "Insufficient inventory or conflicting idempotency key"},
}


@app.post("/bookings", status_code=201, responses=order_responses, response_model_exclude_none=True)
def reserve(
    order: Order, customer: Customer, key: RequestKey, response: Response, pool: Pool
) -> Booking:
    """Buy seats immediately."""
    return order_seats(order, customer, key, response, pool, hold=False)


@app.post("/holds", status_code=201, responses=order_responses)
def hold_seats(
    order: Order, customer: Customer, key: RequestKey, response: Response, pool: Pool
) -> Booking:
    """Reserve seats for five minutes before confirmation."""
    return order_seats(order, customer, key, response, pool, hold=True)


def owned_booking(db, booking_id, customer):
    # Discover the immutable event code without taking a booking lock. Every
    # writer locks the event first, then reads the latest state of the booking.
    params = (booking_id, customer)
    ref = db.execute("SELECT event FROM bookings WHERE id=%s AND customer=%s", params).fetchone()
    if ref is None:
        raise HTTPException(404, "Booking not found")
    lock_event(db, ref["event"])
    return Booking(
        **db.execute(
            """SELECT id,event,quantity,state,hold_until FROM bookings
           WHERE id=%s AND customer=%s""",
            params,
        ).fetchone()
    )


@app.get("/bookings/{booking_id}", responses={404: {}}, response_model_exclude_none=True)
def lookup(booking_id: UUID, customer: Customer, pool: Pool) -> Booking:
    with pool.connection() as db:
        return owned_booking(db, booking_id, customer)


@app.get("/bookings/{booking_id}/history", responses={404: {}})
def history(booking_id: UUID, customer: Customer, pool: Pool) -> list[BookingChange]:
    """List the owner's state changes, oldest first. Replays add no entries."""
    with pool.connection() as db:
        # Resolve ownership and expire due holds while holding the same event lock
        # used by writers. The read includes any expiry caused by this request.
        owned_booking(db, booking_id, customer)
        rows = db.execute(
            """SELECT state,recorded_at,available_delta FROM booking_history
               WHERE booking_id=%s ORDER BY seq""",
            (booking_id,),
        )
        return [BookingChange(**row) for row in rows]


@app.post(
    "/bookings/{booking_id}/confirm", responses={404: {}, 409: {}}, response_model_exclude_none=True
)
def confirm(booking_id: UUID, customer: Customer, pool: Pool, response: Response) -> Booking:
    """Confirm once. A late confirmation returns the expired record with 409."""
    with pool.connection() as db:
        booking = owned_booking(db, booking_id, customer)
        if booking.state == "held":
            db.execute("UPDATE bookings SET state='confirmed' WHERE id=%s", (booking_id,))
            booking.state = "confirmed"
        elif booking.state != "confirmed":
            # Commit any expiry even if this confirmation is too late.
            response.status_code = 409
        return booking


@app.delete(
    "/bookings/{booking_id}", responses={404: {}, 409: {}}, response_model_exclude_none=True
)
def cancel(booking_id: UUID, customer: Customer, pool: Pool, response: Response) -> Booking:
    with pool.connection() as db:
        booking = owned_booking(db, booking_id, customer)
        if booking.state in ("sold_out", "expired"):
            response.status_code = 409
        elif booking.state in ("held", "confirmed"):
            db.execute("UPDATE bookings SET state='cancelled' WHERE id=%s", (booking_id,))
            db.execute(
                "UPDATE events SET remaining=remaining+%s WHERE code=%s",
                (booking.quantity, booking.event),
            )
            booking.state = "cancelled"
        return booking


if __name__ == "__main__":
    initialize()
