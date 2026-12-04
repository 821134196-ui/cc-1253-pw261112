# Bitemporal equipment ledger

A small SQLite-backed ledger that keeps **two independent timelines** for
equipment history:

| axis | column | meaning | mutable? |
|------|--------|---------|----------|
| valid time | `valid_from_ts`, `valid_to_ts` | when the fact was true in the real world | **correctable** — ownership can be restated, maintenance intervals can be split |
| transaction time | `recorded_from_ts`, `recorded_to_ts` | when the system approved/recorded that version | **append-only** — never rewritten, never back-dated |

Intervals are half-open `[start, end)` in UTC epoch seconds; `NULL` as an end
means open-ended.

## Why the approval can't be back-dated

`recorded_*` values come from exactly one place: an injected clock
(`bitemporal/clock.py`). It is read once per committing transaction
(`sample_clock`), persisted in `clock_sample` as evidence, and every version
row the transaction writes carries that same instant. No public write method
accepts an approval timestamp, so a replay or business date cannot leak into
transaction time.

Approvals form a strictly increasing sequence. Two commits that land in the
same clock second are nudged forward by one second (forward only), so the
recorded axis never has an empty version window.

## How a correction works

A correction never mutates a recorded row. It:

1. closes the current version on the recorded axis
   (`recorded_to_ts = approval`);
2. inserts a new version whose `recorded_from_ts = approval` and whose
   `valid_*` carries the restated real-world range;
3. for ownership, keeps any uncovered remainder of the old range as its own
   current version, so the current belief always partitions valid time.

Because the old version's `valid_*` is untouched, you can ask:

- **who actually owned it on date D** → `db.actual_owner(eq, D)` — the
  current belief (`as_of(D, latest_approval)`)
- **who the system believed owned it on D** → `db.believed_owner(eq, D, R)`
  — the belief as of approval `R`

## Splitting maintenance intervals

`tx.split_interval(eq, key, cut)` supersedes one current interval and appends
two pieces sharing `split_parent_id`. Its current points are re-homed: a
point wholly inside a piece is re-parented to it; a point straddling the cut
is itself split at the same instant, so every current point is covered by a
current interval and no point hangs off a superseded version (the orphan
check in `integrity.py`).

## Transactions and recovery

```python
with db.begin(kind="AdminCorrection") as tx:
    tx.set_ownership(eq, "DeptB", from_ts, to_ts)
    tx.split_interval(eq, "M1", cut, supersedes_id=interval_id)
```

The context manager commits on success and rolls back on exception.
`tx.fail_after(n)` injects a failure after `n` applied operations, so the
test suite can verify that an interrupted transaction leaves:

- no live version rows carrying its `txn_id`,
- no closed (`recorded_to_ts`) pre-existing rows,
- no approval / clock sample / journal entries,

and that the next commit's approval is taken from the clock afresh, never
from the replayed business date.

## Layout

```
bitemporal/
  clock.py       injected clock + evidence sampling
  db.py          engine: begin/commit/rollback, appliers, recovery hooks
  ops.py         write-op dataclasses
  read.py        as_of / actual_owner / believed_owner / history
  integrity.py   post-commit invariants + check_recovery
  schema.py      SQL DDL
tests/           pytest suite (39 tests, runs offline in ~0.4s)
```

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install pytest
.venv/bin/python -m pytest tests/ -q
.venv/bin/python demo.py          # prints both timelines for a correction
```
