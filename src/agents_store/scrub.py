"""Privileged physical redaction: the only path that deletes datom rows.

Append-only triggers block DELETE on datom/lineage. Redaction (GDPR /
accident) needs real removal, so this module drops the triggers inside a
guarded section, deletes, and always restores them. Audit comes first: a
refusal row records the scrub before anything is removed — the audit
itself is append-only.

A scrub is also a distributed event: it writes one PII-free
tx(op='scrub', hlc=T, note=target) plus a persistent tombstone —
scrubbed(e,T) for entities, scrubbed_attr(a,vhash,T) for attr- and
value-scoped scrubs. Synced peers ingest the tombstone and replay the
same local scrub, and any matching datom arriving later with ord <= T is
dropped — an offline peer cannot resurrect scrubbed content.

Convergence invariant: the physical purge deletes exactly the set the
tombstone gates at ingest — rows with ord <= T. A post-cutoff write
(ord > T) is legitimate new data on every peer: it survives the purge
where pre-applied and is admitted where it arrives late. Bounding the
delete to ord <= T is what makes scrub-then-write and write-then-scrub
converge to the same state regardless of delivery order.

The scrub tx is emitted even when nothing matched locally: a zero-match
scrub must still reach peers that do carry the data, and their
tombstones must gate late arrivals — absence of local rows is not
absence of the data fleet-wide.

Ordinary code must never call this; it is operator tooling, reached via
an explicit API/CLI, not through transact().
"""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from dataclasses import dataclass

from .db import _schema_ddl
from .hlc import Hlc, HLC_GLOB, is_hlc, normalize_node_id

SCRUB_WRAPPER = "scrub"
_DELETE_TRIGGERS = (
    "datom_no_delete", "datom_no_update", "lineage_no_delete",
    "provenance_no_delete", "refusal_no_update", "tx_no_update",
)


@dataclass(frozen=True)
class ScrubResult:
    entity: str
    tx: int                 # tombstone tx id (existing tx on repeat scrub)
    datoms_removed: int
    lineage_removed: int


def _audit(conn: sqlite3.Connection, entity: str, reason: str) -> None:
    conn.execute(
        "INSERT INTO refusal (wrapper, entity, attr, reason, payload) VALUES (?, ?, NULL, ?, NULL)",
        (SCRUB_WRAPPER, entity, reason),
    )


def _mint_ord(conn: sqlite3.Connection, node_id: str = "local") -> str:
    """Tombstone ordering key when the caller did not pin one: minted off
    the newest hlc in the log so it sorts above all recorded history."""
    clock = Hlc(normalize_node_id(node_id))
    row = conn.execute(
        "SELECT MAX(hlc) FROM tx WHERE hlc GLOB ?", (HLC_GLOB,)).fetchone()
    if row and row[0]:
        clock.observe(row[0])
    return clock.tick()


def _drop_purge_triggers(conn: sqlite3.Connection) -> None:
    for trig in _DELETE_TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {trig}")


def _restore_purge_triggers(conn: sqlite3.Connection) -> None:
    # single-statement executes: executescript would commit an open tx
    for trig in _DELETE_TRIGGERS:
        conn.execute(
            _schema_ddl(f"CREATE TRIGGER IF NOT EXISTS {trig}", "END;"))


def _prov_mentions(out_ref: str, in_refs: str, e: str) -> bool:
    try:
        if json.loads(out_ref).get("e") == e:
            return True
    except (ValueError, AttributeError):
        pass
    try:
        return any(
            isinstance(r, dict) and r.get("e") == e for r in json.loads(in_refs))
    except (ValueError, TypeError):
        return False


_ATTR_PURGE_TRIGGERS = ("datom_no_delete", "datom_no_update", "refusal_no_update", "tx_no_update")


def _drop_attr_purge_triggers(conn: sqlite3.Connection) -> None:
    for trig in _ATTR_PURGE_TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {trig}")


def _restore_attr_purge_triggers(conn: sqlite3.Connection) -> None:
    # single-statement executes: executescript would commit an open tx
    for trig in _ATTR_PURGE_TRIGGERS:
        conn.execute(
            _schema_ddl(f"CREATE TRIGGER IF NOT EXISTS {trig}", "END;"))


def _invalidate_tx_sigs(conn: sqlite3.Connection, tx_ids) -> None:
    for tx_id in sorted({int(t) for t in tx_ids}):
        conn.execute(
            "UPDATE tx SET origin_signer = NULL, origin_sig = NULL"
            " WHERE id = ? AND (origin_signer IS NOT NULL OR origin_sig IS NOT NULL)",
            (tx_id,))


def _attr_purge(conn: sqlite3.Connection, a: str, cutoff: str) -> int:
    """Replay a whole-attr scrub event — the physical delete scrub_datoms
    performs, shared by remote replay.

    Deletes exactly the rows the attr tombstone gates at ingest: ord <=
    cutoff. Post-cutoff writes are legitimate new data and survive.
    Refusal payloads for the attr are nulled in the same pass — redaction
    must not leave the values in the audit trail (mirrors the entity
    scrub's refusal redaction). Value-scoped scrubs must use
    _attr_hash_purge instead: the tombstone gate matches on the value
    fingerprint, so the purge must too — a plaintext-exact purge would
    diverge from the gate under a fingerprint collision."""
    _drop_attr_purge_triggers(conn)
    try:
        affected = [r[0] for r in conn.execute(
            "SELECT DISTINCT tx FROM datom WHERE a = ? AND ord <= ?",
            (a, cutoff)).fetchall()]
        n = conn.execute(
            "DELETE FROM datom WHERE a = ? AND ord <= ?",
            (a, cutoff)).rowcount
        if n > 0:
            _invalidate_tx_sigs(conn, affected)
        conn.execute(
            "UPDATE refusal SET payload = NULL WHERE attr = ?", (a,))
        return n
    finally:
        _restore_attr_purge_triggers(conn)


def _v_hash(v: str) -> str:
    """Value fingerprint for value-scoped scrubs: sha256[:12].

    Load-bearing for convergence, so the format is frozen: every peer
    must independently compute the SAME fingerprint for a wire value to
    replay the same value-scoped delete and to gate late arrivals at
    ingest. Salting or keying is impossible without fleet-wide key
    distribution — a per-scrub salt ships inside the event and is no
    secret, a keyed hash peers cannot recompute breaks the replay. The
    fingerprint's privacy property is wire/store plaintext avoidance,
    NOT cryptographic erasure: a low-entropy value (name, email) remains
    dictionary-confirmable against the hash by anyone who can read it —
    inherent to any deterministic fingerprint used for matching. For the
    primary use case (a leaked high-entropy secret) confirmation is
    infeasible. The 48-bit truncation can over-delete on collision
    (fail-closed for redaction), never under-delete.
    """
    return hashlib.sha256(v.encode("utf-8")).hexdigest()[:12]


def _attr_hash_purge(conn: sqlite3.Connection, a: str, v_hash: str,
                     cutoff: str) -> int:
    """Value-scoped replay of an 'attr-hash:a:hh' event: delete only
    datoms whose stored value hashes to the pinned fingerprint and whose
    ord <= cutoff — the plaintext value never crosses the wire.

    Refusal payloads are nulled by fingerprint match, not exact plaintext:
    a peer may carry the scrubbed value ONLY in a refusal payload (it
    refused the write that carried the secret) without any datom row —
    redaction must reach it there too."""
    _drop_attr_purge_triggers(conn)
    try:
        n = 0
        affected = []
        for (v,) in conn.execute(
                "SELECT DISTINCT v FROM datom WHERE a = ?", (a,)).fetchall():
            if _v_hash(v) == v_hash:
                affected.extend(r[0] for r in conn.execute(
                    "SELECT DISTINCT tx FROM datom WHERE a = ? AND v = ? AND ord <= ?",
                    (a, v, cutoff)).fetchall())
                n += conn.execute(
                    "DELETE FROM datom WHERE a = ? AND v = ? AND ord <= ?",
                    (a, v, cutoff)).rowcount
        if affected:
            _invalidate_tx_sigs(conn, affected)
        for rid, payload in conn.execute(
                "SELECT id, payload FROM refusal"
                " WHERE attr = ? AND payload IS NOT NULL", (a,)).fetchall():
            if _v_hash(payload) == v_hash:
                conn.execute(
                    "UPDATE refusal SET payload = NULL WHERE id = ?", (rid,))
        return n
    finally:
        _restore_attr_purge_triggers(conn)


def _v_hmac(a: str, v: str, key: bytes) -> str:
    """Keyed value fingerprint for fleet-keyed value-scoped scrubs:
    HMAC-SHA256[:32 hex] over the attr/value pair, NUL-separated so the
    fingerprint is domain-separated per attr — the same value under two
    attrs never shares a fingerprint. Byte-for-byte the
    ``agents-oplog-spec`` keyed-fingerprint contract so future spec
    adoption is seamless.

    Unlike the legacy unkeyed sha256[:12] fingerprint, a keyed mac is
    NOT dictionary-confirmable without the fleet key: scrubbing a
    low-entropy value (a name, an email) no longer leaks a confirmable
    plaintext oracle into the tombstone log. Key management is the
    fleet's problem (agents-relay host vault); this layer only knows
    bytes in, fingerprint out.
    """
    if not isinstance(key, bytes) or len(key) < 16:
        raise ValueError("scrub key must be bytes of at least 16 bytes")
    return hmac.new(key, f"{a}\x00{v}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _attr_hmac_purge(conn: sqlite3.Connection, a: str, key: bytes,
                     mac: str, cutoff: str) -> int:
    """Keyed value-scoped replay of an 'attr-hmac:v<gen>:a:<hex32>' event:
    delete only datoms whose stored value HMACs to the pinned mac and
    whose ord <= cutoff. Mirrors _attr_hash_purge exactly except the
    fingerprint is keyed — refusal payloads are nulled by the same keyed
    match so redaction reaches values held only in the audit trail."""
    _drop_attr_purge_triggers(conn)
    try:
        n = 0
        affected = []
        for (v,) in conn.execute(
                "SELECT DISTINCT v FROM datom WHERE a = ?", (a,)).fetchall():
            if _v_hmac(a, v, key) == mac:
                affected.extend(r[0] for r in conn.execute(
                    "SELECT DISTINCT tx FROM datom WHERE a = ? AND v = ? AND ord <= ?",
                    (a, v, cutoff)).fetchall())
                n += conn.execute(
                    "DELETE FROM datom WHERE a = ? AND v = ? AND ord <= ?",
                    (a, v, cutoff)).rowcount
        if affected:
            _invalidate_tx_sigs(conn, affected)
        for rid, payload in conn.execute(
                "SELECT id, payload FROM refusal"
                " WHERE attr = ? AND payload IS NOT NULL", (a,)).fetchall():
            if _v_hmac(a, payload, key) == mac:
                conn.execute(
                    "UPDATE refusal SET payload = NULL WHERE id = ?", (rid,))
        return n
    finally:
        _restore_attr_purge_triggers(conn)


def _purge(conn: sqlite3.Connection, e: str, cutoff: str) -> tuple[int, int]:
    """Delete e's datoms with ord <= cutoff, its lineage rows and
    provenance references, and redact refusal payloads for e; the
    append-only triggers are dropped and restored inside the caller's
    transaction.

    The datom delete is ord-bounded because the tombstone only gates
    ord <= cutoff at ingest: a post-cutoff write is legitimate new data
    and must survive on every peer. The entity row is deleted only when
    no datoms survive — datom.e references it, and a live post-scrub
    entity keeps its (PII-free) id row. Lineage/provenance rows never
    cross the wire, so their wholesale deletion stays convergent."""
    _drop_purge_triggers(conn)
    try:
        affected = [r[0] for r in conn.execute(
            "SELECT DISTINCT tx FROM datom WHERE e = ? AND ord <= ?",
            (e, cutoff)).fetchall()]
        d = conn.execute(
            "DELETE FROM datom WHERE e = ? AND ord <= ?", (e, cutoff)).rowcount
        if d > 0:
            _invalidate_tx_sigs(conn, affected)
        l = conn.execute(
            "DELETE FROM lineage WHERE child = ? OR parent = ?", (e, e)).rowcount
        if conn.execute(
                "SELECT 1 FROM datom WHERE e = ? LIMIT 1", (e,)).fetchone() is None:
            conn.execute("DELETE FROM entity WHERE id = ?", (e,))
        prov_rows = conn.execute(
            "SELECT rowid, out_ref, in_refs FROM provenance").fetchall()
        for rid, out_ref, in_refs in prov_rows:
            if _prov_mentions(out_ref, in_refs, e):
                conn.execute("DELETE FROM provenance WHERE rowid = ?", (rid,))
        conn.execute("UPDATE refusal SET payload = NULL WHERE entity = ?", (e,))
    finally:
        _restore_purge_triggers(conn)
    return d, l


def scrub_entity(
    conn: sqlite3.Connection,
    e: str,
    *,
    reason: str = "scrub",
    ord_key: str = "",
    node_id: str = "local",
) -> ScrubResult:
    """Physically remove an entity's datoms, lineage rows, and entity row;
    leaves a PII-free tombstone so sync propagates the deletion."""
    if ord_key and not is_hlc(ord_key):
        raise ValueError(f"scrub_entity: bad ord_key {ord_key!r}")
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN IMMEDIATE")
    try:
        if not ord_key:
            ord_key = _mint_ord(conn, node_id)
        already = conn.execute(
            "SELECT hlc FROM scrubbed WHERE e = ?", (e,)).fetchone()
        _audit(conn, e, reason)
        if already is None:
            cutoff = ord_key
            tx_id = conn.execute(
                "INSERT INTO tx (op, agent, wrapper, note, hlc) VALUES ('scrub', ?, ?, ?, ?)",
                (SCRUB_WRAPPER, SCRUB_WRAPPER, e, ord_key),
            ).lastrowid
            conn.execute(
                "INSERT INTO scrubbed (e, hlc) VALUES (?, ?)", (e, ord_key))
        else:
            # repeat scrub (e.g. remote tombstone replayed after local one):
            # still delete anything that slipped in since, keep the LATEST
            # hlc (a later cutoff covers more late arrivals)
            cutoff = max(already[0], ord_key)
            if cutoff != already[0]:
                _update_scrubbed(conn, e, cutoff)
                # a stricter cutoff is a new tombstone event — it must
                # reach the peers too, or they keep the weaker one
                tx_id = conn.execute(
                    "INSERT INTO tx (op, agent, wrapper, note, hlc)"
                    " VALUES ('scrub', ?, ?, ?, ?)",
                    (SCRUB_WRAPPER, SCRUB_WRAPPER, e, cutoff)).lastrowid
            else:
                tx_row = conn.execute(
                    "SELECT id FROM tx WHERE op = 'scrub' AND note = ? ORDER BY id LIMIT 1",
                    (e,)).fetchone()
                tx_id = tx_row[0] if tx_row else 0
        d, l = _purge(conn, e, cutoff)
        if own:
            conn.execute("COMMIT")
    except BaseException:
        if own:
            conn.execute("ROLLBACK")
        raise
    return ScrubResult(entity=e, tx=tx_id, datoms_removed=d,
                       lineage_removed=l)


def _update_scrubbed(conn: sqlite3.Connection, e: str, hlc: str) -> None:
    """scrubbed has no append-only trigger; the stricter cutoff is stored."""
    conn.execute("UPDATE scrubbed SET hlc = ? WHERE e = ?", (hlc, e))


def scrub_datoms(
    conn: sqlite3.Connection,
    *,
    a: str,
    v: str | None = None,
    reason: str = "scrub",
    ord_key: str = "",
    node_id: str = "local",
    scrub_key: bytes | None = None,
    key_gen: int = 1,
) -> int:
    """Remove all datoms carrying attr `a` (optionally restricted to value
    `v`) across entities — e.g. one leaked secret field everywhere.

    Writes a persistent scrubbed_attr tombstone (vhash '' for a whole
    attr, sha256[:12] of v when value-scoped) and ALWAYS emits the scrub
    tx — even when nothing matched locally: a zero-match scrub must still
    propagate, because peers that do carry the data need both the delete
    and the gate against late pre-cutoff arrivals. The purge and the
    tombstone share one cutoff: rows with ord <= cutoff, no more."""
    if ord_key and not is_hlc(ord_key):
        raise ValueError(f"scrub_datoms: bad ord_key {ord_key!r}")
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN IMMEDIATE")
    try:
        if not ord_key:
            ord_key = _mint_ord(conn, node_id)
        keyed = v is not None and scrub_key is not None
        if keyed:
            if (not isinstance(key_gen, int) or isinstance(key_gen, bool)
                    or key_gen < 1):
                raise ValueError(f"scrub_datoms: bad key_gen {key_gen!r}")
            mac = _v_hmac(a, v, scrub_key)
            vhash = f"hmac:v{key_gen}:{mac}"
        else:
            vhash = "" if v is None else _v_hash(v)
        already = conn.execute(
            "SELECT hlc FROM scrubbed_attr WHERE a = ? AND vhash = ?",
            (a, vhash)).fetchone()
        # the effective cutoff never retreats: a repeat scrub covers at
        # least what the earlier tombstone already gates
        cutoff = ord_key if already is None else max(already[0], ord_key)
        _audit(conn, f"attr:{a}", reason)
        # value-scoped purges match on the value fingerprint — the exact
        # predicate the tombstone gate applies at ingest (plaintext-exact
        # matching would diverge under a fingerprint collision)
        if v is None:
            n = _attr_purge(conn, a, cutoff)
        elif keyed:
            n = _attr_hmac_purge(conn, a, scrub_key, mac, cutoff)
        else:
            n = _attr_hash_purge(conn, a, vhash, cutoff)
        conn.execute(
            "INSERT INTO scrubbed_attr (a, vhash, hlc) VALUES (?, ?, ?)"
            " ON CONFLICT(a, vhash) DO UPDATE SET hlc = MAX(hlc, excluded.hlc)",
            (a, vhash, cutoff))
        # propagate the attr-level delete as a scrub event: peers replay
        # the same delete and the origined tx dedupes the echo. tx is
        # append-only and the envelope broadcasts to every peer, so the
        # note never carries the plaintext value — a v-scoped scrub ships
        # the attr plus a fingerprint of v (keyed HMAC when a fleet key
        # is given, legacy unkeyed sha256[:12] otherwise). The keyed note
        # pins the key generation so rotation history replays cleanly.
        if v is None:
            note = f"attr:{a}"
        elif keyed:
            note = f"attr-hmac:v{key_gen}:{a}:{mac}"
        else:
            note = f"attr-hash:{a}:{_v_hash(v)}"
        conn.execute(
            "INSERT INTO tx (op, agent, wrapper, note, hlc)"
            " VALUES ('scrub', ?, ?, ?, ?)",
            (SCRUB_WRAPPER, SCRUB_WRAPPER, note, cutoff))
        if own:
            conn.execute("COMMIT")
    except BaseException:
        if own:
            conn.execute("ROLLBACK")
        raise
    return n
