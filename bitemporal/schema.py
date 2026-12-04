"""SQLite schema for a small bitemporal equipment-assignment ledger.

Two independent time axes are stored on every version row:

  valid_*    -- when the fact was true in the world (real ownership of the
                equipment, membership of a maintenance period, delivery of a
                point).  This axis is *correctable*: an admin may restate it.
  recorded_* -- when the system recorded / approved that version.  This axis
                is *append only* and is driven exclusively by the database
                clock (see `clock.py`).  Nothing in the write API accepts an
                approval instant, so a replay/business date can never leak
                into `recorded_*`.

Corrections never mutate a row that was already recorded: the old version is
closed on the recorded axis (`recorded_to_ts = approval time`) and a new
version is appended.  The old valid_* range is preserved untouched, which is
what lets the ledger answer both "who really owned it" (current belief) and
"who did the system think owned it at the time" (belief as of a past
recorded instant).
"""
from __future__ import annotations

SCHEMA_VERSION = 1

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_meta (
    name  TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS equipment (
    id   INTEGER PRIMARY KEY,
    tag  TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL
);

-- Ownership is a versioned fact keyed logically by equipment_id.
CREATE TABLE IF NOT EXISTS equipment_ownership (
    id              INTEGER PRIMARY KEY,
    equipment_id    INTEGER NOT NULL REFERENCES equipment(id),
    owner           TEXT NOT NULL,
    valid_from_ts   INTEGER NOT NULL,
    valid_to_ts     INTEGER,                    -- NULL = open ended
    recorded_from_ts INTEGER NOT NULL,
    recorded_to_ts  INTEGER,                    -- NULL = current belief
    txn_id          INTEGER NOT NULL,
    note            TEXT,
    CHECK (valid_to_ts IS NULL OR valid_to_ts > valid_from_ts),
    CHECK (recorded_to_ts IS NULL OR recorded_to_ts > recorded_from_ts)
);

-- A maintenance interval is a versioned fact keyed by (equipment_id,
-- interval_key).  A "split" supersedes one current version and appends two
-- pieces that share `split_parent_id` and carry `split_seq` 0/1.
CREATE TABLE IF NOT EXISTS maintenance_interval (
    id              INTEGER PRIMARY KEY,
    equipment_id    INTEGER NOT NULL REFERENCES equipment(id),
    interval_key    TEXT NOT NULL,
    label           TEXT NOT NULL,
    valid_from_ts   INTEGER NOT NULL,
    valid_to_ts     INTEGER,                    -- NULL = open ended
    recorded_from_ts INTEGER NOT NULL,
    recorded_to_ts  INTEGER,                    -- NULL = current belief
    txn_id          INTEGER NOT NULL,
    supersedes_id   INTEGER REFERENCES maintenance_interval(id),
    split_parent_id INTEGER REFERENCES maintenance_interval(id),
    split_seq       INTEGER,
    note            TEXT,
    CHECK (valid_to_ts IS NULL OR valid_to_ts > valid_from_ts),
    CHECK (recorded_to_ts IS NULL OR recorded_to_ts > recorded_from_ts)
);

-- Pointwise delivery.  A delivered point hangs off a concrete
-- maintenance-interval *version*.  After an interval split every point is
-- re-parented onto the piece that covers its own valid range, so a current
-- point never hangs off a superseded interval version (that is the orphan
-- condition checked by `integrity.py`).
CREATE TABLE IF NOT EXISTS point_delivery (
    id                      INTEGER PRIMARY KEY,
    equipment_id            INTEGER NOT NULL REFERENCES equipment(id),
    maintenance_interval_id  INTEGER NOT NULL
                            REFERENCES maintenance_interval(id),
    point_key               TEXT NOT NULL,
    valid_from_ts           INTEGER NOT NULL,
    valid_to_ts             INTEGER,            -- NULL = open ended
    recorded_from_ts        INTEGER NOT NULL,
    recorded_to_ts          INTEGER,            -- NULL = current belief
    txn_id                  INTEGER NOT NULL,
    supersedes_id           INTEGER REFERENCES point_delivery(id),
    note                    TEXT,
    CHECK (valid_to_ts IS NULL OR valid_to_ts > valid_from_ts),
    CHECK (recorded_to_ts IS NULL OR recorded_to_ts > recorded_from_ts)
);

-- One row per logical transaction.  `approved_ts` is the single instant
-- stamped on every version row the transaction wrote, and must be strictly
-- greater than every earlier approval (approvals never rewind).
CREATE TABLE IF NOT EXISTS txn_audit (
    txn_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    started_ts  INTEGER NOT NULL,
    approved_ts INTEGER,
    status      TEXT NOT NULL
                CHECK (status IN ('open', 'committed', 'rolled_back')),
    op_count    INTEGER NOT NULL DEFAULT 0,
    note        TEXT
);

-- Independent witness of what the clock said during each transaction.
CREATE TABLE IF NOT EXISTS clock_sample (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    txn_id      INTEGER NOT NULL,
    sampled_ts  INTEGER NOT NULL,
    phase       TEXT NOT NULL
);

-- Append-only journal of every version row ever written or superseded.  It is
-- never rolled back, so recovery can compare it with live tables.
CREATE TABLE IF NOT EXISTS journal (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    txn_id      INTEGER NOT NULL,
    table_name  TEXT NOT NULL,
    row_id      INTEGER NOT NULL,
    op          TEXT NOT NULL CHECK (op IN ('insert', 'supersede')),
    payload     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_own_equip  ON equipment_ownership(equipment_id);
CREATE INDEX IF NOT EXISTS ix_mnt_key    ON maintenance_interval(equipment_id, interval_key);
CREATE INDEX IF NOT EXISTS ix_mnt_parent ON maintenance_interval(split_parent_id);
CREATE INDEX IF NOT EXISTS ix_pd_parent  ON point_delivery(maintenance_interval_id);
CREATE INDEX IF NOT EXISTS ix_pd_equip   ON point_delivery(equipment_id);
"""


def create_schema(conn) -> None:
    conn.executescript(SCHEMA_SQL)
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta(name, value) VALUES ('version', ?)",
        (str(SCHEMA_VERSION),),
    )
