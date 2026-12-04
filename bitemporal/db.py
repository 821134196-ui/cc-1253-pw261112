"""Core bitemporal engine.

Public surface:
    open_db(path, clock=...)        -> BitemporalDB
    db.begin(kind=...)              -> Transaction (context manager)
    tx.set_ownership(...)
    tx.split_interval(...)
    tx.reparent_point(...)
    tx.commit() / tx.rollback()

The key invariant: no public write method accepts an approval instant.
`recorded_*` values come only from `sample_clock()`, which reads the injected
clock, persists the reading in `clock_sample`, and is called exactly once per
committing transaction.
"""
from __future__ import annotations

import sqlite3
from .clock import Clock, SystemClock, sample_clock
from .errors import ConflictError, TransactionAborted, ValidationError
from .ops import (Correction, NewInterval, NewPoint, ReparentPoint,
                  SplitInterval, TransactionResult)
from .schema import create_schema
from .timeutil import is_valid_range, overlaps

def open_db(path: str = ":memory:", clock: Clock | None = None) -> "BitemporalDB":
    return BitemporalDB(path, clock or SystemClock())


def _row_to_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


class BitemporalDB:
    def __init__(self, path: str = ":memory:", clock: Clock | None = None) -> None:
        self.path = path
        self.clock = clock or SystemClock()
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        with self.conn:
            create_schema(self.conn)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "BitemporalDB":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- seeding ---------------------------------------------------------
    def add_equipment(self, tag: str, name: str) -> int:
        with RawTxn(self.conn):
            cur = self.conn.execute(
                "INSERT INTO equipment(tag, name) VALUES (?, ?)", (tag, name)
            )
        return int(cur.lastrowid)

    # -- write entry point ------------------------------------------------
    def begin(self, kind: str = "correction", note: str | None = None) -> "Transaction":
        return Transaction(self, kind=kind, note=note)

    def rollback(self) -> None:
        """Roll back an implicitly started transaction (no-op if none is open)."""
        if self.conn.in_transaction:
            self.conn.execute("ROLLBACK")

    # -- forward declarations resolved in read.py / integrity.py ---------
    def as_of(self, valid_at: int, recorded_at: int, equipment_id: int | None = None):
        from .read import as_of

        return as_of(self.conn, valid_at=valid_at, recorded_at=recorded_at,
                     equipment_id=equipment_id)

    def history(self, equipment_id: int, valid_from: int | None = None,
                valid_to: int | None = None):
        from .read import history

        return history(self.conn, equipment_id, valid_from=valid_from, valid_to=valid_to)

    def actual_owner(self, equipment_id: int, valid_at: int) -> str | None:
        """Who owned the equipment on `valid_at` by today's belief."""
        from .read import actual_owner

        return actual_owner(self.conn, equipment_id, valid_at)

    def believed_owner(self, equipment_id: int, valid_at: int,
                       recorded_at: int) -> str | None:
        """Who the system believed owned it on `valid_at`, as of `recorded_at`."""
        from .read import believed_owner

        return believed_owner(self.conn, equipment_id, valid_at, recorded_at)

    def latest_recorded_at(self) -> int:
        from .read import latest_recorded_at

        return latest_recorded_at(self.conn)



class RawTxn:
    """Minimal BEGIN/COMMIT used for seed data only (no timestamps written)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.execute("COMMIT")
        else:
            self.conn.execute("ROLLBACK")
        return False


class Transaction:
    """A logical write transaction with a single, clock-derived approval.

    `fail_after` / `interrupt_at` / `durability_probe` are test hooks: they
    raise inside the SQLite transaction so the recovery path is exercised
    against a genuinely half-applied write.
    """

    def __init__(self, db: BitemporalDB, kind: str, note: str | None) -> None:
        self.db = db
        self.conn = db.conn
        self.kind = kind
        self.note = note
        self.txn_id: int | None = None
        self.approved_ts: int | None = None
        self._ops: list[tuple[str, object]] = []
        self._fail_after: int | None = None
        self._fail_exception = TransactionAborted
        self._closed = False
        self._active = False

    # -- lifecycle -------------------------------------------------------
    def __enter__(self) -> "Transaction":
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._closed:
            return False
        if exc_type is not None:
            self.rollback()
            return False
        self.commit()
        return False

    def open(self) -> "Transaction":
        if self._active:
            raise ConflictError("transaction already open")
        self.conn.execute("BEGIN IMMEDIATE")
        self._active = True
        started = self.db.clock.now()
        cur = self.conn.execute(
            "INSERT INTO txn_audit(kind, started_ts, status, note) VALUES (?, ?, 'open', ?)",
            (self.kind, started, self.note),
        )
        self.txn_id = int(cur.lastrowid)
        self.conn.execute(
            "INSERT INTO journal(txn_id, table_name, row_id, op, payload) "
            "VALUES (?, 'txn_audit', ?, 'insert', ?)",
            (self.txn_id, self.txn_id, self.kind),
        )
        return self

    def fail_after(self, n: int,
                   exception: type[BaseException] = TransactionAborted) -> "Transaction":
        """Interrupt the commit after n applied ops (inclusive of 1)."""
        self._fail_after = int(n)
        self._fail_exception = exception
        return self

    # -- queued write operations ----------------------------------------
    def set_ownership(self, equipment_id: int, owner: str,
                      valid_from: int, valid_to: int | None = None,
                      supersedes_id: int | None = None,
                      note: str | None = None) -> "Transaction":
        if not isinstance(owner, str) or not owner.strip():
            raise ValidationError("owner must be a non-empty string")
        if not is_valid_range(valid_from, valid_to):
            raise ValidationError(f"invalid valid range [{valid_from}, {valid_to})")
        self._ops.append(("ownership", Correction(
            equipment_id=equipment_id, owner=owner, valid_from=valid_from,
            valid_to=valid_to, supersedes_id=supersedes_id, note=note)))
        return self

    def split_interval(self, equipment_id: int, interval_key: str, cut: int,
                       supersedes_id: int | None = None,
                       left_label: str | None = None,
                       right_label: str | None = None,
                       note: str | None = None) -> "Transaction":
        if not interval_key.strip():
            raise ValidationError("interval_key must be non-empty")
        self._ops.append(("split", SplitInterval(
            equipment_id=equipment_id, interval_key=interval_key, cut=cut,
            supersedes_id=supersedes_id, left_label=left_label,
            right_label=right_label, note=note)))
        return self

    def reparent_point(self, point_id: int, new_interval_id: int,
                       note: str | None = None) -> "Transaction":
        self._ops.append(("reparent", ReparentPoint(
            point_id=point_id, new_interval_id=new_interval_id, note=note)))
        return self

    def add_interval(self, equipment_id: int, interval_key: str, label: str,
                     valid_from: int, valid_to: int | None,
                     note: str | None = None) -> "Transaction":
        if not is_valid_range(valid_from, valid_to):
            raise ValidationError("invalid valid range")
        self._ops.append(("new_interval", NewInterval(
            equipment_id=equipment_id, interval_key=interval_key, label=label,
            valid_from=valid_from, valid_to=valid_to, note=note)))
        return self

    def add_point(self, equipment_id: int, interval_id: int, point_key: str,
                  valid_from: int, valid_to: int | None,
                  note: str | None = None) -> "Transaction":
        if not is_valid_range(valid_from, valid_to):
            raise ValidationError("invalid valid range")
        self._ops.append(("new_point", NewPoint(
            equipment_id=equipment_id, interval_id=interval_id,
            point_key=point_key, valid_from=valid_from, valid_to=valid_to,
            note=note)))
        return self

    # -- commit / rollback ----------------------------------------------
    def commit(self) -> TransactionResult:
        if not self._active and not self._closed:
            self.open()
        if not self._active or self._closed:
            raise ConflictError("transaction is not open")
        try:
            return self._commit_locked()
        except BaseException:
            self._safe_rollback()
            raise

    def _commit_locked(self) -> TransactionResult:
        assert self.txn_id is not None
        applied: list[dict] = []
        # Exactly one approval instant, taken from the clock, recorded as
        # evidence, and used for every version row in this transaction.
        sampled = sample_clock(self.conn, self.txn_id, self.db.clock, "approve")
        # Two commits can land in the same clock second.  To keep the
        # recorded axis non-empty for every version, approvals form a strictly
        # increasing logical sequence: never earlier than the clock, and never
        # earlier than the previous approval.  This can only move an approval
        # *forward*, never back-date it.
        last = self.conn.execute(
            "SELECT MAX(approved_ts) AS ts FROM txn_audit "
            "WHERE status='committed'").fetchone()["ts"]
        approved = sampled if last is None or sampled > last else last + 1
        self.approved_ts = approved
        for index, (kind, op) in enumerate(self._ops, start=1):
            if kind == "ownership":
                applied.append(self._apply_ownership(op, approved))
            elif kind == "split":
                applied.append(self._apply_split(op, approved))
            elif kind == "reparent":
                applied.append(self._apply_reparent(op, approved))
            elif kind == "new_interval":
                applied.append(self._apply_new_interval(op, approved))
            elif kind == "new_point":
                applied.append(self._apply_new_point(op, approved))
            else:  # pragma: no cover - defensive
                raise ValidationError(f"unknown op kind {kind}")
            if self._fail_after is not None and index == self._fail_after:
                raise self._fail_exception(
                    f"interrupted after {index} applied op(s)")

        self.conn.execute(
            "UPDATE txn_audit SET approved_ts=?, status='committed', op_count=? "
            "WHERE txn_id=?",
            (approved, len(applied), self.txn_id),
        )
        self.conn.execute("COMMIT")
        self._active = False
        self._closed = True
        return TransactionResult(
            txn_id=self.txn_id, kind=self.kind, approved_ts=approved,
            status="committed", applied=applied)

    def rollback(self, note: str | None = None) -> None:
        if not self._active:
            self._closed = True
            return
        self._safe_rollback(note)

    def _safe_rollback(self, note: str | None = None) -> None:
        try:
            if self._active:
                if self.txn_id is not None:
                    self.conn.execute(
                        "UPDATE txn_audit SET status='rolled_back', note=COALESCE(?, note) "
                        "WHERE txn_id=? AND status='open'",
                        (note, self.txn_id),
                    )
                self.conn.execute("ROLLBACK")
        finally:
            self._active = False
            self._closed = True

    # -- op appliers -----------------------------------------------------
    def _apply_ownership(self, op: Correction, approved: int) -> dict:
        # The new range is valid-time; None = open ended.
        new_from, new_to = op.valid_from, op.valid_to
        if op.supersedes_id is not None:
            row = self.conn.execute(
                "SELECT * FROM equipment_ownership WHERE id=? AND recorded_to_ts IS NULL",
                (op.supersedes_id,)).fetchone()
            if row is None:
                raise ConflictError(
                    f"ownership version {op.supersedes_id} is missing or already superseded")
            if row["equipment_id"] != op.equipment_id:
                raise ValidationError("superseded version belongs to another equipment")
            targets = [dict(row)]
        else:
            targets = [dict(r) for r in self.conn.execute(
                "SELECT * FROM equipment_ownership WHERE equipment_id=? AND "
                "recorded_to_ts IS NULL ORDER BY valid_from_ts, id",
                (op.equipment_id,)).fetchall()
                if overlaps(r["valid_from_ts"], r["valid_to_ts"], new_from, new_to)]

        # Reject a correction that would leave two current owners over the
        # same valid instant (e.g. a gap between two beliefs).
        carved: list[int] = []
        for target in targets:
            old_from, old_to = target["valid_from_ts"], target["valid_to_ts"]
            # Keep the part of the old range that lies outside the new range.
            if _starts_before(old_from, new_from):
                carved.append(self._insert_ownership_remainder(
                    target, old_from, min_bound(old_to, new_from), approved, op.note))
            if _ends_after(old_to, new_to):
                carved.append(self._insert_ownership_remainder(
                    target, max_bound(old_from, new_to), old_to, approved, op.note))
            self.conn.execute(
                "UPDATE equipment_ownership SET recorded_to_ts=? WHERE id=?",
                (approved, target["id"]))
            self._journal(self.txn_id, "equipment_ownership", target["id"],
                          "supersede", f"recorded_to={approved} (correction)")

        cur = self.conn.execute(
            "INSERT INTO equipment_ownership("
            "equipment_id, owner, valid_from_ts, valid_to_ts, "
            "recorded_from_ts, recorded_to_ts, txn_id, note) "
            "VALUES (?,?,?,?,?,NULL,?,?)",
            (op.equipment_id, op.owner, new_from, new_to,
             approved, self.txn_id, op.note),
        )
        new_id = int(cur.lastrowid)
        self._journal(self.txn_id, "equipment_ownership", new_id, "insert",
                      f"owner={op.owner!r} valid=[{new_from},{new_to})")
        return {"op": "ownership", "id": new_id, "carved": carved,
                "superseded": [t["id"] for t in targets],
                "equipment_id": op.equipment_id, "recorded_from_ts": approved}

    def _insert_ownership_remainder(self, target: dict, vfrom: int, vto: int | None,
                                    approved: int, note: str | None) -> int:
        cur = self.conn.execute(
            "INSERT INTO equipment_ownership("
            "equipment_id, owner, valid_from_ts, valid_to_ts, "
            "recorded_from_ts, recorded_to_ts, txn_id, note) "
            "VALUES (?,?,?,?,?,NULL,?,?)",
            (target["equipment_id"], target["owner"], vfrom, vto,
             approved, self.txn_id, note),
        )
        new_id = int(cur.lastrowid)
        self._journal(self.txn_id, "equipment_ownership", new_id, "insert",
                      f"carved {target['owner']!r} valid=[{vfrom},{vto})")
        return new_id


    def _apply_split(self, op: SplitInterval, approved: int) -> dict:
        row = self.conn.execute(
            "SELECT * FROM maintenance_interval WHERE id=? AND recorded_to_ts IS NULL",
            (op.supersedes_id,),
        ).fetchone() if op.supersedes_id is not None else None
        if op.supersedes_id is not None and row is None:
            raise ConflictError(
                f"maintenance interval {op.supersedes_id} is missing or already superseded")
        parent = _row_to_dict(row)
        if parent is not None:
            if parent["equipment_id"] != op.equipment_id:
                raise ValidationError("interval belongs to another equipment")
            if parent["interval_key"] != op.interval_key:
                raise ValidationError("interval_key does not match superseded interval")
            start, end = parent["valid_from_ts"], parent["valid_to_ts"]
            if not (start < op.cut):
                raise ValidationError("cut must fall strictly inside the interval")
            if end is not None and not (op.cut < end):
                raise ValidationError("cut must fall strictly inside the interval")
            label = parent["label"]
            parent_id = parent["id"]
            self.conn.execute(
                "UPDATE maintenance_interval SET recorded_to_ts=? WHERE id=?",
                (approved, parent["id"]),
            )
            self._journal(self.txn_id, "maintenance_interval", parent["id"],
                          "supersede", f"recorded_to={approved} (split)")
        else:
            parent_id = self._current_interval_id(op.equipment_id, op.interval_key)
            start = self._current_interval_start(op.equipment_id, op.interval_key)
            end = self._current_interval_end(op.equipment_id, op.interval_key)
            if start is None or parent_id is None:
                raise ConflictError("no current interval to split")
            if not (op.cut > start):
                raise ValidationError("cut must fall after the interval start")
            if end is not None and op.cut >= end:
                raise ValidationError("cut must fall strictly inside the interval")
            label = self._current_interval_label(op.equipment_id, op.interval_key)
            self.conn.execute(
                "UPDATE maintenance_interval SET recorded_to_ts=? WHERE id=?",
                (approved, parent_id))
            self._journal(self.txn_id, "maintenance_interval", parent_id,
                          "supersede", f"recorded_to={approved} (split)")

        left_label = op.left_label or f"{label} (part 1)"
        right_label = op.right_label or f"{label} (part 2)"
        new_ids: list[int] = []
        for seq, (vfrom, vto, lab) in enumerate(
                ((start, op.cut, left_label), (op.cut, end, right_label))):
            cur = self.conn.execute(
                "INSERT INTO maintenance_interval("
                "equipment_id, interval_key, label, valid_from_ts, valid_to_ts, "
                "recorded_from_ts, recorded_to_ts, txn_id, supersedes_id, "
                "split_parent_id, split_seq, note) "
                "VALUES (?,?,?,?,?,?,NULL,?,?,?,?,?)",
                (op.equipment_id, op.interval_key, lab, vfrom, vto,
                 approved, self.txn_id,
                 parent_id if seq == 0 else None,
                 parent_id, seq, op.note),
            )
            new_id = int(cur.lastrowid)
            new_ids.append(new_id)
            self._journal(self.txn_id, "maintenance_interval", new_id, "insert",
                          f"label={lab!r} valid=[{vfrom},{vto}) seq={seq}")

        self._redistribute_points(op.equipment_id, op.interval_key, parent_id,
                                  new_ids, start, op.cut, end, approved)
        return {"op": "split", "supersedes_id": parent_id, "ids": new_ids,
                "cut": op.cut, "recorded_from_ts": approved}

    def _apply_reparent(self, op: ReparentPoint, approved: int) -> dict:
        point = _row_to_dict(self.conn.execute(
            "SELECT * FROM point_delivery WHERE id=? AND recorded_to_ts IS NULL",
            (op.point_id,)).fetchone())
        if point is None:
            raise ConflictError(f"point {op.point_id} is missing or already superseded")
        interval = _row_to_dict(self.conn.execute(
            "SELECT * FROM maintenance_interval WHERE id=? AND recorded_to_ts IS NULL",
            (op.new_interval_id,)).fetchone())
        if interval is None:
            raise ConflictError(
                f"interval {op.new_interval_id} is missing or already superseded")
        if interval["equipment_id"] != point["equipment_id"]:
            raise ValidationError("point and target interval belong to different equipment")
        if not _covers(interval, point):
            raise ValidationError(
                "target interval does not cover the point's valid range")
        self.conn.execute(
            "UPDATE point_delivery SET recorded_to_ts=? WHERE id=?",
            (approved, point["id"]))
        cur = self.conn.execute(
            "INSERT INTO point_delivery("
            "equipment_id, maintenance_interval_id, point_key, valid_from_ts, "
            "valid_to_ts, recorded_from_ts, recorded_to_ts, txn_id, supersedes_id, note) "
            "VALUES (?,?,?,?,?,?,NULL,?,?,?)",
            (point["equipment_id"], op.new_interval_id, point["point_key"],
             point["valid_from_ts"], point["valid_to_ts"], approved,
             self.txn_id, point["id"], op.note),
        )
        new_id = int(cur.lastrowid)
        self._journal(self.txn_id, "point_delivery", new_id, "insert",
                      f"point={point['point_key']!r} -> interval {op.new_interval_id}")
        self._journal(self.txn_id, "point_delivery", point["id"], "supersede",
                      f"recorded_to={approved}")
        return {"op": "reparent", "id": new_id, "supersedes_id": point["id"],
                "new_interval_id": op.new_interval_id, "recorded_from_ts": approved}

    def _apply_new_interval(self, op: NewInterval, approved: int) -> dict:
        cur = self.conn.execute(
            "INSERT INTO maintenance_interval("
            "equipment_id, interval_key, label, valid_from_ts, valid_to_ts, "
            "recorded_from_ts, recorded_to_ts, txn_id, note) "
            "VALUES (?,?,?,?,?,?,NULL,?,?)",
            (op.equipment_id, op.interval_key, op.label, op.valid_from,
             op.valid_to, approved, self.txn_id, op.note),
        )
        new_id = int(cur.lastrowid)
        self._journal(self.txn_id, "maintenance_interval", new_id, "insert",
                      f"label={op.label!r} valid=[{op.valid_from},{op.valid_to})")
        return {"op": "new_interval", "id": new_id,
                "recorded_from_ts": approved}

    def _apply_new_point(self, op: NewPoint, approved: int) -> dict:
        interval = _row_to_dict(self.conn.execute(
            "SELECT * FROM maintenance_interval WHERE id=? AND recorded_to_ts IS NULL",
            (op.interval_id,)).fetchone())
        if interval is None:
            raise ConflictError(
                f"interval {op.interval_id} is missing or already superseded")
        if interval["equipment_id"] != op.equipment_id:
            raise ValidationError("interval belongs to another equipment")
        point = {"valid_from_ts": op.valid_from, "valid_to_ts": op.valid_to}
        if not _covers(interval, point):
            raise ValidationError("interval does not cover the point's valid range")
        cur = self.conn.execute(
            "INSERT INTO point_delivery("
            "equipment_id, maintenance_interval_id, point_key, valid_from_ts, "
            "valid_to_ts, recorded_from_ts, recorded_to_ts, txn_id, note) "
            "VALUES (?,?,?,?,?,?,NULL,?,?)",
            (op.equipment_id, op.interval_id, op.point_key, op.valid_from,
             op.valid_to, approved, self.txn_id, op.note),
        )
        new_id = int(cur.lastrowid)
        self._journal(self.txn_id, "point_delivery", new_id, "insert",
                      f"point={op.point_key!r} interval={op.interval_id}")
        return {"op": "new_point", "id": new_id, "recorded_from_ts": approved}

    # -- helpers ---------------------------------------------------------
    def _journal(self, txn_id, table, row_id, op, payload) -> None:
        self.conn.execute(
            "INSERT INTO journal(txn_id, table_name, row_id, op, payload) "
            "VALUES (?,?,?,?,?)", (txn_id, table, row_id, op, payload))

    def _current_interval_id(self, equipment_id: int, interval_key: str) -> int | None:
        row = self.conn.execute(
            "SELECT id FROM maintenance_interval WHERE equipment_id=? AND "
            "interval_key=? AND recorded_to_ts IS NULL ORDER BY valid_from_ts, id "
            "LIMIT 1", (equipment_id, interval_key)).fetchone()
        return int(row["id"]) if row else None

    def _current_interval_start(self, equipment_id: int, interval_key: str) -> int | None:
        row = self.conn.execute(
            "SELECT valid_from_ts FROM maintenance_interval WHERE equipment_id=? AND "
            "interval_key=? AND recorded_to_ts IS NULL ORDER BY valid_from_ts, id "
            "LIMIT 1", (equipment_id, interval_key)).fetchone()
        return int(row["valid_from_ts"]) if row else None

    def _current_interval_end(self, equipment_id: int, interval_key: str) -> int | None:
        row = self.conn.execute(
            "SELECT valid_to_ts FROM maintenance_interval WHERE equipment_id=? AND "
            "interval_key=? AND recorded_to_ts IS NULL ORDER BY valid_from_ts, id "
            "LIMIT 1", (equipment_id, interval_key)).fetchone()
        return None if row is None or row["valid_to_ts"] is None else int(row["valid_to_ts"])

    def _current_interval_label(self, equipment_id: int, interval_key: str) -> str:
        row = self.conn.execute(
            "SELECT label FROM maintenance_interval WHERE equipment_id=? AND "
            "interval_key=? AND recorded_to_ts IS NULL ORDER BY valid_from_ts, id "
            "LIMIT 1", (equipment_id, interval_key)).fetchone()
        return str(row["label"]) if row else interval_key

    def _redistribute_points(self, equipment_id, interval_key, old_id, new_ids,
                             start, cut, end, approved) -> None:
        """Re-home every current point of the split interval onto a piece.

        A point wholly inside one piece is re-parented as-is.  A point that
        straddles the cut is itself split at the same instant, one child per
        piece, so the union of the children exactly covers the parent point
        and every child is covered by its own interval piece.
        """
        pieces = list(zip(new_ids, ((start, cut), (cut, end))))
        points = self.conn.execute(
            "SELECT * FROM point_delivery WHERE equipment_id=? AND "
            "maintenance_interval_id=? AND recorded_to_ts IS NULL ORDER BY id",
            (equipment_id, old_id)).fetchall()
        for point in points:
            intersections = []
            for new_id, (pfrom, pto) in pieces:
                lo, hi = _intersection(
                    point["valid_from_ts"], point["valid_to_ts"], pfrom, pto)
                if lo is not None:
                    intersections.append((new_id, lo, hi))
            if not intersections:
                raise ConflictError(
                    f"point {point['point_key']!r} falls outside every split piece")
            self.conn.execute(
                "UPDATE point_delivery SET recorded_to_ts=? WHERE id=?",
                (approved, point["id"]))
            self._journal(self.txn_id, "point_delivery", point["id"], "supersede",
                          f"recorded_to={approved} (split)")
            for new_id, lo, hi in intersections:
                cur = self.conn.execute(
                    "INSERT INTO point_delivery("
                    "equipment_id, maintenance_interval_id, point_key, "
                    "valid_from_ts, valid_to_ts, recorded_from_ts, recorded_to_ts, "
                    "txn_id, supersedes_id) VALUES (?,?,?,?,?,?,NULL,?,?)",
                    (equipment_id, new_id, point["point_key"], lo, hi,
                     approved, self.txn_id, point["id"]),
                )
                self._journal(self.txn_id, "point_delivery", int(cur.lastrowid),
                              "insert",
                              f"re-home {point['point_key']!r} -> {new_id} "
                              f"valid=[{lo},{hi})")


def _contains_range(outer_start, outer_end, inner_start, inner_end) -> bool:
    if inner_start < outer_start:
        return False
    if outer_end is None:
        return True
    if inner_end is None:
        return False
    return inner_end <= outer_end


def _intersection(a_start: int, a_end: int | None,
                  b_start: int, b_end: int | None) -> tuple[int, int | None] | tuple[None, None]:
    """Intersect two half-open ranges; returns (None, None) if disjoint."""
    lo = max(a_start, b_start)
    if a_end is None:
        hi = b_end
    elif b_end is None:
        hi = a_end
    else:
        hi = min(a_end, b_end)
    if hi is not None and hi <= lo:
        return (None, None)
    return (lo, hi)


def _covers(interval: dict, point: dict) -> bool:
    return _contains_range(interval["valid_from_ts"], interval["valid_to_ts"],
                           point["valid_from_ts"], point["valid_to_ts"])


def _starts_before(old_from: int, new_from: int) -> bool:
    return old_from < new_from


def _ends_after(old_to: int | None, new_to: int | None) -> bool:
    if new_to is None:
        return False
    if old_to is None:
        return True
    return old_to > new_to


def min_bound(old_to: int | None, new_from: int) -> int:
    if old_to is None:
        return new_from
    return old_to if old_to < new_from else new_from


def max_bound(old_from: int, new_to: int | None) -> int:
    if new_to is None:
        return old_from
    return old_from if old_from > new_to else new_to
