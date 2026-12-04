"""Injected clock.

The write path is only allowed to obtain a transaction-time instant from
here.  Nothing in the public write API accepts a `recorded_at` argument,
which is what makes it structurally impossible to back-date an approval to
a business/replay date.

`ClockSamples` records every instant that was handed out, tagged with the
phase it was used for, inside the same SQLite transaction as the data it
stamps.  That gives the tests an independent witness of what the clock said.
"""
from __future__ import annotations

import time
from typing import Protocol


class Clock(Protocol):
    def now(self) -> int: ...


class SystemClock:
    """Real wall clock, truncated to whole seconds and forced monotonic."""

    _last: int = -1

    def now(self) -> int:
        current = int(time.time())
        if current < self._last:
            current = self._last
        self._last = current
        return current


class ManualClock:
    """Deterministic clock for tests.  Advancing is explicit."""

    def __init__(self, start: int = 1_600_000_000) -> None:
        self._now = int(start)

    def now(self) -> int:
        return self._now

    def tick(self, seconds: int = 1) -> int:
        if seconds < 0:
            raise ValueError("clock cannot run backwards")
        self._now += int(seconds)
        return self._now

    def set(self, value: int) -> None:
        if value < self._now:
            raise ValueError("clock cannot be set backwards")
        self._now = int(value)


def sample_clock(conn, txn_id: int, clock: Clock, phase: str) -> int:
    """Take a clock reading and persist it as evidence in the same txn."""
    stamp = clock.now()
    conn.execute(
        "INSERT INTO clock_sample(txn_id, sampled_ts, phase) VALUES (?, ?, ?)",
        (txn_id, stamp, phase),
    )
    return stamp
