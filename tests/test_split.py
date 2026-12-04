"""Splitting maintenance intervals and re-homing their delivered points."""
from __future__ import annotations

from bitemporal.integrity import check_all
from bitemporal.timeutil import parse_instant as P

from conftest import DAY, seed

CUT = P("2024-01-01")


def _current_intervals(db, eq):
    return [dict(r) for r in db.conn.execute(
        "SELECT * FROM maintenance_interval WHERE equipment_id=? AND "
        "recorded_to_ts IS NULL ORDER BY valid_from_ts", (eq,)).fetchall()]


def _current_points(db, eq):
    return [dict(r) for r in db.conn.execute(
        "SELECT * FROM point_delivery WHERE equipment_id=? AND "
        "recorded_to_ts IS NULL ORDER BY point_key, valid_from_ts", (eq,)).fetchall()]


def test_split_creates_two_covering_pieces(db, clock):
    state = seed(db, clock)
    eq = state["equipment_id"]
    clock.tick(DAY)
    with db.begin(kind="split") as tx:
        tx.split_interval(eq, "M1", CUT, supersedes_id=state["interval_id"])
    pieces = _current_intervals(db, eq)
    assert len(pieces) == 2
    assert [p["split_seq"] for p in pieces] == [0, 1]
    assert pieces[0]["valid_to_ts"] == CUT
    assert pieces[1]["valid_from_ts"] == CUT
    assert pieces[0]["valid_from_ts"] == P("2023-01-01")
    assert pieces[1]["valid_to_ts"] == P("2025-01-01")
    # The two pieces share the superseded parent and both open at approval.
    assert {p["split_parent_id"] for p in pieces} == {state["interval_id"]}
    assert {p["recorded_from_ts"] for p in pieces} == {tx.approved_ts}
    assert check_all(db.conn).ok


def test_split_never_orphans_points(db, clock):
    state = seed(db, clock)
    eq = state["equipment_id"]
    clock.tick(DAY)
    with db.begin(kind="split") as tx:
        tx.split_interval(eq, "M1", CUT, supersedes_id=state["interval_id"])
    # Every current point hangs off a current interval version.
    current_interval_ids = {p["id"] for p in _current_intervals(db, eq)}
    points = _current_points(db, eq)
    assert points, "expected the two seeded points to survive"
    for point in points:
        assert point["maintenance_interval_id"] in current_interval_ids
    assert check_all(db.conn).ok


def test_point_straddling_cut_is_split_pointwise(db, clock):
    state = seed(db, clock)
    eq = state["equipment_id"]
    clock.tick(DAY)
    with db.begin(kind="split") as tx:
        tx.split_interval(eq, "M1", CUT, supersedes_id=state["interval_id"])
    pieces = _current_intervals(db, eq)
    # P2 spans 2023-07-01 .. 2025-01-01 and crosses the cut: it becomes two
    # children, one per piece, with the cut as their shared boundary.
    p2 = [p for p in _current_points(db, eq) if p["point_key"] == "P2"]
    assert len(p2) == 2
    left, right = sorted(p2, key=lambda p: p["valid_from_ts"])
    assert left["valid_to_ts"] == CUT
    assert right["valid_from_ts"] == CUT
    assert left["maintenance_interval_id"] != right["maintenance_interval_id"]
    assert left["valid_from_ts"] == P("2023-07-01")
    assert right["valid_to_ts"] == P("2025-01-01")
    # P1 lies wholly in the left piece and is not duplicated.
    p1 = [p for p in _current_points(db, eq) if p["point_key"] == "P1"]
    assert len(p1) == 1
    assert check_all(db.conn).ok


def test_split_is_visible_only_after_approval(db, clock):
    state = seed(db, clock)
    eq = state["equipment_id"]
    before_ts = state["latest_ts"]
    clock.tick(DAY)
    with db.begin(kind="split") as tx:
        tx.split_interval(eq, "M1", CUT, supersedes_id=state["interval_id"])
    after_ts = tx.approved_ts
    day = P("2024-06-01")
    old = db.as_of(day, before_ts, equipment_id=eq)
    new = db.as_of(day, after_ts, equipment_id=eq)
    old_p2 = [p for p in old["points"] if p["point_key"] == "P2"]
    new_p2 = [p for p in new["points"] if p["point_key"] == "P2"]
    assert len(old_p2) == 1
    assert len(new_p2) == 1
    assert old_p2[0]["interval_label"] == "M1"
    assert new_p2[0]["interval_label"].startswith("M1 (part 2)")


def test_refuses_to_split_a_superseded_interval(db, clock):
    import pytest
    from bitemporal.errors import ConflictError
    state = seed(db, clock)
    clock.tick(DAY)
    with db.begin(kind="split") as tx:
        tx.split_interval(state["equipment_id"], "M1", CUT,
                          supersedes_id=state["interval_id"])
    clock.tick(DAY)
    with pytest.raises(ConflictError):
        with db.begin(kind="split") as tx:
            tx.split_interval(state["equipment_id"], "M1", CUT,
                              supersedes_id=state["interval_id"])
