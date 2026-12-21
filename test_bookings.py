import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

import main


@pytest.fixture
def api(monkeypatch):
    # Never truncate a developer's tables. Each test owns one disposable schema.
    dsn = os.environ["TEST_DATABASE_URL"]
    schema = "test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
        try:
            monkeypatch.setenv("DATABASE_URL", make_conninfo(dsn, options=f"-csearch_path={schema}"))
            main.initialize()
            with TestClient(main.app) as client:
                yield client
            with main.connect() as db:
                assert db.execute(
                    """SELECT e.code FROM events e LEFT JOIN bookings b
                       ON b.event=e.code AND b.state='confirmed' GROUP BY e.code
                       HAVING capacity <> remaining + coalesce(sum(quantity),0)"""
                ).fetchall() == []
        finally:
            admin.execute(f"DROP SCHEMA {schema} CASCADE")


def identity():
    return {"X-Demo-Customer": str(uuid4()), "Idempotency-Key": str(uuid4())}


def buy(api, headers=None, qty=1, event="workshop"):
    return api.post("/bookings", headers=headers or identity(),
                    json={"event": event, "quantity": qty})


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
