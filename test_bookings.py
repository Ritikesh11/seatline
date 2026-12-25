from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest

import main
from workshop import collect, isolated_workshop


@pytest.fixture
def api():
    with isolated_workshop() as client:
        yield client
        with main.connect() as db:
            assert (
                db.execute(
                    """SELECT e.code FROM events e LEFT JOIN bookings b
                   ON b.event=e.code AND b.state IN ('confirmed','held') GROUP BY e.code
                   HAVING capacity <> remaining + coalesce(sum(quantity),0)"""
                ).fetchall()
                == []
            )


def identity():
    return {"X-Demo-Customer": str(uuid4()), "Idempotency-Key": str(uuid4())}


def buy(api, headers=None, qty=1, event="workshop"):
    return api.post(
        "/bookings", headers=headers or identity(), json={"event": event, "quantity": qty}
    )


def left(api):
    return api.get("/events/workshop").json()["remaining"]


def race(n, action):
    gate = Barrier(n, timeout=15)

    def attempt(_):
        gate.wait()
        return action()

    with ThreadPoolExecutor(n) as pool:
        return list(pool.map(attempt, range(n)))


def test_contention(api):
    replies = race(24, lambda: buy(api))
    assert sorted(r.status_code for r in replies) == [201] * 12 + [409] * 12
    assert left(api) == 0


def test_simultaneous_retries(api):
    headers = identity()
    replies = race(12, lambda: buy(api, headers, 3))
    assert sorted(r.status_code for r in replies) == [200] * 11 + [201]
    assert len({r.json()["id"] for r in replies}) == 1
    assert left(api) == 9


def test_concurrent_cancel_and_replay(api):
    h = identity()
    path = "/bookings/" + buy(api, h, 4).json()["id"]
    assert api.delete(path, headers=identity()).status_code == 404
    assert left(api) == 8
    replies = race(10, lambda: api.delete(path, headers=h))
    assert all(r.json()["state"] == "cancelled" for r in replies)
    assert buy(api, h, 4).json()["state"] == "cancelled"
    assert left(api) == 12


def test_rejection_persists(api):
    h, second = identity(), identity()
    path = "/bookings/" + buy(api, h, 8).json()["id"]
    failed = buy(api, second, 5)
    assert failed.status_code == 409
    assert left(api) == 4
    assert api.delete("/bookings/" + failed.json()["id"], headers=second).status_code == 409
    api.delete(path, headers=h)
    assert buy(api, second, 5).json() == failed.json()
    assert buy(api, qty=5).status_code == 201


def test_scoped_key(api):
    h = identity()
    assert buy(api, h).status_code == 201
    assert buy(api, h, 2).status_code == 409
    h["X-Demo-Customer"] = str(uuid4())
    assert buy(api, h).status_code == 201
    assert left(api) == 10


@pytest.mark.parametrize("qty", [0, -1, 9, True, "1", 1.2])
def test_bad_quantity(api, qty):
    assert buy(api, qty=qty).status_code == 422
    assert left(api) == 12


def test_unknown_event_and_missing_headers(api):
    assert buy(api, event="unknown").status_code == 404
    assert api.get("/events/unknown").status_code == 404
    assert api.post("/bookings", json={"event": "workshop", "quantity": 2}).status_code == 422


def test_init_is_repeatable(api):
    buy(api)
    main.initialize()
    assert left(api) == 11


def hold(api, headers=None, qty=3, event="workshop"):
    return api.post("/holds", headers=headers or identity(), json={"event": event, "quantity": qty})


def expire(booking):
    # Make the deadline deterministic without sleeping or mocking the database clock.
    with main.connect() as db:
        db.execute(
            """UPDATE bookings SET hold_until=clock_timestamp()-interval '1 second'
               WHERE id=%s""",
            (booking["id"],),
        )


def test_ready_and_api_schema(api):
    assert api.get("/ready").json() == {"ready": True}
    spec = api.get("/openapi.json").json()
    assert "/holds" in spec["paths"]
    assert "503" in spec["paths"]["/bookings"]["post"]["responses"]


def test_hold_deadline_and_key_scope(api):
    h = identity()
    first = hold(api, h)
    assert first.status_code == 201 and first.json()["state"] == "held"
    with main.connect() as db:
        ttl = db.execute(
            "SELECT extract(epoch from hold_until-clock_timestamp()) AS ttl FROM bookings"
        ).fetchone()["ttl"]
        assert 290 < ttl <= 300
    again = hold(api, h)
    assert again.status_code == 200 and again.json() == first.json()
    assert again.headers["Idempotency-Replayed"] == "true"
    assert buy(api, h, 3).status_code == 409
    assert hold(api, h, 4).status_code == 409
    assert left(api) == 9


def test_concurrent_hold_and_confirmation(api):
    h = identity()
    replies = race(12, lambda: hold(api, h))
    assert sorted(r.status_code for r in replies) == [200] * 11 + [201]
    assert len({r.json()["hold_until"] for r in replies}) == 1
    path = "/bookings/" + replies[0].json()["id"]
    results = race(10, lambda: api.post(path + "/confirm", headers=h))
    assert all(r.status_code == 200 and r.json()["state"] == "confirmed" for r in results)
    assert hold(api, h).json()["state"] == "confirmed"
    assert api.get(path, headers=h).json() == results[0].json()
    expire(results[0].json())
    assert left(api) == 9  # An old deadline cannot release confirmed seats.


@pytest.mark.parametrize("action", ["get", "confirm", "cancel", "availability", "retry"])
def test_expiration_commits_on_first_access(api, action):
    h = identity()
    booking = hold(api, h).json()
    path = "/bookings/" + booking["id"]
    expire(booking)
    if action == "get":
        assert api.get(path, headers=h).json()["state"] == "expired"
    elif action == "confirm":
        assert api.post(path + "/confirm", headers=h).status_code == 409
    elif action == "cancel":
        assert api.delete(path, headers=h).status_code == 409
    elif action == "availability":
        assert left(api) == 12
    else:
        assert hold(api, h).json()["state"] == "expired"
    with main.connect() as db:
        assert db.execute("SELECT state FROM bookings").fetchone()["state"] == "expired"
        assert db.execute("SELECT remaining FROM events").fetchone()["remaining"] == 12
    assert api.post(path + "/confirm", headers=h).status_code == 409
    assert hold(api, h).json()["id"] == booking["id"]
    assert left(api) == 12


def test_race_for_returned_inventory(api):
    buy(api, qty=8)
    booking = hold(api, qty=4).json()
    assert left(api) == 0
    expire(booking)
    results = race(16, lambda: buy(api))
    assert sorted(r.status_code for r in results) == [201] * 4 + [409] * 12
    assert left(api) == 0


def test_hold_cancel_and_owner_isolation(api):
    h = identity()
    path = "/bookings/" + hold(api, h).json()["id"]
    stranger = identity()
    assert api.get(path, headers=stranger).status_code == 404
    assert api.post(path + "/confirm", headers=stranger).status_code == 404
    assert api.delete(path, headers=stranger).status_code == 404
    assert left(api) == 9
    assert api.delete(path, headers=h).json()["state"] == "cancelled"
    assert api.post(path + "/confirm", headers=h).status_code == 409
    assert hold(api, h).json()["state"] == "cancelled"
    assert left(api) == 12


def test_hold_rejection_and_immediate_purchase_keys(api):
    h, order = identity(), identity()
    direct = buy(api, order, 8).json()
    assert "hold_until" not in direct
    assert hold(api, order, 8).status_code == 409
    failed = hold(api, h, 5)
    assert failed.status_code == 409
    assert failed.json()["state"] == "sold_out"
    api.delete("/bookings/" + direct["id"], headers=order)
    assert hold(api, h, 5).json() == failed.json()
    assert left(api) == 12


def test_two_events_do_not_share_inventory(api):
    with main.connect() as db:
        db.execute("INSERT INTO events VALUES ('talk',2,2)")
    h = identity()
    booking = hold(api, h, 2, "talk").json()
    assert hold(api, h, 2).status_code == 409
    assert left(api) == 12
    assert api.get("/events/talk").json()["remaining"] == 0
    expire(booking)
    assert buy(api, qty=2, event="talk").status_code == 201
    assert left(api) == 12


def test_busy_event_can_be_retried(api):
    h = identity()
    with main.connect() as db:
        db.execute("SELECT * FROM events FOR UPDATE")
        reply = hold(api, h)
        assert reply.status_code == 503
        assert reply.headers["Retry-After"] == "1"
    assert hold(api, h).status_code == 201
    assert left(api) == 9


def test_upgrade_preserves_v1_booking(api):
    h = identity()
    original = buy(api, h, 4).json()
    with main.connect() as db:
        db.execute("ALTER TABLE bookings DROP COLUMN hold_until CASCADE")
        db.execute("""ALTER TABLE bookings ADD CONSTRAINT bookings_state_check
                      CHECK (state IN ('confirmed','cancelled','sold_out'))""")
    assert api.get("/ready").status_code == 503
    main.initialize()
    assert buy(api, h, 4).json() == original
    assert hold(api).status_code == 201
    assert left(api) == 5


def changes(api, path, headers):
    result = api.get(path + "/history", headers=headers)
    assert result.status_code == 200
    return [(row["state"], row["available_delta"]) for row in result.json()]


def test_history_reports_only_committed_changes(api):
    h = identity()
    orders = race(10, lambda: hold(api, h))
    path = "/bookings/" + orders[0].json()["id"]
    race(8, lambda: api.post(path + "/confirm", headers=h))
    race(8, lambda: api.delete(path, headers=h))
    assert hold(api, h).json()["state"] == "cancelled"
    assert api.post(path + "/confirm", headers=h).status_code == 409
    assert changes(api, path, h) == [("held", -3), ("confirmed", 0), ("cancelled", 3)]
    assert left(api) == 12


def test_history_owner_and_privacy(api):
    h = identity()
    path = "/bookings/" + buy(api, h, 2).json()["id"] + "/history"
    assert api.get(path).status_code == 422
    assert api.get(path, headers=identity()).status_code == 404
    assert api.get(f"/bookings/{uuid4()}/history", headers=h).status_code == 404
    [row] = api.get(path, headers=h).json()
    assert set(row) == {"state", "available_delta", "recorded_at"}
    assert row["state"] == "confirmed" and row["available_delta"] == -2
    assert main.BookingChange(**row).recorded_at.tzinfo is not None


def test_history_is_first_read_after_deadline(api):
    h = identity()
    booking = hold(api, h, 7).json()
    path = "/bookings/" + booking["id"]
    expire(booking)
    for reply in race(8, lambda: changes(api, path, h)):
        assert reply == [("held", -7), ("expired", 7)]
    assert left(api) == 12


def test_history_for_rejection_and_cancelled_hold(api):
    customer, other = identity(), identity()
    path = "/bookings/" + hold(api, customer, 8).json()["id"]
    rejected = "/bookings/" + buy(api, other, 5).json()["id"]
    api.delete(path, headers=customer)
    assert buy(api, other, 5).status_code == 409
    assert changes(api, rejected, other) == [("sold_out", 0)]
    assert changes(api, path, customer) == [("held", -8), ("cancelled", 8)]


def test_upgrade_backfills_one_honest_snapshot(api):
    h = identity()
    path = "/bookings/" + buy(api, h, 3).json()["id"]
    with main.connect() as db:
        db.execute("DROP TRIGGER booking_change ON bookings")
    assert api.get("/ready").status_code == 503
    with main.connect() as db:
        db.execute("DROP TABLE booking_history")
    assert api.get("/ready").status_code == 503
    main.initialize()
    assert api.get("/ready").status_code == 200
    api.delete(path, headers=h)
    main.initialize()
    assert changes(api, path, h) == [("confirmed", None), ("cancelled", 3)]


def test_history_rolls_back_with_inventory(api):
    h = identity()
    booking = hold(api, h).json()
    path = "/bookings/" + booking["id"]
    with main.connect() as db, db.transaction(force_rollback=True):
        db.execute("UPDATE bookings SET state='cancelled' WHERE id=%s", (booking["id"],))
        db.execute("UPDATE events SET remaining=remaining+3 WHERE code='workshop'")
        assert db.execute("SELECT count(*) AS n FROM booking_history").fetchone()["n"] == 2
    assert changes(api, path, h) == [("held", -3)]
    assert left(api) == 9


def test_trace_has_only_route_templates_status_and_timings(api):
    rows = collect(api, 3)
    assert [(r["route"], r["status"]) for r in rows] == [
        ("POST /bookings", 201),
        ("DELETE /bookings/{booking_id}", 200),
        ("GET /events/{code}", 200),
    ] * 3
    assert all(set(r) == {"route", "status", "ms"} and r["ms"] >= 0 for r in rows)
    assert left(api) == 12


def test_workshop_schema_isolated_from_existing_orders(api):
    buy(api, qty=4)
    with isolated_workshop() as other:
        assert left(other) == 12
        assert left(api) == 8
        collect(other, 1)
    assert left(api) == 8
