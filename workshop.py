"""Exercise a disposable Seatline database and emit normalized Routecheck traces."""

import argparse
import json
import os
from contextlib import contextmanager
from time import perf_counter_ns
from unittest.mock import patch
from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

import main


@contextmanager
def isolated_workshop():
    """Use a fresh PostgreSQL schema. Intended for one test or CLI process."""
    dsn = os.environ["TEST_DATABASE_URL"]
    schema = "test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
        try:
            url = make_conninfo(dsn, options=f"-csearch_path={schema}")
            with patch.dict(os.environ, DATABASE_URL=url):
                main.initialize()
                with TestClient(main.app) as client:
                    yield client
        finally:
            admin.execute(f"DROP SCHEMA {schema} CASCADE")


def collect(client, rounds):
    """Time in-process HTTP calls. Emit templates only, never customer data."""
    rows = []

    def request(method, template, expected, *, values=None, **kwargs):
        path = template.format(**(values or {}))
        start = perf_counter_ns()
        response = client.request(method, path, **kwargs)
        elapsed = perf_counter_ns() - start
        if response.status_code != expected:
            raise RuntimeError(
                f"{method} {template} returned {response.status_code}, expected {expected}"
            )
        rows.append(
            {
                "route": f"{method} {template}",
                "status": response.status_code,
                "ms": elapsed / 1_000_000,
            }
        )
        return response.json()

    for _ in range(rounds):
        headers = {"X-Demo-Customer": str(uuid4()), "Idempotency-Key": str(uuid4())}
        booking = request(
            "POST", "/bookings", 201, headers=headers, json={"event": "workshop", "quantity": 1}
        )
        request(
            "DELETE",
            "/bookings/{booking_id}",
            200,
            values={"booking_id": booking["id"]},
            headers=headers,
        )
        event = request("GET", "/events/{code}", 200, values={"code": "workshop"})
        if event["remaining"] != event["capacity"]:
            raise RuntimeError("Inventory did not recover after cancellation")
    return rows


def main_cli():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--rounds", type=int, default=100, help="purchase/cancel/check cycles")
    args = cli.parse_args()
    if not 1 <= args.rounds <= 10000:
        cli.error("choose 1 to 10000 rounds")
    if not os.environ.get("TEST_DATABASE_URL"):
        cli.error("set TEST_DATABASE_URL to a disposable PostgreSQL database")
    with isolated_workshop() as client:
        rows = collect(client, args.rounds)
    for row in rows:
        print(json.dumps(row))


if __name__ == "__main__":
    main_cli()
