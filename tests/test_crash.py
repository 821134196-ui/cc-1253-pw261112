"""A real process kill mid-transaction: SQLite must roll the journal back on
the next open, leaving no half-written rows and no orphaned point children.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap

import pytest

from bitemporal import ManualClock, open_db
from bitemporal.integrity import check_all
from bitemporal.timeutil import parse_instant as P

from conftest import DAY, seed

CUT = P("2024-03-15")

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_process_killed_mid_transaction(tmp_path):
    db_path = str(tmp_path / "ledger.db")
    clock = ManualClock(P("2024-01-01"))
    db = open_db(db_path, clock=clock)
    state = seed(db, clock)
    db.close()  # all seed data is committed and durable

    child = textwrap.dedent(
        f"""
        import os, sys
        sys.path.insert(0, {REPO_ROOT!r})
        from bitemporal import ManualClock, open_db
        from bitemporal.timeutil import parse_instant as P
        clock = ManualClock(P("2024-01-02"))
        db = open_db({db_path!r}, clock=clock)
        tx = db.begin(kind="AdminCorrection")
        tx.set_ownership({state["equipment_id"]}, "DeptB", P("2024-03-01"), P("2025-01-01"))
        tx.split_interval({state["equipment_id"]}, "M1", P("2024-03-15"),
                          supersedes_id={state["interval_id"]})
        # Force the appliers to run, then die before COMMIT.
        tx.open()
        tx._apply_ownership(tx._ops[0][1], clock.now())
        tx._apply_split(tx._ops[1][1], clock.now() + 1)
        print("MID",  # evidence the crash left rows mid-write
               db.conn.execute("SELECT COUNT(*) FROM equipment_ownership").fetchone()[0],
               db.conn.execute("SELECT COUNT(*) FROM maintenance_interval").fetchone()[0],
               flush=True)
        os._exit(9)  # no commit, no rollback, no close
        """
    )
    result = subprocess.run([sys.executable, "-c", child], cwd=REPO_ROOT,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 9, (result.returncode, result.stdout, result.stderr)

    reopened = open_db(db_path, clock=clock)
    try:
        report = check_all(reopened.conn)
        assert report.ok, report.problems
        # The crash really did write rows first (else the recovery claim is
        # vacuous): the child printed them, and we can see the rollback now
        # dropped them back to the seed's single rows.
        assert result.stdout.strip().startswith("MID")
        assert reopened.conn.execute(
            "SELECT COUNT(*) AS n FROM equipment_ownership"
        ).fetchone()["n"] == 1
        assert reopened.conn.execute(
            "SELECT COUNT(*) AS n FROM maintenance_interval"
        ).fetchone()["n"] == 1
        # The crashed transaction left nothing behind.
        assert reopened.conn.execute(
            "SELECT COUNT(*) AS n FROM equipment_ownership WHERE owner='DeptB'"
        ).fetchone()["n"] == 0
        assert reopened.actual_owner(state["equipment_id"], P("2024-06-01")) == "DeptA"
        orphans = reopened.conn.execute(
            "SELECT COUNT(*) AS n FROM point_delivery p "
            "JOIN maintenance_interval i ON i.id=p.maintenance_interval_id "
            "WHERE p.recorded_to_ts IS NULL AND i.recorded_to_ts IS NOT NULL"
        ).fetchone()["n"]
        assert orphans == 0
        # No interval version was left closed by the doomed transaction.
        assert reopened.conn.execute(
            "SELECT COUNT(*) AS n FROM maintenance_interval "
            "WHERE interval_key='M1' AND recorded_to_ts IS NOT NULL"
        ).fetchone()["n"] == 0
    finally:
        reopened.close()
