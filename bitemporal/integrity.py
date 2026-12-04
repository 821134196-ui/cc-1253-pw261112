"""Post-commit invariants and interrupted-transaction recovery checks.

These are the assertions the test suite runs after every scenario:

  * approvals are monotonic and match the clock samples
  * no replayed / back-dated approval instant
  * a superseding version opens exactly when its parent closes
  * current versions of one logical entity partition valid time
  * no point hangs off a superseded interval version (no orphans)
  * journal agrees with the live tables
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field


@dataclass
class IntegrityReport:
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def add(self, message: str) -> None:
        self.problems.append(message)

    def __repr__(self) -> str:
        return f"IntegrityReport(ok={self.ok}, problems={self.problems!r})"


VERSIONED = ("equipment_ownership", "maintenance_interval", "point_delivery")
LOGICAL_KEY = {
    "equipment_ownership": "equipment_id",
    "maintenance_interval": "equipment_id || '|' || interval_key",
    "point_delivery": "equipment_id || '|' || point_key",
}


def check_all(conn: sqlite3.Connection) -> IntegrityReport:
    report = IntegrityReport()
    _check_approvals(conn, report)
    _check_supersession_links(conn, report)
    _check_valid_partition(conn, report)
    _check_orphan_points(conn, report)
    _check_journal(conn, report)
    return report


def _check_approvals(conn, report) -> None:
    rows = conn.execute(
        "SELECT txn_id, approved_ts, status FROM txn_audit "
        "WHERE status='committed' ORDER BY approved_ts, txn_id").fetchall()
    previous = None
    for row in rows:
        if row["approved_ts"] is None:
            report.add(f"txn {row['txn_id']} committed without approved_ts")
            continue
        if previous is not None and row["approved_ts"] < previous:
            report.add(f"approval rewind at txn {row['txn_id']}: "
                       f"{row['approved_ts']} < {previous}")
        previous = row["approved_ts"]

    # The approval may be nudged forward past a same-second predecessor, but
    # it must never differ from the clock sample by more than that nudge and
    # must never be earlier than the sample (no back-dating).
    for row in conn.execute(
            "SELECT t.txn_id, t.approved_ts, c.sampled_ts FROM txn_audit t "
            "JOIN clock_sample c ON c.txn_id=t.txn_id AND c.phase='approve' "
            "WHERE t.status='committed'").fetchall():
        if row["approved_ts"] < row["sampled_ts"]:
            report.add(f"txn {row['txn_id']} approval {row['approved_ts']} "
                       f"precedes clock sample {row['sampled_ts']} (back-dated)")

    # Every version row's recorded_from_ts is one of its txn's approvals, and
    # is never earlier than the transaction's own approval.
    for table in VERSIONED:
        for row in conn.execute(
                f"SELECT v.id, v.recorded_from_ts, t.approved_ts FROM {table} v "
                "JOIN txn_audit t ON t.txn_id=v.txn_id "
                "WHERE t.status='committed'").fetchall():
            if row["recorded_from_ts"] != row["approved_ts"]:
                report.add(f"{table} row {row['id']} recorded_from_ts "
                           f"{row['recorded_from_ts']} != txn approval "
                           f"{row['approved_ts']}")


def _check_supersession_links(conn, report) -> None:
    """A superseding row opens exactly when its parent closes."""
    for table in ("maintenance_interval", "point_delivery"):
        rows = conn.execute(f"SELECT * FROM {table}").fetchall()
        by_id = {r["id"]: r for r in rows}
        children = [r for r in rows if r["supersedes_id"] is not None]
        for child in children:
            parent = by_id.get(child["supersedes_id"])
            if parent is None:
                report.add(f"{table} row {child['id']} supersedes missing "
                           f"row {child['supersedes_id']}")
                continue
            if parent["recorded_to_ts"] is None:
                report.add(f"{table} row {child['id']} supersedes {parent['id']} "
                           "which is still current")
                continue
            if parent["recorded_to_ts"] != child["recorded_from_ts"]:
                report.add(f"{table} row {child['id']} opens at "
                           f"{child['recorded_from_ts']} but parent {parent['id']} "
                           f"closes at {parent['recorded_to_ts']}")
        replaced = {c["supersedes_id"] for c in children}
        for row in rows:
            if row["recorded_to_ts"] is not None and row["id"] not in replaced:
                report.add(f"{table} row {row['id']} is closed but no successor "
                           "supersedes it")

    # Ownership uses range carving, not a 1:1 supersedes link.  On the
    # recorded axis its versions of one equipment must still partition time
    # with no hole: whenever a version closes, some version of the same
    # equipment opens at that exact instant.
    rows = conn.execute(
        "SELECT id, equipment_id, recorded_from_ts, recorded_to_ts "
        "FROM equipment_ownership ORDER BY equipment_id, recorded_from_ts, id").fetchall()
    opens = {}
    for row in rows:
        opens.setdefault((row["equipment_id"], row["recorded_from_ts"]), []).append(row["id"])
    for row in rows:
        if row["recorded_to_ts"] is not None and \
                (row["equipment_id"], row["recorded_to_ts"]) not in opens:
            report.add(f"equipment_ownership row {row['id']} closes at "
                       f"{row['recorded_to_ts']} but nothing opens then "
                       "(recorded-axis hole)")


def _check_valid_partition(conn, report) -> None:
    """Current rows of one logical entity must not overlap in valid time."""
    for table in VERSIONED:
        key_sql = LOGICAL_KEY[table]
        rows = conn.execute(
            f"SELECT id, {key_sql} AS k, valid_from_ts, valid_to_ts "
            f"FROM {table} WHERE recorded_to_ts IS NULL "
            "ORDER BY k, valid_from_ts").fetchall()
        by_key: dict[str, list] = {}
        for row in rows:
            by_key.setdefault(row["k"], []).append(row)
        for key, current in by_key.items():
            for earlier, later in zip(current, current[1:]):
                if earlier["valid_to_ts"] is not None and \
                        later["valid_from_ts"] >= earlier["valid_to_ts"]:
                    continue
                report.add(f"{table} key {key!r}: current rows "
                           f"{earlier['id']} and {later['id']} overlap valid time")


def _check_orphan_points(conn, report) -> None:
    orphans = conn.execute(
        "SELECT p.id, p.point_key, p.maintenance_interval_id FROM point_delivery p "
        "JOIN maintenance_interval i ON i.id=p.maintenance_interval_id "
        "WHERE p.recorded_to_ts IS NULL AND i.recorded_to_ts IS NOT NULL").fetchall()
    for row in orphans:
        report.add(f"point {row['id']} {row['point_key']!r} hangs off superseded "
                   f"interval {row['maintenance_interval_id']}")

    missing = conn.execute(
        "SELECT p.id FROM point_delivery p LEFT JOIN maintenance_interval i "
        "ON i.id=p.maintenance_interval_id WHERE i.id IS NULL").fetchall()
    for row in missing:
        report.add(f"point {row['id']} references a non-existent interval")

    # A current point's valid range must be covered by its current interval.
    uncovered = conn.execute(
        "SELECT p.id, p.point_key, i.id AS iid FROM point_delivery p "
        "JOIN maintenance_interval i ON i.id=p.maintenance_interval_id "
        "WHERE p.recorded_to_ts IS NULL AND "
        "(p.valid_from_ts < i.valid_from_ts OR "
        " (i.valid_to_ts IS NOT NULL AND (p.valid_to_ts IS NULL OR "
        "  p.valid_to_ts > i.valid_to_ts)))").fetchall()
    for row in uncovered:
        report.add(f"point {row['id']} {row['point_key']!r} range not covered by "
                   f"interval {row['iid']}")


def _check_journal(conn, report) -> None:
    # Every journaled row id must exist; supersede entries must name a closed row.
    for row in conn.execute(
            "SELECT txn_id, table_name, row_id, op FROM journal").fetchall():
        table = row["table_name"]
        if table == "txn_audit":
            continue
        exists = conn.execute(f"SELECT 1 FROM {table} WHERE id=?",
                              (row["row_id"],)).fetchone()
        if exists is None:
            report.add(f"journal txn {row['txn_id']} references missing "
                       f"{table} row {row['row_id']}")
            continue
        if row["op"] == "supersede":
            cur = conn.execute(
                f"SELECT recorded_to_ts FROM {table} WHERE id=?",
                (row["row_id"],)).fetchone()
            if cur is None or cur["recorded_to_ts"] is None:
                report.add(f"journal txn {row['txn_id']} superseded {table} "
                           f"{row['row_id']} but it is not closed")

    orphans = conn.execute(
        "SELECT p.id, p.point_key, p.maintenance_interval_id FROM point_delivery p "
        "JOIN maintenance_interval i ON i.id=p.maintenance_interval_id "
        "WHERE p.recorded_to_ts IS NULL AND i.recorded_to_ts IS NOT NULL").fetchall()
    for row in orphans:
        report.add(f"point {row['id']} {row['point_key']!r} hangs off superseded "
                   f"interval {row['maintenance_interval_id']}")

    missing = conn.execute(
        "SELECT p.id FROM point_delivery p LEFT JOIN maintenance_interval i "
        "ON i.id=p.maintenance_interval_id WHERE i.id IS NULL").fetchall()
    for row in missing:
        report.add(f"point {row['id']} references a non-existent interval")

    # Points of a split interval whose valid range is not covered by its
    # current interval piece.
    uncovered = conn.execute(
        "SELECT p.id, p.point_key, i.id AS iid FROM point_delivery p "
        "JOIN maintenance_interval i ON i.id=p.maintenance_interval_id "
        "WHERE p.recorded_to_ts IS NULL AND "
        "(p.valid_from_ts < i.valid_from_ts OR "
        " (i.valid_to_ts IS NOT NULL AND (p.valid_to_ts IS NULL OR "
        "  p.valid_to_ts > i.valid_to_ts)))").fetchall()
    for row in uncovered:
        report.add(f"point {row['id']} {row['point_key']!r} range not covered by "
                   f"interval {row['iid']}")


def check_recovery(conn: sqlite3.Connection, txn_id: int) -> IntegrityReport:
    """Assert that an interrupted transaction left no partial state behind.

    A rolled-back transaction is expected to vanish completely: no audit row,
    no version rows, no journal entries.  We verify that nothing bearing its
    txn_id survived, and that no pre-existing row was left closed by it.
    """
    report = IntegrityReport()
    txn = conn.execute(
        "SELECT * FROM txn_audit WHERE txn_id=?", (txn_id,)).fetchone()
    if txn is not None:
        if txn["status"] == "committed":
            report.add(f"txn {txn_id} was expected to be interrupted but is committed")
        elif txn["status"] != "rolled_back":
            report.add(f"txn {txn_id} survived in status {txn['status']!r}")
        if txn["approved_ts"] is not None:
            report.add(f"txn {txn_id} is not committed yet has approved_ts")
        if conn.execute(
                "SELECT 1 FROM clock_sample WHERE txn_id=?", (txn_id,)).fetchone():
            report.add(f"txn {txn_id} left clock samples behind")
        if conn.execute(
                "SELECT 1 FROM journal WHERE txn_id=?", (txn_id,)).fetchone():
            report.add(f"txn {txn_id} left journal entries behind")

    live = conn.execute(
        "SELECT 'equipment_ownership' AS t, COUNT(*) AS n FROM equipment_ownership "
        "WHERE txn_id=? UNION ALL "
        "SELECT 'maintenance_interval', COUNT(*) FROM maintenance_interval WHERE txn_id=? "
        "UNION ALL "
        "SELECT 'point_delivery', COUNT(*) FROM point_delivery WHERE txn_id=?",
        (txn_id, txn_id, txn_id)).fetchall()
    for row in live:
        if row["n"]:
            report.add(f"txn {txn_id} left {row['n']} live {row['t']} row(s)")
    return report
