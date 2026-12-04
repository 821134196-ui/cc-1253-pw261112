"""Interrupted transactions must roll back completely, with no orphans and no
approval left behind.
"""
from __future__ import annotations

import pytest

from bitemporal.errors import TransactionAborted
from bitemporal.integrity import check_all, check_recovery
from bitemporal.timeutil import parse_instant as P

from conftest import DAY, seed

CUT = P("2024-03-15")


def _snapshot(db):
    """Rows that exist before an interrupted transaction, by table."""
    out = {}
    for table in ("equipment_ownership", "maintenance_interval", "point_delivery"):
        out[table] = {r["id"]: dict(r) for r in db.conn.execute(
            f"SELECT * FROM {table}").fetchall()}
    return out


def _assert_unchanged(db, before):
    after = _snapshot(db)
    for table, rows in before.items():
        assert set(after[table]) == set(rows), f"{table} row set changed"
        for row_id, old in rows.items():
            assert after[table][row_id] == old, f"{table} row {row_id} mutated"


@pytest.mark.parametrize("fail_after", [1, 2, 3])
def test_interrupt_after_n_ops_leaves_no_orphans(db, clock, fail_after):
    state = seed(db, clock)
    eq = state["equipment_id"]
    before = _snapshot(db)
    clock.tick(DAY)

    # The split re-homes the seeded points internally; the queued ops are
    # ownership, split, and an explicit reparent of a point from a different
    # interval, so 3 ops are available to interrupt between.
    other_eq = db.add_equipment("EQ-2", "Fan")
    with db.begin(kind="initial") as _:
        pass  # no-op transaction, keeps the audit monotonic
    with db.begin(kind="seed2") as s2:
        s2.add_interval(other_eq, "M2", "M2", P("2023-01-01"), P("2025-01-01"))
    other_interval = db.conn.execute(
        "SELECT id FROM maintenance_interval WHERE equipment_id=?", (other_eq,)
    ).fetchone()["id"]
    with db.begin(kind="delivery2") as d2:
        d2.add_point(other_eq, other_interval, "Q1", P("2023-01-01"), P("2025-01-01"))
    other_point = db.conn.execute(
        "SELECT id FROM point_delivery WHERE equipment_id=?", (other_eq,)
    ).fetchone()["id"]
    before = _snapshot(db)
    clock.tick(DAY)

    tx = db.begin(kind="AdminCorrection")
    tx.set_ownership(eq, "DeptB", P("2024-03-01"), P("2025-01-01"))
    tx.split_interval(eq, "M1", CUT, supersedes_id=state["interval_id"])
    tx.reparent_point(other_point, other_interval)
    tx.fail_after(fail_after)
    with pytest.raises(TransactionAborted):
        tx.commit()

    assert check_recovery(db.conn, tx.txn_id).ok
    _assert_unchanged(db, before)
    assert check_all(db.conn).ok


def test_interrupt_after_first_op_only(db, clock):
    """Failing inside the first op still leaves the prior version current."""
    state = seed(db, clock)
    eq = state["equipment_id"]
    before = _snapshot(db)
    clock.tick(DAY)

    tx = db.begin(kind="correction")
    tx.set_ownership(eq, "DeptB", P("2024-03-01"), P("2025-01-01"))
    tx.fail_after(1)
    with pytest.raises(TransactionAborted):
        tx.commit()

    assert check_recovery(db.conn, tx.txn_id).ok
    _assert_unchanged(db, before)
    # Crucially, the original ownership is still the current belief.
    current = db.conn.execute(
        "SELECT * FROM equipment_ownership WHERE equipment_id=? AND "
        "recorded_to_ts IS NULL", (eq,)).fetchall()
    assert len(current) == 1
    assert current[0]["owner"] == "DeptA"


def test_approval_never_stamped_for_interrupted_txn(db, clock):
    state = seed(db, clock)
    clock.tick(DAY)
    tx = db.begin(kind="AdminCorrection")
    tx.set_ownership(state["equipment_id"], "DeptB", P("2024-03-01"), P("2025-01-01"))
    tx.fail_after(1)
    with pytest.raises(TransactionAborted):
        tx.commit()
    # A replay after the crash must not be mistaken for the approval of the
    # aborted attempt: its approval is taken fresh from the clock.
    clock.tick(DAY * 2)
    with db.begin(kind="AdminCorrection") as retry:
        retry.set_ownership(state["equipment_id"], "DeptB",
                            P("2024-03-01"), P("2025-01-01"))
    assert retry.approved_ts >= clock.now() - 1
    assert retry.approved_ts != tx.txn_id  # sanity: not an id leak
    row = db.conn.execute(
        "SELECT recorded_from_ts FROM equipment_ownership WHERE "
        "txn_id=? AND recorded_to_ts IS NULL", (retry.txn_id,)).fetchone()
    assert row["recorded_from_ts"] == retry.approved_ts
    assert check_all(db.conn).ok


def test_injected_exception_type_is_respected(db, clock):
    state = seed(db, clock)
    clock.tick(DAY)

    class Boom(RuntimeError):
        pass

    tx = db.begin(kind="split")
    tx.split_interval(state["equipment_id"], "M1", CUT,
                      supersedes_id=state["interval_id"])
    tx.fail_after(1, exception=Boom)
    with pytest.raises(Boom):
        tx.commit()
    assert check_recovery(db.conn, tx.txn_id).ok


def test_retry_after_interrupt_succeeds_cleanly(db, clock):
    state = seed(db, clock)
    eq = state["equipment_id"]
    clock.tick(DAY)

    doomed = db.begin(kind="AdminCorrection")
    doomed.set_ownership(eq, "DeptB", P("2024-03-01"), P("2025-01-01"))
    doomed.split_interval(eq, "M1", CUT, supersedes_id=state["interval_id"])
    doomed.fail_after(2)
    with pytest.raises(TransactionAborted):
        doomed.commit()

    clock.tick(DAY)
    with db.begin(kind="AdminCorrection") as tx:
        tx.set_ownership(eq, "DeptB", P("2024-03-01"), P("2025-01-01"))
        tx.split_interval(eq, "M1", CUT, supersedes_id=state["interval_id"])

    assert check_all(db.conn).ok
    current_owner = db.as_of(P("2024-06-01"), tx.approved_ts, equipment_id=eq)
    assert current_owner["equipment"][0]["owner"] == "DeptB"


def test_disk_database_recovers_across_reopen(tmp_path):
    """A half-written transaction interrupted by a 'crash' must not survive
    the next process open."""
    from bitemporal import ManualClock, open_db

    db_path = str(tmp_path / "ledger.db")
    clock = ManualClock(P("2024-01-01"))
    db = open_db(db_path, clock=clock)
    state = seed(db, clock)
    eq = state["equipment_id"]

    tx = db.begin(kind="AdminCorrection")
    tx.set_ownership(eq, "DeptB", P("2024-03-01"), P("2025-01-01"))
    tx.split_interval(eq, "M1", CUT, supersedes_id=state["interval_id"])
    tx.fail_after(2)
    with pytest.raises(TransactionAborted):
        tx.commit()
    assert check_recovery(db.conn, tx.txn_id).ok
    db.close()

    # Reopen as a fresh process would: nothing of the aborted txn remains.
    reopened = open_db(db_path, clock=clock)
    try:
        assert reopened.conn.execute(
            "SELECT 1 FROM txn_audit WHERE txn_id=?", (tx.txn_id,)).fetchone() is None
        assert check_all(reopened.conn).ok
        assert reopened.actual_owner(eq, P("2024-06-01")) == "DeptA"
        # The orphan/current-version checks still pass on the recovered file.
        orphans = reopened.conn.execute(
            "SELECT COUNT(*) AS n FROM point_delivery p JOIN maintenance_interval i "
            "ON i.id=p.maintenance_interval_id WHERE p.recorded_to_ts IS NULL "
            "AND i.recorded_to_ts IS NOT NULL").fetchone()["n"]
        assert orphans == 0
    finally:
        reopened.close()

