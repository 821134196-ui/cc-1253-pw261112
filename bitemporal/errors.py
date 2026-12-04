"""Error types and op/result value objects.

The dataclasses that describe write operations live in `ops.py`; errors live
here to keep the import graph acyclic.
"""

from __future__ import annotations


class BitemporalError(Exception):
    """Base class for all ledger errors."""


class ValidationError(BitemporalError):
    """Caller supplied an inconsistent operation."""


class ConflictError(BitemporalError, RuntimeError):
    """The requested correction is not supported by current state."""


class TransactionAborted(BitemporalError):
    """A transaction was deliberately interrupted by the test harness."""
