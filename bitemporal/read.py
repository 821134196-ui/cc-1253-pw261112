"""Bitemporal read helpers.

Every read is an interval intersection:

    row is relevant at valid_at  when valid_from_ts <= valid_at < valid_to_ts
    row was known at recorded_at when recorded_from_ts <= recorded_at <
                                    recorded_to_ts

So `as_of(v, r)` answers: using only what the system had approved by time
`r`, who owned the equipment / what did the delivery tree look like on date
`v`?  Running the same query twice with different `r` is what distinguishes
"who actually owned it" from "who the system thought owned it".
"""
from __future__ import annotations

import sqlite3

from .timeutil import overlaps


def latest_recorded_at(conn: sqlite3.Connection) -> int:
    """The most recent approval instant; queries at this point see today's truth."""
    row = conn.execute(
        "SELECT MAX(approved_ts) AS ts FROM txn_audit WHERE status='committed'"
    ).fetchone()
    return int(row["ts"]) if row and row["ts"] is not None else 0


def actual_owner(conn: sqlite3.Connection, equipment_id: int, valid_at: int) -> str | None:
    """Who owned the equipment on `valid_at`, according to *today's* belief."""
    row = ownership_at(conn, equipment_id, valid_at, latest_recorded_at(conn))
    return row["owner"] if row else None


def believed_owner(conn: sqlite3.Connection, equipment_id: int,
                   valid_at: int, recorded_at: int) -> str | None:
    """Who the system *believed* owned the equipment on `valid_at`, as of
    `recorded_at`."""
    row = ownership_at(conn, equipment_id, valid_at, recorded_at)
    return row["owner"] if row else None


def ownership_at(conn: sqlite3.Connection, equipment_id: int,
                 valid_at: int, recorded_at: int) -> dict | None:
    """The single ownership version believed at `recorded_at` for `valid_at`."""
    rows = conn.execute(
        "SELECT * FROM equipment_ownership WHERE equipment_id=? AND "
        "valid_from_ts <= ? AND (valid_to_ts IS NULL OR ? < valid_to_ts) AND "
        "recorded_from_ts <= ? AND (recorded_to_ts IS NULL OR ? < recorded_to_ts) "
        "ORDER BY recorded_from_ts DESC, id DESC",
        (equipment_id, valid_at, valid_at, recorded_at, recorded_at),
    ).fetchall()
    if not rows:
        return None
    return dict(rows[0])


def as_of(conn: sqlite3.Connection, valid_at: int, recorded_at: int,
          equipment_id: int | None = None) -> dict:
    """Snapshot of ownership + delivery tree as approved by `recorded_at`."""
    equipment_ids = ([equipment_id] if equipment_id is not None else
                     [int(r["id"]) for r in conn.execute("SELECT id FROM equipment")])
    result: dict = {"valid_at": valid_at, "recorded_at": recorded_at,
                    "equipment": [], "points": []}
    for eq_id in equipment_ids:
        row = ownership_at(conn, eq_id, valid_at, recorded_at)
        if row is not None:
            result["equipment"].append({
                "equipment_id": eq_id, "owner": row["owner"],
                "ownership_id": row["id"],
                "valid_from_ts": row["valid_from_ts"],
                "valid_to_ts": row["valid_to_ts"],
            })
    for row in conn.execute(
            "SELECT * FROM point_delivery WHERE valid_from_ts <= ? AND "
            "(valid_to_ts IS NULL OR ? < valid_to_ts) AND "
            "recorded_from_ts <= ? AND (recorded_to_ts IS NULL OR ? < recorded_to_ts) "
            "ORDER BY equipment_id, point_key, recorded_from_ts DESC, id DESC",
            (valid_at, valid_at, recorded_at, recorded_at)).fetchall():
        entry = dict(row)
        parent = owner_interval_version(conn, row, recorded_at)
        entry["interval_label"] = parent["label"] if parent else None
        entry["interval_id"] = parent["id"] if parent else None
        result["points"].append(entry)
    return result


def owner_interval_version(conn: sqlite3.Connection,
                           point: sqlite3.Row, recorded_at: int) -> dict | None:
    """Find the interval version that was current at `recorded_at` and covers
    the point, following supersession/split chains when the stored parent
    version has since been superseded."""
    target = point["maintenance_interval_id"]
    row = conn.execute(
        "SELECT * FROM maintenance_interval WHERE id=? AND "
        "recorded_from_ts <= ? AND (recorded_to_ts IS NULL OR ? < recorded_to_ts)",
        (target, recorded_at, recorded_at)).fetchone()
    if row is not None:
        return dict(row)
    # The stored parent may itself be superseded after `recorded_at`; walk
    # the split tree down to a covering descendant current at `recorded_at`.
    parent = conn.execute("SELECT * FROM maintenance_interval WHERE id=?",
                          (target,)).fetchone()
    if parent is None:
        return None
    return _cover_descendant(conn, parent, point, recorded_at, seen=set())


def _cover_descendant(conn, parent, point, recorded_at, seen) -> dict | None:
    if parent["id"] in seen:
        return None
    seen.add(parent["id"])
    children = conn.execute(
        "SELECT * FROM maintenance_interval WHERE split_parent_id=? "
        "ORDER BY split_seq, id", (parent["id"],)).fetchall()
    for child in children:
        if overlaps(child["valid_from_ts"], child["valid_to_ts"],
                    point["valid_from_ts"], point["valid_to_ts"]) and \
                child["recorded_from_ts"] <= recorded_at and \
                (child["recorded_to_ts"] is None or recorded_at < child["recorded_to_ts"]):
            return dict(child)
    for child in children:
        deeper = _cover_descendant(conn, child, point, recorded_at, seen)
        if deeper is not None:
            return deeper
    return None


def history(conn: sqlite3.Connection, equipment_id: int,
            valid_from: int | None = None, valid_to: int | None = None) -> dict:
    """Full two-timeline history for one equipment, both axes ordered.

    Optional `valid_from`/`valid_to` filter versions whose valid range
    intersects `[valid_from, valid_to)`.  A one-sided bound is treated as an
    open-ended window on the other side.
    """
    def relevant(row) -> bool:
        if valid_from is None and valid_to is None:
            return True
        if valid_to is None:
            return overlaps(row["valid_from_ts"], row["valid_to_ts"],
                            valid_from, None)
        if valid_from is None:
            return row["valid_from_ts"] < valid_to
        return overlaps(row["valid_from_ts"], row["valid_to_ts"],
                        valid_from, valid_to)

    ownership = [dict(r) for r in conn.execute(
        "SELECT * FROM equipment_ownership WHERE equipment_id=? ORDER BY "
        "recorded_from_ts, id", (equipment_id,)).fetchall() if relevant(r)]
    intervals = [dict(r) for r in conn.execute(
        "SELECT * FROM maintenance_interval WHERE equipment_id=? ORDER BY "
        "recorded_from_ts, id", (equipment_id,)).fetchall() if relevant(r)]
    points = [dict(r) for r in conn.execute(
        "SELECT * FROM point_delivery WHERE equipment_id=? ORDER BY "
        "recorded_from_ts, id", (equipment_id,)).fetchall() if relevant(r)]
    txns = [dict(r) for r in conn.execute(
        "SELECT * FROM txn_audit WHERE txn_id IN (SELECT txn_id FROM "
        "equipment_ownership WHERE equipment_id=? UNION SELECT txn_id FROM "
        "maintenance_interval WHERE equipment_id=? UNION SELECT txn_id FROM "
        "point_delivery WHERE equipment_id=?) ORDER BY approved_ts, txn_id",
        (equipment_id, equipment_id, equipment_id)).fetchall()]
    return {"equipment_id": equipment_id, "ownership": ownership,
            "intervals": intervals, "points": points, "transactions": txns}
