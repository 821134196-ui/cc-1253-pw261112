"""One admin transaction: correct ownership AND split intervals under it."""
from __future__ import annotations

import pytest

from bitemporal.errors import ConflictError
from bitemporal.integrity import check_all
from bitemporal.timeutil import parse_instant as P

from conftest import DAY, seed

CORRECT_FROM = P("2024-03-01")
CUT = P("2024-03-15")


def test_ownership_and_split_in_one_txn_share_one_approval(db, clock):
    state = seed(db, clock)
    eq = state["equipment_id"]
    clock.tick(DAY)
    with db.begin(kind="AdminCorrection") as tx:
        tx.set_ownership(eq, "DeptB", CORRECT_FROM, P("2025-01-01"))
        tx.split_interval(eq, "M1", CUT, supersedes_id=state["interval_id"])
    approval = tx.approved_ts
    # Every row this txn wrote carries the same approval instant.
    for table in ("equipment_ownership", "maintenance_interval", "point_delivery"):
        stamps = {r["recorded_from_ts"] for r in db.conn.execute(
            f"SELECT recorded_from_ts FROM {table} WHERE txn_id=?", (tx.txn_id,))}
        assert stamps == {approval}, (table, stamps)
    # And no `recorded_*` value anywhere uses a valid-time date.
    for table in ("equipment_ownership", "maintenance_interval", "point_delivery"):
        for row in db.conn.execute(
                f"SELECT recorded_from_ts, valid_from_ts FROM {table} "
                "WHERE recorded_to_ts IS NULL").fetchall():
            assert row["recorded_from_ts"] != row["valid_from_ts"]
    assert check_all(db.conn).ok


def test_both_corrections_visible_together(db, clock):
    state = seed(db, clock)
    eq = state["equipment_id"]
    before = state["latest_ts"]
    clock.tick(DAY)
    with db.begin(kind="AdminCorrection") as tx:
        tx.set_ownership(eq, "DeptB", CORRECT_FROM, P("2025-01-01"))
        tx.split_interval(eq, "M1", CUT, supersedes_id=state["interval_id"])
    approval = tx.approved_ts

    day = P("2024-06-01")
    old = db.as_of(day, before, equipment_id=eq)
    new = db.as_of(day, approval, equipment_id=eq)
    assert old["equipment"][0]["owner"] == "DeptA"
    assert new["equipment"][0]["owner"] == "DeptB"
    assert all(p["interval_label"] == "M1" for p in old["points"])
    assert any("part 2" in (p["interval_label"] or "") for p in new["points"])


def test_ownership_remainder_preserved_before_correction(db, clock):
    state = seed(db, clock)
    eq = state["equipment_id"]
    clock.tick(DAY)
    with db.begin(kind="AdminCorrection") as tx:
        tx.set_ownership(eq, "DeptB", CORRECT_FROM, P("2025-01-01"))
    current = [dict(r) for r in db.conn.execute(
        "SELECT owner, valid_from_ts, valid_to_ts FROM equipment_ownership "
        "WHERE equipment_id=? AND recorded_to_ts IS NULL ORDER BY valid_from_ts",
        (eq,)).fetchall()]
    assert [(r["owner"], r["valid_from_ts"], r["valid_to_ts"]) for r in current] == [
        ("DeptA", P("2023-01-01"), CORRECT_FROM),
        ("DeptB", CORRECT_FROM, P("2025-01-01")),
    ]
    assert check_all(db.conn).ok


def test_undoing_a_correction_restates_the_world(db, clock):
    """A later correction can put the old owner back without rewriting history."""
    state = seed(db, clock)
    eq = state["equipment_id"]
    clock.tick(DAY)
    with db.begin(kind="correction") as tx:
        tx.set_ownership(eq, "DeptB", CORRECT_FROM, P("2025-01-01"))
    first = tx.approved_ts
    clock.tick(DAY)
    with db.begin(kind="correction") as tx:
        tx.set_ownership(eq, "DeptA", CORRECT_FROM, P("2025-01-01"))
    second = tx.approved_ts

    day = P("2024-06-01")
    at_first = db.as_of(day, first, equipment_id=eq)
    at_second = db.as_of(day, second, equipment_id=eq)
    assert at_first["equipment"][0]["owner"] == "DeptB"
    assert at_second["equipment"][0]["owner"] == "DeptA"
    # The original DeptA row recorded before `first` is untouched.
    original = db.conn.execute(
        "SELECT valid_from_ts, valid_to_ts, recorded_from_ts, recorded_to_ts "
        "FROM equipment_ownership WHERE id=?", (state["initial_ownership_id"],)
    ).fetchone()
    assert original["valid_from_ts"] == P("2023-01-01")
    assert original["valid_to_ts"] == P("2025-01-01")
    assert original["recorded_from_ts"] == state["initial_ts"]
    assert original["recorded_to_ts"] == first
    assert check_all(db.conn).ok
