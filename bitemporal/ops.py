"""Write-operation dataclasses and the result returned by commit()."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Correction:
    """Restate the real-world ownership of an equipment over a valid range.

    `valid_from`/`valid_to` are half-open; `valid_to=None` is open ended.
    """

    equipment_id: int
    owner: str
    valid_from: int
    valid_to: int | None
    supersedes_id: int | None = None
    note: str | None = None


@dataclass(frozen=True)
class SplitInterval:
    """Split one current maintenance interval into two pieces at `cut`."""

    equipment_id: int
    interval_key: str
    cut: int
    supersedes_id: int | None = None
    left_label: str | None = None
    right_label: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class ReparentPoint:
    """Move a delivered point onto a different interval version."""

    point_id: int
    new_interval_id: int
    note: str | None = None


@dataclass(frozen=True)
class NewInterval:
    equipment_id: int
    interval_key: str
    label: str
    valid_from: int
    valid_to: int | None
    split_parent_id: int | None = None
    split_seq: int | None = None
    note: str | None = None


@dataclass(frozen=True)
class NewPoint:
    equipment_id: int
    interval_id: int
    point_key: str
    valid_from: int
    valid_to: int | None
    note: str | None = None


@dataclass
class TransactionResult:
    txn_id: int
    kind: str
    approved_ts: int
    status: str
    applied: list[dict] = field(default_factory=list)
