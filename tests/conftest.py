"""Shared fixtures for the bitemporal ledger tests."""
from __future__ import annotations

import pytest

from bitemporal import ManualClock, open_db
from bitemporal.timeutil import parse_instant as P

T0 = P("2024-01-01T00:00:00Z")
DAY = 86400


@pytest.fixture()
def clock():
    return ManualClock(T0)


@pytest.fixture()
def db(clock):
    database = open_db(clock=clock)
    yield database
    database.close()


def seed(db, clock):
    """Create one equipment with an ownership span, one interval, two points."""
    eq = db.add_equipment("EQ-1", "Pump")
    with db.begin(kind="initial") as tx:
        tx.set_ownership(eq, "DeptA", P("2023-01-01"), P("2025-01-01"))
        tx.add_interval(eq, "M1", "M1", P("2023-01-01"), P("2025-01-01"))
    interval_id = db.conn.execute(
        "SELECT id FROM maintenance_interval WHERE equipment_id=?", (eq,)
    ).fetchone()["id"]
    with db.begin(kind="delivery") as tx:
        tx.add_point(eq, interval_id, "P1", P("2023-01-01"), P("2023-07-01"))
        tx.add_point(eq, interval_id, "P2", P("2023-07-01"), P("2025-01-01"))
    ownership = db.conn.execute(
        "SELECT id, recorded_from_ts FROM equipment_ownership WHERE equipment_id=?",
        (eq,)).fetchone()
    return {
        "equipment_id": eq,
        "interval_id": interval_id,
        "initial_ts": ownership["recorded_from_ts"],
        "latest_ts": tx.approved_ts,
        "initial_ownership_id": ownership["id"],
    }
