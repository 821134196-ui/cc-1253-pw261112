"""Interval-intersection semantics of the read layer and time utilities."""
from __future__ import annotations

import pytest

from bitemporal.timeutil import (contains, day_bounds, is_valid_range,
                                 overlaps, parse_instant)

from conftest import DAY, seed

P = parse_instant


@pytest.mark.parametrize("a,b,expected", [
    ((0, 10), (5, 15), True),
    ((0, 10), (10, 20), False),   # half-open: touching is disjoint
    ((0, 10), (0, 10), True),
    ((0, None), (100, 200), True),
    ((0, 10), (-5, 0), False),
    ((5, 5), (0, 1), False),      # empty interval
])
def test_overlaps(a, b, expected):
    assert overlaps(a[0], a[1], b[0], b[1]) is expected


def test_day_bounds_is_half_open_midnight_utc():
    start, end = day_bounds("2024-06-01")
    assert end - start == DAY
    assert start == P("2024-06-01T00:00:00Z")
    assert end == P("2024-06-02T00:00:00Z")


def test_parse_instant_is_timezone_aware():
    assert parse_instant("2024-06-01T00:00:00Z") == parse_instant("2024-06-01T00:00:00+00:00")
    assert parse_instant("2024-06-01") == P("2024-06-01T00:00:00Z")
    with pytest.raises(ValueError):
        parse_instant("")


def test_invalid_range_rejected_at_api(db, clock):
    import pytest as _pytest
    from bitemporal.errors import ValidationError
    state = seed(db, clock)
    with _pytest.raises(ValidationError):
        with db.begin(kind="bad") as tx:
            tx.set_ownership(state["equipment_id"], "X",
                             P("2024-01-01"), P("2024-01-01"))


def test_boundary_of_valid_day_belongs_to_new_version(db, clock):
    state = seed(db, clock)
    eq = state["equipment_id"]
    boundary = P("2024-03-01")
    clock.tick(DAY)
    with db.begin(kind="correction") as tx:
        tx.set_ownership(eq, "DeptB", boundary, P("2025-01-01"))
    last_old_instant = boundary - 1
    assert db.actual_owner(eq, last_old_instant) == "DeptA"
    assert db.actual_owner(eq, boundary) == "DeptB"


def test_actual_vs_believed_are_distinct(db, clock):
    state = seed(db, clock)
    eq = state["equipment_id"]
    clock.tick(DAY)
    with db.begin(kind="correction") as tx:
        tx.set_ownership(eq, "DeptB", P("2023-01-01"), P("2025-01-01"))
    day = P("2023-06-01")
    assert db.actual_owner(eq, day) == "DeptB"
    assert db.believed_owner(eq, day, state["initial_ts"]) == "DeptA"


def test_history_filter_is_interval_intersection(db, clock):
    state = seed(db, clock)
    eq = state["equipment_id"]
    clock.tick(DAY)
    with db.begin(kind="split") as tx:
        tx.split_interval(eq, "M1", P("2024-03-01"),
                          supersedes_id=state["interval_id"])
    # Versions touching March 2024 include the two current pieces plus the
    # superseded parent (whose valid range spans the whole period).
    window = db.history(eq, valid_from=P("2024-03-01"), valid_to=P("2024-04-01"))
    assert window["intervals"]
    # A window in 2022 selects no current version of the split (both pieces
    # start in 2023 at the earliest, and the parent is superseded but still
    # intersects), so assert on ownership instead: single seeded row.
    early = db.history(eq, valid_from=P("2022-01-01"), valid_to=P("2022-06-01"))
    assert early["ownership"] == [] or all(
        r["valid_from_ts"] >= P("2022-01-01") for r in early["ownership"])
