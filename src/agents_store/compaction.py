"""Compaction-floor management for the op-log tail.

This module owns the floor watermark only. It deliberately does not rewrite or
physically prune history: ``floor_tx`` is the serving gate used by
``ops_since``, while signed snapshots are the state-transfer mechanism that
lets a peer cross that gate. Keeping those two concerns separate makes the
floor transition itself a tiny atomic metadata operation.
"""
from __future__ import annotations

import sqlite3

from .snapshot import floor_ord, head_ord


def compaction_floor(conn: sqlite3.Connection) -> int:
    """Current compaction floor ordinal."""
    return floor_ord(conn)


def compact_store(conn: sqlite3.Connection, floor: int) -> dict[str, int]:
    """Advance the compaction floor to ``floor`` without moving live state.

    The floor may not move beyond the current head. Both metadata spellings
    are written atomically: ``floor_ord`` for the snapshot protocol and the
    legacy ``floor_tx`` gate enforced by ``ops_since``.
    """
    if not isinstance(floor, int) or isinstance(floor, bool) or floor < 0:
        raise ValueError("compaction floor must be a non-negative integer")
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute("SAVEPOINT agents_store_compaction_floor")
    try:
        head = head_ord(conn)
        current = floor_ord(conn)
        if floor < current:
            raise ValueError(f"compaction floor cannot regress from {current} to {floor}")
        if floor > head:
            raise ValueError(f"compaction floor {floor} is beyond head {head}")
        for key in ("floor_ord", "floor_tx"):
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (key, str(floor)),
            )
        if own:
            conn.execute("COMMIT")
        else:
            conn.execute("RELEASE SAVEPOINT agents_store_compaction_floor")
        return {"floor_ord": floor, "head_ord": head}
    except BaseException:
        if own:
            conn.execute("ROLLBACK")
        else:
            conn.execute("ROLLBACK TO SAVEPOINT agents_store_compaction_floor")
            conn.execute("RELEASE SAVEPOINT agents_store_compaction_floor")
        raise


# Short alias for callers that naturally name the operation rather than the store.
compact = compact_store
