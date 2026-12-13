"""Hybrid logical clock: globally comparable ordering keys for datoms.

ord format: f"{ms:013d}.{counter:05d}.{node}". Properties:

- sorts lexicographically; physical time dominates, counter breaks ties
  within one millisecond, node id breaks remaining ties (total order);
- every key starts with a 13-digit millisecond epoch, so it always sorts
  after the 12-digit legacy backfill keys (printf('%012d', tx)) produced
  by _migrate_v6 — old local history loses to any synced write, which is
  chronologically correct;
- node ids normalize to [A-Za-z0-9_-] so the key splits cleanly (arbitrary
  ids like did:key:... hash deterministically into the same alphabet);
- observe() clamps remote ms at MAX_DRIFT_MS ahead of the local wall
  clock: a skewed peer cannot pin the fleet clock in the far future;
- counter caps at 99999 — the 05d field would break lexical order at
  100000 — by advancing the millisecond instead.

The implementation is the canonical contract port in ``agents_oplog_spec.hlc``
(adopted verbatim); this module keeps the historic ``agents_store.hlc``
symbol names so existing callers do not move.
"""
from __future__ import annotations

from agents_oplog_spec.hlc import (  # noqa: F401
    HLC_GLOB,
    MAX_COUNTER,
    MAX_DRIFT_MS,
    Hlc,
    is_hlc,
    normalize_node_id,
    parse_hlc_lenient,
)

# Historic private names kept for existing importers. ``_parse`` is exactly
# the spec's lenient parse: (ms, counter) for hlc-formatted keys, None for
# legacy/garbage keys.
_MAX_COUNTER = MAX_COUNTER
_parse = parse_hlc_lenient


def _fmt(ms: int, counter: int, node: str) -> str:
    return f"{ms:013d}.{counter:05d}.{node}"
