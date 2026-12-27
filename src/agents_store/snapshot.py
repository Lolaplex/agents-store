"""Signed snapshot export and atomic install for the compaction-floor protocol.

The wire ordinal is the plane's integer op ordinal. In this store layer it is
bridged to the local log cursor/floor metadata: ``floor_tx`` remains the
legacy tail gate, while ``floor_ord``/``head_ord`` are the snapshot protocol's
durable watermarks. Snapshot datoms are current-state assertions only; the
signed envelope binds their canonical multiset exactly.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from typing import Any, Iterable

from agents_wire.canon import canonical_datoms
from agents_wire.envelope import parse_datom
from agents_wire.errors import SnapshotError, WireError
from agents_wire.snapshot import build_snapshot_envelope, verify_snapshot

from .db import _schema_ddl
from .hlc import Hlc, HLC_GLOB
from .ingest import (
    NEVER_SYNC_PREFIXES,
    RETIRED_ATTR_PREFIXES,
    SNAPSHOT_WRAPPER,
    cursor,
    floor_tx,
)
from .store import _valid_text

META_FLOOR_ORD = "floor_ord"
META_HEAD_ORD = "head_ord"
META_SNAPSHOT_ORIGIN = "snapshot_origin_host_id"


def _meta_int(conn: sqlite3.Connection, key: str) -> int | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    try:
        value = int(row[0])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"meta[{key!r}] must be a non-negative integer") from exc
    if value < 0:
        raise ValueError(f"meta[{key!r}] must be a non-negative integer")
    return value


def floor_ord(conn: sqlite3.Connection) -> int:
    """Snapshot-protocol floor ordinal; falls back to the legacy tail floor."""
    value = _meta_int(conn, META_FLOOR_ORD)
    return floor_tx(conn) if value is None else value


def head_ord(conn: sqlite3.Connection) -> int:
    """Snapshot-protocol head ordinal; an unsnapshotted store uses its log cursor."""
    value = _meta_int(conn, META_HEAD_ORD)
    return cursor(conn) if value is None else value


def _set_meta(conn: sqlite3.Connection, key: str, value: int) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        (key, str(value)),
    )


def _never_sync(a: str) -> bool:
    return a.lower().startswith(NEVER_SYNC_PREFIXES)


def _attr_specs(conn: sqlite3.Connection) -> dict[str, tuple[str, str, bool]]:
    return {
        name: (value_type, cardinality, bool(syncable))
        for name, value_type, cardinality, syncable in conn.execute(
            "SELECT name, value_type, cardinality, syncable FROM attr"
        ).fetchall()
    }


def _syncable_attr_names(specs: Mapping[str, tuple[str, str, bool]]) -> list[str]:
    return sorted(
        name for name, (_vt, _card, syncable) in specs.items()
        if syncable and not _never_sync(name)
    )


def _live_wire_datoms(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Current syncable state as canonical wire assertions.

    ``v_current`` is row-level. The store's card-one read semantics resolve a
    same-key tie to the maximum stored value, so export performs that same
    deterministic resolution instead of signing a state a fresh install could
    not reproduce as one current value.
    """
    specs = _attr_specs(conn)
    rows = conn.execute(
        "SELECT c.e, c.a, c.v FROM v_current c JOIN attr t ON t.name = c.a"
        " WHERE t.syncable = 1 ORDER BY c.e, c.a, c.v"
    ).fetchall()
    many: set[tuple[str, str, str]] = set()
    one: dict[tuple[str, str], str] = {}
    for e, a, v in rows:
        if _never_sync(a) or a.startswith(RETIRED_ATTR_PREFIXES):
            continue
        spec = specs.get(a)
        if spec is None:
            continue
        _vt, cardinality, _syncable = spec
        if cardinality == "many":
            many.add((e, a, v))
        elif (e, a) not in one or v > one[(e, a)]:
            one[(e, a)] = v
    datoms = [
        {"e": e, "a": a, "v": v, "added": True}
        for e, a, v in many
    ]
    datoms.extend(
        {"e": e, "a": a, "v": v, "added": True}
        for (e, a), v in one.items()
    )
    return canonical_datoms(datoms)


def export_snapshot(
    conn: sqlite3.Connection,
    secret_key_bytes: bytes,
    *,
    plane: str,
    plane_id: str,
    origin_host_id: str,
    issued_at: int | None = None,
) -> dict[str, Any]:
    """Capture one consistent live-state read and sign its wire envelope."""
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN IMMEDIATE")
    try:
        floor = floor_ord(conn)
        head = head_ord(conn)
        datoms = _live_wire_datoms(conn)
        envelope = build_snapshot_envelope(
            secret_key_bytes,
            plane=plane,
            plane_id=plane_id,
            floor_ord=floor,
            head_ord=head,
            datoms=datoms,
            origin_host_id=origin_host_id,
            issued_at=issued_at,
        )
        if own:
            conn.execute("COMMIT")
        return {"envelope": envelope, "datoms": datoms}
    except BaseException:
        if own:
            conn.execute("ROLLBACK")
        raise


def _snapshot_parts(snapshot: Mapping[str, Any]) -> tuple[Any, list[Any]]:
    if not isinstance(snapshot, Mapping):
        raise SnapshotError("$: snapshot must be a mapping with envelope and datoms")
    missing = {"envelope", "datoms"} - set(snapshot)
    if missing:
        raise SnapshotError(f"$: missing required key(s) {sorted(missing)}")
    try:
        datoms = list(snapshot["datoms"])
    except TypeError as exc:
        raise SnapshotError("$.datoms: must be an iterable of datom objects") from exc
    return snapshot["envelope"], datoms


def _canonical_validated_datoms(
    conn: sqlite3.Connection,
    datoms: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    try:
        rows = canonical_datoms(
            parse_datom(dict(row), f"$.datoms[{i}]")
            for i, row in enumerate(datoms)
        )
    except WireError as exc:
        raise SnapshotError(f"$.datoms: {exc}") from exc
    except (TypeError, ValueError) as exc:
        raise SnapshotError("$.datoms: must be an iterable of datom objects") from exc

    specs = _attr_specs(conn)
    seen: set[tuple[str, str, str]] = set()
    seen_one: set[tuple[str, str]] = set()
    for i, row in enumerate(rows):
        path = f"$.datoms[{i}]"
        e, a, v, added = row["e"], row["a"], row["v"], row["added"]
        if added is not True:
            raise SnapshotError(f"{path}.added: snapshot state rows must be assertions")
        spec = specs.get(a)
        if spec is None:
            raise SnapshotError(f"{path}.a: unknown attr {a!r}")
        value_type, cardinality, syncable = spec
        if not syncable or _never_sync(a):
            raise SnapshotError(f"{path}.a: non-syncable attr {a!r}")
        if not _valid_text(value_type, v):
            raise SnapshotError(f"{path}.v: invalid stored value for attr {a!r}")
        key = (e, a, v)
        if key in seen:
            raise SnapshotError(f"{path}: duplicate datom {(e, a, v)!r}")
        seen.add(key)
        if cardinality == "one":
            one_key = (e, a)
            if one_key in seen_one:
                raise SnapshotError(f"{path}: multiple current values for card-one {(e, a)!r}")
            seen_one.add(one_key)
    return rows


def _replace_syncable_state(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    envelope: Mapping[str, Any],
) -> int:
    specs = _attr_specs(conn)
    attrs = _syncable_attr_names(specs)
    head = int(envelope["head_ord"])
    # A 12-digit ordinal-shaped key sorts below every 13-digit HLC minted by
    # the op log. The installed baseline therefore never masks incremental
    # post-head writes, while identical baseline rows remain deterministic.
    baseline_ord = f"{head:012d}"
    tx_note = (
        f"snapshot-ed25519/1 {envelope['plane']}:{envelope['plane_id']} "
        f"floor={envelope['floor_ord']} head={head}"
    )

    conn.execute("DROP TRIGGER IF EXISTS datom_no_delete")
    try:
        if attrs:
            marks = ",".join("?" for _ in attrs)
            conn.execute(f"DELETE FROM datom WHERE a IN ({marks})", attrs)
    finally:
        conn.execute(
            _schema_ddl("CREATE TRIGGER IF NOT EXISTS datom_no_delete", "END;"))

    params = (
        "assert",
        envelope["origin_host_id"],
        SNAPSHOT_WRAPPER,
        tx_note,
        baseline_ord,
    )
    if head > 0 and conn.execute(
            "SELECT 1 FROM tx WHERE id = ?", (head,)).fetchone() is None:
        tx_id = conn.execute(
            "INSERT INTO tx (id, op, agent, wrapper, note, hlc) VALUES (?, ?, ?, ?, ?, ?)",
            (head, *params),
        ).lastrowid
    else:
        tx_id = conn.execute(
            "INSERT INTO tx (op, agent, wrapper, note, hlc) VALUES (?, ?, ?, ?, ?)",
            params,
        ).lastrowid

    for row in rows:
        if row["a"].startswith(RETIRED_ATTR_PREFIXES):
            continue  # an older peer still exports them
        conn.execute(
            "INSERT OR IGNORE INTO entity (id, created_tx) VALUES (?, ?)",
            (row["e"], tx_id),
        )
        conn.execute(
            "INSERT INTO datom (e, a, v, tx, added, ord) VALUES (?, ?, ?, ?, 1, ?)",
            (row["e"], row["a"], row["v"], tx_id, baseline_ord),
        )
    return tx_id


def _int_or_zero(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _capture_user_ws_tombstones(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT e, a, v FROM v_current"
        " WHERE e >= 'user_ws:' AND e < 'user_ws;'"
        " AND a >= 'user_ws:' AND a < 'user_ws;'"
        " ORDER BY e, a, v"
    ).fetchall()
    attrs_by_entity: dict[str, dict[str, str]] = {}
    for e, a, v in rows:
        attrs_by_entity.setdefault(e, {})[a] = v

    tombstones: dict[str, dict[str, Any]] = {}
    for e, attrs in attrs_by_entity.items():
        status = attrs.get("user_ws:status", "")
        if status not in ("deleted", "archived"):
            continue
        row = conn.execute(
            "SELECT MAX(ord) FROM datom"
            " WHERE e = ? AND a >= 'user_ws:' AND a < 'user_ws;'",
            (e,),
        ).fetchone()
        tombstones[e] = {
            "status": status,
            "epoch": _int_or_zero(attrs.get("user_ws:lifecycle_epoch")),
            "deleted_at": attrs.get("user_ws:deleted_at"),
            "workspace_id": attrs.get("user_ws:workspace_id"),
            "attrs": attrs,
            "max_ord": (row[0] if row and row[0] else ""),
        }
    return tombstones


def _snapshot_user_ws_attrs(
    rows: list[dict[str, Any]],
    entities: Iterable[str],
) -> dict[str, dict[str, str]]:
    wanted = set(entities)
    out = {e: {} for e in wanted}
    for row in rows:
        e, a = row["e"], row["a"]
        if e in wanted and a.startswith("user_ws:"):
            out[e][a] = row["v"]
    return out


def _post_baseline_ord(
    conn: sqlite3.Connection,
    baseline_ord: str,
    local_ords: Iterable[str],
) -> str:
    clock = Hlc("snapshot")
    row = conn.execute(
        "SELECT MAX(hlc) FROM tx WHERE hlc GLOB ?", (HLC_GLOB,)
    ).fetchone()
    if row and row[0]:
        clock.observe(row[0])
    local_keys = [key for key in local_ords if key]
    for key in local_keys:
        clock.observe(key)
    candidate = clock.tick()
    upper = max([baseline_ord, *local_keys])
    if candidate <= upper:
        candidate = upper + "0"
    return candidate


def _preserve_user_ws_tombstones(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    envelope: Mapping[str, Any],
    tombstones: dict[str, dict[str, Any]],
) -> None:
    if not tombstones:
        return
    snapshot_attrs = _snapshot_user_ws_attrs(rows, tombstones)
    preserved: dict[str, tuple[dict[str, Any], dict[str, str]]] = {}
    for e, local in tombstones.items():
        snap = snapshot_attrs.get(e, {})
        snap_status = snap.get("user_ws:status", "")
        snap_epoch = _int_or_zero(snap.get("user_ws:lifecycle_epoch"))
        newer_lifecycle = (
            snap_epoch > local["epoch"]
            and snap_status in ("active", "deleted", "archived")
        )
        if not newer_lifecycle:
            preserved[e] = (local, snap)
    if not preserved:
        return

    baseline_ord = f"{int(envelope['head_ord']):012d}"
    ord_key = _post_baseline_ord(
        conn, baseline_ord, (local["max_ord"] for local, _snap in preserved.values())
    )
    tx_id = conn.execute(
        "INSERT INTO tx (op, agent, wrapper, note, hlc) VALUES (?, ?, ?, ?, ?)",
        (
            "assert",
            envelope["origin_host_id"],
            SNAPSHOT_WRAPPER,
            f"snapshot-ed25519/1 user-ws-tombstone-preserve head={envelope['head_ord']}",
            ord_key,
        ),
    ).lastrowid
    for e, (local, _snap) in preserved.items():
        conn.execute(
            "INSERT OR IGNORE INTO entity (id, created_tx) VALUES (?, ?)",
            (e, tx_id),
        )
        for a, v in sorted(local["attrs"].items()):
            conn.execute(
                "INSERT INTO datom (e, a, v, tx, added, ord) VALUES (?, ?, ?, ?, 1, ?)",
                (e, a, v, tx_id, ord_key),
            )


def install_snapshot(
    conn: sqlite3.Connection,
    snapshot: Mapping[str, Any],
    *,
    trusted_signers=None,
    expected_plane: str | None = None,
    expected_plane_id: str | None = None,
    allow_downgrade: bool = False,
) -> dict[str, Any]:
    """Verify and atomically install a signed current-state snapshot.

    Verification and state-shape validation complete before the write lock is
    taken. Inside the write transaction the local head is checked again so a
    racing writer cannot make a downgrade verdict stale. Any failure rolls the
    replacement back as one atomic unit.
    """
    envelope_value, datoms_value = _snapshot_parts(snapshot)
    local_head = head_ord(conn)
    envelope = verify_snapshot(
        envelope_value,
        datoms_value,
        trusted_signers=trusted_signers,
        expected_plane=expected_plane,
        expected_plane_id=expected_plane_id,
        min_head_ord=None if allow_downgrade else local_head,
    )
    rows = _canonical_validated_datoms(conn, datoms_value)

    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN IMMEDIATE")
    else:
        # A caller-owned outer transaction must not be able to keep half an
        # install after catching an error: nest the replacement in a real
        # savepoint while leaving commit ownership with the caller.
        conn.execute("SAVEPOINT agents_store_snapshot_install")
    try:
        current_head = head_ord(conn)
        if not allow_downgrade and current_head > 0 and envelope["head_ord"] <= current_head:
            raise SnapshotError("$.head_ord: snapshot head is below or equal to the local head")
        tombstones = _capture_user_ws_tombstones(conn)
        tx_id = _replace_syncable_state(conn, rows, envelope)
        _preserve_user_ws_tombstones(conn, rows, envelope, tombstones)
        _set_meta(conn, META_FLOOR_ORD, envelope["floor_ord"])
        _set_meta(conn, META_HEAD_ORD, envelope["head_ord"])
        _set_meta(conn, "floor_tx", envelope["floor_ord"])
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (META_SNAPSHOT_ORIGIN, envelope["origin_host_id"]),
        )
        if own:
            conn.execute("COMMIT")
        else:
            conn.execute("RELEASE SAVEPOINT agents_store_snapshot_install")
        return {
            "tx": tx_id,
            "floor_ord": envelope["floor_ord"],
            "head_ord": envelope["head_ord"],
            "datoms_installed": len(rows),
            "signer_did": envelope["signer_did"],
        }
    except BaseException:
        if own:
            conn.execute("ROLLBACK")
        else:
            conn.execute("ROLLBACK TO SAVEPOINT agents_store_snapshot_install")
            conn.execute("RELEASE SAVEPOINT agents_store_snapshot_install")
        raise
