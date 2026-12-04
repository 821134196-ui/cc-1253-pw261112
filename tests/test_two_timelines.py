"""The two timelines stay independent."""
from __future__ import annotations

from bitemporal.integrity import check_all
from bitemporal.timeutil import parse_instant as P

from conftest import DAY, seed


def test_approval_is_clock_time_not_business_date(db, clock):
    state = seed(db, clock)
    # The seed's valid-time starts in 2023; approval is the 2024 clock time.
    row = db.conn.execute(
        "SELECT recorded_from_ts FROM equipment_ownership WHERE id=?",
        (state["initial_ownership_id"],)).fetchone()
    assert row["recorded_from_ts"] == P("2024-01-01")
    assert row["recorded_from_ts"] != P("2023-01-01")
    assert check_all(db.conn).ok


def test_correction_cannot_backdate_approval(db, clock):
    state = seed(db, clock)
    clock.tick(DAY)
    approval = clock.now()
    with db.begin(kind="correction") as tx:
        tx.set_ownership(state["equipment_id"], "DeptB",
                         P("2024-06-01"), P("2025-01-01"))
    # Even though the corrected valid window starts in the past (2024-06-01
    # is after the seed but the API has no approval argument), the approval
    # is the clock's current instant, not the valid_from date.
    assert tx.approved_ts == approval
    rows = db.conn.execute(
        "SELECT recorded_from_ts, valid_from_ts FROM equipment_ownership "
        "WHERE equipment_id=? AND recorded_to_ts IS NULL",
        (state["equipment_id"],)).fetchall()
    for row in rows:
        assert row["recorded_from_ts"] == approval
        assert row["recorded_from_ts"] >= state["initial_ts"]
    assert check_all(db.conn).ok


def test_two_timelines_answer_differently(db, clock):
    state = seed(db, clock)
    eq = state["equipment_id"]
    valid_day = P("2024-06-01")

    before = db.as_of(valid_day, state["initial_ts"], equipment_id=eq)
    assert before["equipment"][0]["owner"] == "DeptA"

    clock.tick(DAY)
    with db.begin(kind="correction") as tx:
        tx.set_ownership(eq, "DeptB", P("2024-01-01"), P("2025-01-01"))
    correction_ts = tx.approved_ts

    after = db.as_of(valid_day, correction_ts, equipment_id=eq)
    assert after["equipment"][0]["owner"] == "DeptB"

    # The past belief is still queryable: at the earlier recorded instant the
    # system still thought DeptA.
    historic = db.as_of(valid_day, state["initial_ts"], equipment_id=eq)
    assert historic["equipment"][0]["owner"] == "DeptA"
    assert check_all(db.conn).ok


def test_approvals_are_strictly_ordered(db, clock):
    state = seed(db, clock)
    for delta, owner in ((1, "DeptB"), (2, "DeptC")):
        clock.tick(delta)
        with db.begin(kind="correction") as tx:
            tx.set_ownership(state["equipment_id"], owner,
                             P("2024-01-01"), P("2025-01-01"))
    approvals = [r["approved_ts"] for r in db.conn.execute(
        "SELECT approved_ts FROM txn_audit WHERE status='committed' "
        "ORDER BY approved_ts").fetchall()]
    assert approvals == sorted(approvals)
    assert len(set(approvals)) == len(approvals)
    assert check_all(db.conn).ok
