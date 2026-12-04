"""Small end-to-end demonstration of the two timelines."""
from __future__ import annotations

from bitemporal import ManualClock, open_db
from bitemporal.integrity import check_all
from bitemporal.timeutil import instant_iso, parse_instant as P


def main() -> None:
    clock = ManualClock(P("2024-01-01T00:00:00Z"))
    db = open_db(clock=clock)
    eq = db.add_equipment("EQ-1000", "Cooling pump")

    with db.begin(kind="initial") as tx:
        tx.set_ownership(eq, "Facilities-A", P("2022-01-01"), P("2026-01-01"))
        tx.add_interval(eq, "M-2022", "M-2022", P("2022-01-01"), P("2026-01-01"))
    first_approval = tx.approved_ts
    interval_id = db.conn.execute(
        "SELECT id FROM maintenance_interval WHERE equipment_id=?", (eq,)
    ).fetchone()["id"]
    with db.begin(kind="delivery") as tx:
        tx.add_point(eq, interval_id, "pressure", P("2022-01-01"), P("2023-06-01"))
        tx.add_point(eq, interval_id, "vibration", P("2023-06-01"), P("2026-01-01"))
    delivery_approval = tx.approved_ts

    print("Initial belief approved at", instant_iso(first_approval))

    clock.tick(3600)
    with db.begin(kind="AdminCorrection") as tx:
        tx.set_ownership(eq, "Facilities-B", P("2024-01-01"), P("2026-01-01"))
        tx.split_interval(eq, "M-2022", P("2024-01-01"), supersedes_id=interval_id)
    correction = tx.approved_ts
    print("Correction approved at  ", instant_iso(correction),
          "(stamped by the clock, not the 2024-01-01 business date)")

    day = P("2024-06-01")
    print("\nWho owned EQ-1000 on 2024-06-01?")
    print("  actually (today's belief):          ", db.actual_owner(eq, day))
    print("  as the system believed at seed time:", db.believed_owner(eq, day, first_approval))
    print("  as believed right after correction: ",
          db.believed_owner(eq, day, correction))

    snap_old = db.as_of(day, delivery_approval, equipment_id=eq)
    snap_new = db.as_of(day, correction, equipment_id=eq)
    print("\nDelivered points, before vs after the split:")
    print("  before:", [p["point_key"] for p in snap_old["points"]])
    print("  after: ", [(p["point_key"], p["interval_label"]) for p in snap_new["points"]])

    report = check_all(db.conn)
    print("\nIntegrity:", "OK" if report.ok else report.problems)
    db.close()


if __name__ == "__main__":
    main()
