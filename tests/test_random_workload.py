"""Randomized mixed workload: every committed state must satisfy all
invariants, and every interrupted one must disappear cleanly.
"""
from __future__ import annotations

import random

import pytest

from bitemporal.errors import TransactionAborted
from bitemporal.integrity import check_all, check_recovery
from bitemporal.timeutil import parse_instant as P

from conftest import DAY, seed

OWNERS = ["DeptA", "DeptB", "DeptC", "DeptD"]


def _current_ids(db, eq):
    intervals = [r["id"] for r in db.conn.execute(
        "SELECT id FROM maintenance_interval WHERE equipment_id=? AND "
        "recorded_to_ts IS NULL ORDER BY valid_from_ts", (eq,)).fetchall()]
    points = [r["id"] for r in db.conn.execute(
        "SELECT id FROM point_delivery WHERE equipment_id=? AND "
        "recorded_to_ts IS NULL ORDER BY valid_from_ts", (eq,)).fetchall()]
    return intervals, points


@pytest.mark.parametrize("seed_value", range(6))
def test_random_mixed_workload(db, clock, seed_value):
    rng = random.Random(seed_value)
    state = seed(db, clock)
    eq = state["equipment_id"]
    clock.tick(DAY)
    committed = 0

    for step in range(10):
        intervals, points = _current_ids(db, eq)
        if not intervals:
            break
        kind = rng.choice(["ownership", "split", "interrupt"])
        if kind == "ownership":
            owner = rng.choice(OWNERS)
            # Restate a random sub-window inside the seeded span.
            lo_day = rng.randint(P("2023-02-01") // DAY, P("2024-06-01") // DAY)
            lo = lo_day * DAY
            hi = lo + DAY * rng.randint(30, 300)
            tx = db.begin(kind="correction")
            tx.set_ownership(eq, owner, lo, hi)
            tx.commit()
            committed += 1
        elif kind == "split":
            target = rng.choice(intervals)
            row = db.conn.execute(
                "SELECT valid_from_ts, valid_to_ts FROM maintenance_interval "
                "WHERE id=?", (target,)).fetchone()
            start, end = row["valid_from_ts"], row["valid_to_ts"]
            hi = (end - DAY) if end is not None else start + DAY * 400
            if hi <= start + DAY:
                continue
            first_day = start // DAY + 1
            last_day = hi // DAY
            if last_day < first_day:
                continue
            cut = rng.randint(first_day, last_day) * DAY
            tx = db.begin(kind="split")
            tx.split_interval(eq, "M1", cut, supersedes_id=target)
            tx.commit()
            committed += 1
        else:
            doomed = db.begin(kind="correction")
            doomed.set_ownership(eq, rng.choice(OWNERS), P("2024-02-01"), P("2024-04-01"))
            doomed.split_interval(eq, "M1", P("2024-03-01"), supersedes_id=intervals[0])
            doomed.fail_after(1)
            with pytest.raises(TransactionAborted):
                doomed.commit()
            assert check_recovery(db.conn, doomed.txn_id).ok
        assert check_all(db.conn).ok, f"step {step} kind {kind}"

    assert committed > 0


def test_approvals_monotonic_under_random_workload(db, clock):
    rng = random.Random(99)
    state = seed(db, clock)
    eq = state["equipment_id"]
    for _ in range(8):
        clock.tick(rng.randint(0, 2))
        with db.begin(kind="correction") as tx:
            tx.set_ownership(eq, rng.choice(OWNERS),
                             P("2023-01-01"), P("2025-01-01"))
    rows = db.conn.execute(
        "SELECT approved_ts FROM txn_audit WHERE status='committed' "
        "ORDER BY txn_id").fetchall()
    stamps = [r["approved_ts"] for r in rows]
    assert all(a < b for a, b in zip(stamps, stamps[1:]))
    assert stamps[0] >= state["initial_ts"]
    assert check_all(db.conn).ok
