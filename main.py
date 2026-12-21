"""Local booking demo. A trusted gateway would supply the customer identity."""
import os
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid4

import psycopg
from fastapi import FastAPI, Header, HTTPException, Response
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field

app = FastAPI(title="Seatline", version="1.0.0")
Customer = Annotated[UUID, Header(alias="X-Demo-Customer")]
RequestKey = Annotated[UUID, Header(alias="Idempotency-Key")]


class Order(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event: str = Field(pattern=r"^[a-z0-9-]{1,40}$")
    quantity: int = Field(strict=True, ge=1, le=8)


def connect():
    return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, connect_timeout=5)


def initialize():
    with connect() as db:
        db.execute(Path(__file__).with_name("schema.sql").read_text())


@app.get("/events/{code}")
def availability(code: str):
    with connect() as db:
        row = db.execute("SELECT * FROM events WHERE code=%s", (code,)).fetchone()
        if row is None:
            raise HTTPException(404, "Unknown event")
        return row


@app.post("/bookings", status_code=201, responses={200: {}, 409: {}, 404: {}})
def reserve(order: Order, customer: Customer, key: RequestKey, response: Response):
    with connect() as db:
        if not db.execute("SELECT 1 FROM events WHERE code=%s", (order.event,)).fetchone():
            raise HTTPException(404, "Unknown event")
        # Concurrent retries wait on the same unique key. Only the winner touches inventory.
        row = db.execute(
            """INSERT INTO bookings VALUES (%s, %s, %s, %s, %s, 'confirmed')
               ON CONFLICT (customer,request_id) DO NOTHING
               RETURNING id,event,quantity,state""",
            (uuid4(), customer, key, order.event, order.quantity),
        ).fetchone()
        if row is None:
            row = db.execute(
                """SELECT id,event,quantity,state FROM bookings
                   WHERE customer=%s AND request_id=%s""",
                (customer, key),
            ).fetchone()
            if (row["event"], row["quantity"]) != (order.event, order.quantity):
                raise HTTPException(409, "Key already used with another payload")
            response.status_code = 200
        else:
            # PostgreSQL rechecks this predicate after waiting for a concurrent writer.
            updated = db.execute(
                """UPDATE events SET remaining=remaining-%s
                   WHERE code=%s AND remaining >= %s RETURNING remaining""",
                (order.quantity, order.event, order.quantity),
            ).fetchone()
            if updated is None:
                db.execute("UPDATE bookings SET state='sold_out' WHERE id=%s", (row["id"],))
                row["state"] = "sold_out"
        if row["state"] == "sold_out":
            # Commit the rejection too. A retry must not buy tickets after a cancellation.
            response.status_code = 409
        return row


@app.delete("/bookings/{booking_id}", responses={404: {}, 409: {}})
def cancel(booking_id: UUID, customer: Customer):
    with connect() as db:
        row = db.execute(
            """SELECT id,event,quantity,state FROM bookings
               WHERE id=%s AND customer=%s FOR UPDATE""",
            (booking_id, customer),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Booking not found")
        if row["state"] == "sold_out":
            raise HTTPException(409, "No tickets were reserved")
        if row["state"] == "confirmed":
            db.execute("UPDATE bookings SET state='cancelled' WHERE id=%s", (booking_id,))
            db.execute("UPDATE events SET remaining=remaining+%s WHERE code=%s",
                       (row["quantity"], row["event"]))
            row["state"] = "cancelled"
        return row


if __name__ == "__main__":
    initialize()
