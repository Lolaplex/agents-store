"""Remote op ingest + local log tail for the sync distributor.

The distributor (agents-sync) owns delivery; this module owns semantics.
A remote op is one remote tx: its datoms land verbatim under a new local
tx stamped with the remote's hlc (ord) and (origin_actor, origin_seq).

Rules (frontier review 22.11, hardened W03):

- Idempotent: (origin_actor, origin_seq) is unique — redelivery of the
  same remote tx never mints a second tx row. Redelivery REPROCESSES
  datom ops against the current attr registry: datoms once refused as
  unknown_attr apply late after schema catch-up under the same origin
  tx, already-present datoms count as dupes, still-refused datoms
  report refused again (so the ack stays withheld until the op fully
  applies — opdist relies on this for its redelivery-heals-schema-skew
  contract). Scrub redelivery dedupes without reprocessing: a tombstone
  is already final. The dedupe runs BEFORE any write, for scrub ops too.
- Atomic: op, tx row and every datom/refusal commit together — a crash
  mid-ingest leaves nothing, so replay applies cleanly.
- Self-echo: ops that originated HERE (actor == local_node_id) and whose
  local tx still exists dedupe to zero new rows, no phantom tx.
- Per-datom dedupe: ux_datom_eav_ord ignores facts already present
  (partial replay, re-delivered single facts).
- Canonicalization, deterministic for every receiver:
  * same (e,a,v) twice in one tx -> retract (added=0) wins;
  * >1 distinct asserted value for a card-one (e,a) at the same ord ->
    max(v) wins + refusal 'card_one_same_ord'.
- Scrub tombstones: datoms for a scrubbed entity with ord <= the scrub
  hlc are dropped; attr-level scrubs write scrubbed_attr rows that gate
  the same way (whole-attr on vhash '', value-scoped on the wire value's
  sha256[:12]). op='scrub' replays the delete + tombstone under an
  ORIGINED tx — a replayed scrub produces nothing for ops_since to ship
  back, so hubs and spokes cannot echo it to each other forever. The
  replayed purge is bounded to ord <= the cutoff: exactly the set the
  tombstone gates, so post-cutoff writes survive on every peer.
- Validation: op must be a real tx op, non-empty hlc must be strict
  hlc shape, and each wire value must parse under its attr's value_type —
  garbage is a loud refusal row, never corrupt rows.
- Grants are NOT re-checked: the origin already gate-kept the write;
  re-checking would diverge across nodes with different cert state.
  Unknown and never-syncable attrs are skipped loudly as refusal rows.
- Scrub capability: op='scrub' physically deletes rows on every peer,
  so callers that ingest REMOTE ops must pass allow_scrub=False when
  the origin's authority is not established (board #325). The default
  keeps direct/operator ingest working; a refused scrub is a loud
  'scrub_capability' refusal row and purges nothing.
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from typing import Iterable

from .contracts import VALID_OPS
from .hlc import MAX_DRIFT_MS, _parse, is_hlc
from .store import _valid_text

# (e, a, v, added) — v already store-encoded text
RemoteDatom = tuple[str, str, str, bool]

INGEST_WRAPPER = "sync"
SNAPSHOT_WRAPPER = "snapshot"

# attr names starting with these prefixes never cross the wire, in either
# direction — enforced here so agents-sync can stay store-agnostic.
# Matched case-insensitively.
NEVER_SYNC_PREFIXES = ("local:", "secret:", "vault:", "host:")

# Domains no release writes any more. Older peers may still send them, so
# they are dropped silently on ingest (a refusal would withhold the ack and
# make the peer resend forever) and never exported. The attrs stay syncable
# so that a whole-attr scrub can still reach every peer.
RETIRED_ATTR_PREFIXES = ("chat_msg:", "chat_session:")


class ResyncRequired(Exception):
    """ops_since called with a cursor behind the compaction floor: the
    caller must request a snapshot replay instead of a tail.

    Carries structured ``.cursor``/``.floor`` metadata (both ints or
    None) so transport layers can route/log the gap without reparsing
    the message string. Fully backwards-compatible with the 1-arg form.
    """

    def __init__(self, message, *, cursor=None, floor=None):
        super().__init__(message)
        self.cursor = cursor
        self.floor = floor


@dataclass(frozen=True)
class IngestResult:
    tx: int             # local tx the op landed under (existing one on dedupe)
    applied: int        # datoms newly written
    dupes: int          # datoms already present (re-delivery / self-echo)
    refused: int        # datoms skipped as refusals


def _syncable(conn: sqlite3.Connection, a: str, known: set[str]) -> bool:
    if a not in known:
        return False
    if a.lower().startswith(NEVER_SYNC_PREFIXES):
        return False
    row = conn.execute("SELECT syncable FROM attr WHERE name = ?", (a,)).fetchone()
    return bool(row and row[0])


def _scrub_attr_target(note: str) -> tuple[str, tuple[str, str]] | None:
    """-> (attr, (kind, arg)) for attr-level scrub notes, else None:
    'attr:a[=v]' carries a plain purge spec; 'attr-hash:a:hh' carries a
    sha256[:12] fingerprint of the scrubbed value so replay stays
    value-scoped without the plaintext ever crossing the wire;
    'attr-hmac:v<gen>:a:<hex32>' carries a keyed HMAC fingerprint pinned
    to one fleet key generation. A malformed attr-hmac note parses as
    ('hmac_bad', target) so ingest refuses it loudly as bad_scrub
    instead of misparsing garbage as an entity id."""
    if note.startswith("attr-hmac:"):
        rest = note[len("attr-hmac:"):]
        if not rest.startswith("v"):
            return "", ("hmac_bad", note)
        rest = rest[1:]
        gen_text, _, tail = rest.partition(":")
        try:
            gen = int(gen_text)
        except ValueError:
            gen = 0
        attr, _, mac = tail.rpartition(":")
        if (gen < 1 or not attr or len(mac) != 32
                or mac != mac.lower()
                or any(c not in "0123456789abcdef" for c in mac)):
            return "", ("hmac_bad", note)
        return attr, ("hmac", (gen, mac))
    if note.startswith("attr-hash:"):
        attr, _, h = note[len("attr-hash:"):].rpartition(":")
        return attr, ("hash", h)
    if note.startswith("attr:"):
        spec = note[len("attr:"):]
        return spec.partition("=")[0], ("spec", spec)
    return None


def _lookup_scrub_key(scrub_keys, gen: int):
    """Resolve fleet scrub key bytes for one generation.

    ``scrub_keys`` is either a mapping ``{int_gen: key_bytes}`` or a
    callable ``scrub_keys(gen) -> bytes | None``. Anything that is not
    bytes of at least 16 bytes resolves to None — a malformed vault
    entry must fail closed exactly like a missing key, never silently
    key a purge with garbage."""
    if scrub_keys is None:
        return None
    if callable(scrub_keys):
        try:
            key = scrub_keys(gen)
        except Exception:  # noqa: BLE001 - lookup failure == missing key
            return None
    else:
        key = scrub_keys.get(gen)
        if key is None and not isinstance(gen, str):
            key = scrub_keys.get(str(gen))
    if isinstance(key, bytes) and len(key) >= 16:
        return key
    return None


def _refuse(conn, e: str, a: str | None, reason: str, payload) -> None:
    """Append the audit row — idempotently. Redelivery reprocesses every
    datom (schema catch-up healing), so the same refusal would otherwise
    pile up one identical row per retry; exact duplicates carry no
    information, the first occurrence already records the fact."""
    payload = None if payload is None else str(payload)
    dupe = conn.execute(
        "SELECT 1 FROM refusal WHERE wrapper = ? AND entity IS ? AND attr IS ?"
        " AND reason = ? AND payload IS ? LIMIT 1",
        (INGEST_WRAPPER, e, a, reason, payload),
    ).fetchone()
    if dupe is not None:
        return
    conn.execute(
        "INSERT INTO refusal (wrapper, entity, attr, reason, payload) VALUES (?, ?, ?, ?, ?)",
        (INGEST_WRAPPER, e, a, reason, payload),
    )


def advance_snapshot_head(conn: sqlite3.Connection, actor: str, seq: int) -> None:
    """Advance the installed snapshot plane head for the snapshot origin.

    ``head_ord`` is a plane watermark, not a local SQLite rowid: once a
    snapshot is installed the local tx sequence may already contain rows and
    can no longer represent it. Only ops carrying the snapshot origin host's
    actor id participate in that ordinal sequence. Other actors still ingest
    normally; they simply do not move this watermark.
    """
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
        return
    row = conn.execute(
        "SELECT value FROM meta WHERE key = 'snapshot_origin_host_id'").fetchone()
    if row is None or row[0] != actor:
        return
    head = conn.execute(
        "SELECT value FROM meta WHERE key = 'head_ord'").fetchone()
    if head is None:
        return
    try:
        current = int(head[0])
    except (TypeError, ValueError):
        return
    if seq > current:
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('head_ord', ?)",
            (str(seq),))


def record_auth_refusal(conn: sqlite3.Connection, actor: str, seq: int,
                        reason: str, detail: str = "") -> IngestResult:
    """Audit one signature/authorization refusal WITHOUT touching dedupe.

    Frame-security failures are transport-level rejections, not store
    content: no tx row lands and the ``(origin_actor, origin_seq)`` dedupe
    index stays untouched, so a later redelivery of the same op — correctly
    signed, or after key trust changes — still applies. The refusal row is
    the auditable evidence that the op was seen and rejected.
    """
    _refuse(conn, None, None, reason, f"{actor}@{seq} {detail}".strip())
    return IngestResult(tx=0, applied=0, dupes=0, refused=1)


def _collapse(items: list[RemoteDatom]) -> list[RemoteDatom]:
    """Retract wins on same (e,a,v) within one tx; then card-one
    canonicalize: multiple asserted values for the same (e,a) collapse to
    max(v) + are flagged for refusal logging by the caller."""
    best: dict[tuple, bool] = {}
    order: dict[tuple, int] = {}
    for i, (e, a, v, added) in enumerate(items):
        key = (e, a, v)
        if key not in best:
            order[key] = i
        best[key] = best.get(key, added) and added
    return [(e, a, v, added) for (e, a, v), added in
            sorted(best.items(), key=lambda kv: order[kv[0]])]


def ingest(
    conn: sqlite3.Connection,
    actor: str,
    seq: int,
    hlc: str,
    datoms: Iterable[RemoteDatom],
    *,
    op: str = "assert",
    note: str | None = None,
    clock=None,
    local_node_id: str | None = None,
    allow_scrub: bool = True,
    scrub_keys=None,
    origin_signer: str | None = None,
    origin_sig: str | None = None,
) -> IngestResult:
    raw_datoms = list(datoms)
    items = _collapse(raw_datoms)
    collapsed = len(items) != len(raw_datoms)
    if op not in VALID_OPS:
        _refuse(conn, None, None, "bad_op", f"{op} from {actor}@{seq}")
        return IngestResult(tx=0, applied=0, dupes=0, refused=len(items) or 1)
    if op == "scrub" and not allow_scrub:
        # Capability gate (board #325): scrub is the one op that physically
        # deletes rows on every peer, so a caller that cannot vouch for the
        # origin's authority passes allow_scrub=False. The refusal row is
        # the audit trail — the tombstone never lands and nothing is
        # purged. The dedupe index is untouched, so a later re-delivery
        # WITH authority (or an operator scrub) still applies.
        _refuse(conn, None, None, "scrub_capability",
                f"{actor}@{seq} note={note!r}")
        return IngestResult(tx=0, applied=0, dupes=0, refused=1)
    if hlc and not is_hlc(hlc):
        # garbage like 'zzzz' would win LWW forever; reject the whole op
        _refuse(conn, None, None, "bad_hlc", hlc)
        return IngestResult(tx=0, applied=0, dupes=0, refused=len(items) or 1)
    if hlc:
        # a far-future hlc passes is_hlc but must never reach tx/datom:
        # its ord would hijack v_current forever and MAX(tx.hlc) would pin
        # the local clock at the drift clamp on every subsequent tick.
        rms = _parse(hlc)[0]
        if rms > int(time.time() * 1000) + MAX_DRIFT_MS:
            _refuse(conn, None, None, "clock_skew", hlc)
            return IngestResult(tx=0, applied=0, dupes=0,
                                refused=len(items) or 1)

    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        # dedupe first — for scrub ops too: a replayed tombstone must not
        # mint a new un-origined local tx (the hub<->spoke echo storm).
        # The check sits inside BEGIN IMMEDIATE: read-then-insert outside
        # the write lock races into a ux_tx_origin IntegrityError.
        #
        # A known origin is NOT an early return for datom ops: the first
        # delivery may have refused datoms against the then-current attr
        # registry (unknown_attr schema skew), and the ack contract
        # withholds the ack for exactly that case — so redelivery is the
        # ONLY healing path. Reprocessing is idempotent (INSERT OR IGNORE
        # per datom, refusal rows deduped exact-match): what already
        # applied counts as dupes, what validates now applies late under
        # the same origin tx, what still refuses reports refused again.
        # Reporting dupes for never-applied datoms would ack them into a
        # blackhole (agents-board #271 D2).
        res = None
        row = conn.execute(
            "SELECT id FROM tx WHERE origin_actor = ? AND origin_seq = ?",
            (actor, seq),
        ).fetchone()
        if row is not None:
            if op == "scrub":
                res = IngestResult(tx=row[0], applied=0, dupes=len(items),
                                   refused=0)
            else:
                res = _ingest_datoms(conn, actor, seq, hlc, items,
                                     op=op, note=note, existing_tx=row[0],
                                     scrub_keys=scrub_keys, collapsed=collapsed)
        elif local_node_id and actor == local_node_id:
            # self-echo: minted here; dedupe without a new tx row
            own = conn.execute(
                "SELECT id FROM tx WHERE id = ? AND origin_actor IS NULL",
                (seq,),
            ).fetchone()
            if own is not None:
                res = IngestResult(tx=own[0], applied=0, dupes=len(items),
                                   refused=0)
        if res is None:
            if op == "scrub":
                res = _ingest_scrub(conn, actor, seq, hlc, note,
                                    scrub_keys=scrub_keys,
                                    origin_signer=origin_signer,
                                    origin_sig=origin_sig)
            else:
                res = _ingest_datoms(conn, actor, seq, hlc, items,
                                     op=op, note=note, scrub_keys=scrub_keys,
                                     origin_signer=origin_signer,
                                     origin_sig=origin_sig, collapsed=collapsed)
            if clock is not None and hlc:
                clock.observe(hlc)
        if res.refused == 0:
            advance_snapshot_head(conn, actor, seq)
        if own_tx:
            conn.execute("COMMIT")
        return res
    except BaseException:
        if own_tx:
            conn.execute("ROLLBACK")
        raise


def _ingest_scrub(conn: sqlite3.Connection, actor: str, seq: int, hlc: str,
                  note: str | None, *, scrub_keys=None,
                  origin_signer: str | None = None,
                  origin_sig: str | None = None) -> IngestResult:
    """Remote hard-delete tombstone: note carries the entity id, hlc is the
    cutoff. Delete + scrubbed + the ORIGINED scrub tx commit together;
    ops_since ships it back with the foreign origin, so it dedupes at the
    sender instead of re-scrubbing (no echo storm).

    An attr-level target is a delete request, not a license: the named
    attr must be syncable here — a remote peer can never wipe local:* /
    secret:* / vault:* / host:* datoms."""
    target = (note or "").strip()
    if not target:
        _refuse(conn, None, None, "bad_scrub", note)
        return IngestResult(tx=0, applied=0, dupes=0, refused=1)
    from .scrub import (_attr_hash_purge, _attr_hmac_purge, _attr_purge,
                        _audit, _purge, _v_hash)
    cutoff = hlc or f"{seq:012d}.{actor}"
    attr_target = _scrub_attr_target(target)
    if attr_target is not None:
        # attr-level scrub event: replay the physical delete plus the
        # persistent attr tombstone — no entity tombstone (the entity
        # itself survives). The purge is bounded to ord <= cutoff, the
        # exact set the tombstone gates from now on.
        attr, (kind, arg) = attr_target
        if kind == "hmac_bad":
            # a malformed attr-hmac note must refuse loudly here — never
            # fall through to the entity-scrub path where garbage would
            # tombstone a phantom entity id
            _refuse(conn, None, None, "bad_scrub", note)
            return IngestResult(tx=0, applied=0, dupes=0, refused=1)
        if not attr or (kind == "hash" and not arg):
            # an empty fingerprint is never a real sha256[:12] — and if it
            # were accepted it would write a vhash='' WHOLE-attr tombstone
            # while purging nothing, breaking purge-set == gate-set
            _refuse(conn, None, None, "bad_scrub", note)
            return IngestResult(tx=0, applied=0, dupes=0, refused=1)
        known = {r[0] for r in conn.execute("SELECT name FROM attr")}
        if not _syncable(conn, attr, known):
            _refuse(conn, None, attr, "scrub_forbidden_attr", note)
            return IngestResult(tx=0, applied=0, dupes=0, refused=1)
        if kind == "hmac":
            gen, mac = arg
            key = _lookup_scrub_key(scrub_keys, gen)
            if key is None:
                # Missing key = loud refusal, NOT silent pass-through:
                # purge nothing, write no tombstone, and crucially insert
                # NO tx row — ux_tx_origin stays untouched so redelivery
                # heals automatically once the key generation arrives.
                _refuse(conn, None, attr, "missing_scrub_key",
                        f"{actor}@{seq} gen=v{gen} attr={attr}")
                return IngestResult(tx=0, applied=0, dupes=0, refused=1)
            d = _attr_hmac_purge(conn, attr, key, mac, cutoff)
            vhash = f"hmac:v{gen}:{mac}"
            conn.execute(
                "INSERT INTO scrubbed_attr (a, vhash, hlc) VALUES (?, ?, ?)"
                " ON CONFLICT(a, vhash) DO UPDATE SET hlc = MAX(hlc, excluded.hlc)",
                (attr, vhash, cutoff))
            _audit(conn, target, "remote scrub")
            tx_id = conn.execute(
                "INSERT INTO tx (op, agent, wrapper, note, hlc, origin_actor, origin_seq,"
                " origin_signer, origin_sig)"
                " VALUES ('scrub', ?, ?, ?, ?, ?, ?, ?, ?)",
                (actor, INGEST_WRAPPER, target, cutoff, actor, seq,
                 origin_signer, origin_sig),
            ).lastrowid
            return IngestResult(tx=tx_id, applied=d, dupes=0, refused=0)
        if kind == "hash":
            d = _attr_hash_purge(conn, attr, arg, cutoff)
            vhash = arg
        else:
            _a, eq, _v = arg.partition("=")
            if eq:
                # legacy plaintext spec form: purge by fingerprint so the
                # delete covers exactly what the value tombstone gates
                vhash = _v_hash(_v)
                d = _attr_hash_purge(conn, attr, vhash, cutoff)
            else:
                vhash = ""
                d = _attr_purge(conn, attr, cutoff)
        conn.execute(
            "INSERT INTO scrubbed_attr (a, vhash, hlc) VALUES (?, ?, ?)"
            " ON CONFLICT(a, vhash) DO UPDATE SET hlc = MAX(hlc, excluded.hlc)",
            (attr, vhash, cutoff))
        _audit(conn, target, "remote scrub")
    else:
        d, _l = _purge(conn, target, cutoff)
        conn.execute(
            "INSERT INTO scrubbed (e, hlc) VALUES (?, ?)"
            " ON CONFLICT(e) DO UPDATE SET hlc = MAX(hlc, excluded.hlc)",
            (target, cutoff))
        _audit(conn, target, "remote scrub")
    tx_id = conn.execute(
        "INSERT INTO tx (op, agent, wrapper, note, hlc, origin_actor, origin_seq,"
        " origin_signer, origin_sig)"
        " VALUES ('scrub', ?, ?, ?, ?, ?, ?, ?, ?)",
        (actor, INGEST_WRAPPER, target, cutoff, actor, seq, origin_signer, origin_sig),
    ).lastrowid
    return IngestResult(tx=tx_id, applied=d, dupes=0, refused=0)


def _ingest_datoms(conn: sqlite3.Connection, actor: str, seq: int, hlc: str,
                   items: list[RemoteDatom], *, op: str,
                   note: str | None,
                   existing_tx: int | None = None,
                   scrub_keys=None,
                   origin_signer: str | None = None,
                   origin_sig: str | None = None,
                   collapsed: bool = False) -> IngestResult:
    """Apply a remote datom op. When ``existing_tx`` is set this is a
    redelivery reprocess: the origin tx row already exists from the first
    (partial) application and late-validating datoms join that same tx —
    they ARE members of that remote tx, applied after schema catch-up."""
    from .scrub import _v_hash, _v_hmac
    specs = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT name, value_type, cardinality FROM attr")}
    known = set(specs)
    scrubbed = {r[0]: r[1] for r in conn.execute("SELECT e, hlc FROM scrubbed")}
    # attr tombstones gate exactly like entity tombstones: a matching
    # datom at ord <= the scrub cutoff belongs to redacted history, so it
    # is dropped and counted as a dupe. vhash '' is the whole-attr row;
    # value-scoped rows match on the wire value's sha256[:12] — the same
    # deterministic fingerprint the purge replayed.
    attr_cut: dict[str, str] = {}
    val_cut: dict[tuple[str, str], str] = {}
    hmac_cut: dict[str, list] = {}
    for a, vhash, h in conn.execute(
            "SELECT a, vhash, hlc FROM scrubbed_attr"):
        if vhash.startswith("hmac:v"):
            try:
                gen = int(vhash[len("hmac:v"):].split(":", 1)[0])
                mac = vhash.rsplit(":", 1)[1]
            except (ValueError, IndexError):
                continue  # malformed tombstone row gates nothing
            hmac_cut.setdefault(a, []).append((gen, mac, h))
        elif vhash:
            val_cut[(a, vhash)] = h
        else:
            attr_cut[a] = h
    val_attrs = {a for a, _vh in val_cut}

    # refuse non-syncable + unparseable datoms up front so they cannot
    # poison the same-ord card-one canonicalize below
    checked: list[RemoteDatom] = []
    refused = 0
    retired = 0
    for e, a, v, added in items:
        if a.startswith(RETIRED_ATTR_PREFIXES):
            retired += 1
        elif not _syncable(conn, a, known):
            _refuse(conn, e, a,
                    "non_syncable_attr" if a in known else "unknown_attr", v)
            refused += 1
        elif not _valid_text(specs[a][0], v):
            _refuse(conn, e, a, "bad_value", v)
            refused += 1
        else:
            checked.append((e, a, v, added))

    # card-one canonicalize: distinct asserted values at same (e,a) -> max
    one_multi: dict[tuple, list[str]] = {}
    for e, a, v, added in checked:
        if added and specs[a][1] == "one":
            one_multi.setdefault((e, a), [])
            if v not in one_multi[(e, a)]:
                one_multi[(e, a)].append(v)
    losers: set[tuple] = set()
    for (e, a), vs in one_multi.items():
        if len(vs) > 1:
            losers.update((e, a, v) for v in vs if v != max(vs))

    touches_signer_rev = any(
        str(e).startswith("signer_rev:") or str(a).startswith("signer_rev:")
        for e, a, _v, _ad in items)

    # pre-v6 remote ops may carry an empty hlc; fall back to the origin
    # seq so distinct remote txs still get distinct ordering keys
    ord_key = hlc or f"{seq:012d}.{actor}"
    applied = 0
    dupes = dropped = retired  # datoms gated by a tombstone join these below
    to_insert: list[RemoteDatom] = []
    for e, a, v, added in checked:
        # tombstones gate BEFORE the card-one refusal: a redacted value
        # must not even leave its plaintext in a refusal payload
        scrub_hlc = scrubbed.get(e)
        if scrub_hlc is not None and ord_key <= scrub_hlc:
            dupes += 1  # tombstoned: entity was hard-deleted after this ord
            dropped += 1
            continue
        acut = attr_cut.get(a)
        if acut is not None and ord_key <= acut:
            dupes += 1  # whole-attr scrub covers this ord
            dropped += 1
            continue
        if a in val_attrs:
            vcut = val_cut.get((a, _v_hash(v)))
            if vcut is not None and ord_key <= vcut:
                dupes += 1  # value-scoped scrub covers this exact value
                dropped += 1
                continue
        if a in hmac_cut:
            hit = False
            missing = False
            for gen, mac, hcut in hmac_cut[a]:
                if ord_key > hcut:
                    continue  # post-cutoff write is legitimate new data
                key = _lookup_scrub_key(scrub_keys, gen)
                if key is None:
                    # FAIL CLOSED: without the key we cannot prove this
                    # value is not the scrubbed one — silently applying
                    # could resurrect redacted content, so the datom
                    # refuses loudly and redelivery heals once the key
                    # generation is in the vault.
                    missing = True
                    break
                if _v_hmac(a, v, key) == mac:
                    hit = True
                    break
            if missing:
                _refuse(conn, e, a, "missing_scrub_key", f"gen=v{gen}")
                refused += 1
                continue
            if hit:
                dupes += 1  # keyed value-scoped scrub covers this value
                dropped += 1
                continue
        if (e, a, v) in losers:
            _refuse(conn, e, a, "card_one_same_ord", v)
            refused += 1
            continue
        to_insert.append((e, a, v, added))

    stored_exact = (not collapsed) and (refused == 0) and (dropped == 0)
    if existing_tx is None and origin_signer and stored_exact and to_insert:
        # Check ux_datom_eav_ord collisions before inserting tx: if any wire
        # datom already exists under another tx at the same (e, a, v, ord),
        # INSERT OR IGNORE will skip it and ops_since() would emit a strict
        # subset of the signed wire datoms.
        for e, a, v, _added in to_insert:
            if conn.execute(
                "SELECT 1 FROM datom WHERE e = ? AND a = ? AND v = ? AND ord = ?",
                (e, a, v, ord_key),
            ).fetchone() is not None:
                stored_exact = False
                break
    if (existing_tx is None and touches_signer_rev and origin_signer
            and not stored_exact):
        _refuse(conn, None, None, "non_exact_privileged", f"{actor}@{seq}")
        return IngestResult(tx=0, applied=0, dupes=0,
                            refused=max(refused, len(items) or 1))

    if existing_tx is not None:
        tx_id = existing_tx
    else:
        tx_signer = origin_signer if stored_exact else None
        tx_sig = origin_sig if stored_exact else None
        tx_id = conn.execute(
            "INSERT INTO tx (op, agent, wrapper, note, hlc, origin_actor, origin_seq,"
            " origin_signer, origin_sig)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (op, actor, INGEST_WRAPPER, note, hlc, actor, seq,
             tx_signer, tx_sig),
        ).lastrowid
    for e, a, v, added in to_insert:
        conn.execute(
            "INSERT OR IGNORE INTO entity (id, created_tx) VALUES (?, ?)",
            (e, tx_id),
        )
        cur = conn.execute(
            "INSERT OR IGNORE INTO datom (e, a, v, tx, added, ord)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (e, a, v, tx_id, 1 if added else 0, ord_key),
        )
        if cur.rowcount:
            applied += 1
        else:
            dupes += 1
    return IngestResult(tx=tx_id, applied=applied, dupes=dupes, refused=refused)


def floor_tx(conn: sqlite3.Connection) -> int:
    """The compaction floor: tx ids at or below it are no longer served.

    Honest v1 contract: agents-store v1 is bounded-full-history — NO
    producer in the current suite ever advances floor_tx, so in practice
    it stays 0 and ops_since serves the complete log. A nonzero floor
    cannot be solved by resetting the peer cursor to 0 (that cursor is
    exactly what raises ResyncRequired); closing the gap requires the
    future snapshot protocol, which is why cursor-reset remains the
    documented-but-insufficient escape hatch rather than a solution."""
    row = conn.execute(
        "SELECT value FROM meta WHERE key = 'floor_tx'").fetchone()
    return int(row[0]) if row else 0


def ops_since(
    conn: sqlite3.Connection,
    since_tx: int,
    *,
    limit: int = 1000,
    origin_only: bool = False,
    local_origins: tuple = (),
) -> list[dict]:
    """Local log tail for the distributor: every tx > since_tx with its
    datoms and the origin identity the receiver should dedupe on.

    A locally-minted tx is identified as (None, id) — the sender fills in
    its own node id on the wire. An ingested tx keeps its remote origin so
    re-broadcast dedupes at the fact's true origin.

    origin_only=True returns only locally-minted ops (spoke -> hub: never
    echo foreign ops back to the hub that delivered them). Locally-
    originated ops may still carry an origin identity — e.g. ingest-based
    projections stamp `proj:<session>`; pass their prefixes in
    local_origins so they count as local for the echo filter.

    Never-syncable datoms are filtered out at the source (attr.syncable
    plus the case-insensitive NEVER_SYNC_PREFIXES); a tx left with zero
    shippable datoms emits no envelope at all — except op='scrub', whose
    empty datom list IS the tombstone being propagated. A scrub envelope
    targeting an attr is likewise dropped when that attr is empty or
    non-syncable here: a scrubbed local-only attr must not cross the wire
    either. The SQL cursor pages past filtered txs until `limit` envelopes
    collect or the log ends, so a long run of local-only txs can never
    starve a bounded pull. since_tx below the compaction floor raises
    ResyncRequired — caller must snapshot.
    """
    if isinstance(local_origins, (str, bytes)):
        raise TypeError(
            "ops_since: local_origins must be a non-string sequence of prefixes")
    fl = floor_tx(conn)
    if since_tx < fl:
        raise ResyncRequired(
            f"cursor {since_tx} behind floor_tx {fl}",
            cursor=since_tx, floor=fl)
    where = "id > ?"
    params: list = []
    if origin_only:
        # Prefix match via substr() with bound parameters: no SQL string
        # interpolation and no LIKE wildcard semantics (`%`/`_` in a
        # prefix are literal characters).
        local = "origin_actor IS NULL"
        for prefix in local_origins:
            prefix = str(prefix)
            if not prefix:
                continue
            local += " OR substr(origin_actor, 1, ?) = ?"
            params.extend([len(prefix), prefix])
        where += f" AND ({local})"
    sql = (
        "SELECT id, agent, wrapper, op, note, hlc, origin_actor, origin_seq, ts,"
        " origin_signer, origin_sig"
        f" FROM tx WHERE {where} ORDER BY id LIMIT ?")
    known = {r[0] for r in conn.execute("SELECT name FROM attr")}
    out = []
    after = since_tx
    while len(out) < limit:
        rows = conn.execute(sql, [after, *params, limit]).fetchall()
        if not rows:
            break
        after = rows[-1][0]
        for tx_id, agent, wrapper, op, note, hlc, oa, osq, ts, osigner, osig in rows:
            if wrapper == SNAPSHOT_WRAPPER:
                continue  # snapshot install state is not an origin op; the signed snapshot lane carries it
            datoms = [
                (e, a, v, ad) for e, a, v, ad in conn.execute(
                    "SELECT d.e, d.a, d.v, d.added FROM datom d"
                    " JOIN attr t ON t.name = d.a"
                    " WHERE d.tx = ? AND t.syncable = 1 ORDER BY d.rowid",
                    (tx_id,)).fetchall()
                if not a.lower().startswith(NEVER_SYNC_PREFIXES + RETIRED_ATTR_PREFIXES)
            ]
            if op == "scrub":
                attr_target = _scrub_attr_target((note or "").strip())
                if (attr_target is not None
                        and not _syncable(conn, attr_target[0], known)):
                    continue  # attr-scrub of a non-syncable/empty attr stays local
            elif not datoms:
                continue  # nothing shippable left — no empty envelopes
            out.append({
                "tx": tx_id,
                "origin_actor": oa,
                "origin_seq": osq if oa is not None else tx_id,
                "hlc": hlc or "",
                "agent": agent,
                "op": op,
                "note": note,
                "ts": ts,
                "origin_signer": osigner,
                "origin_sig": osig,
                "datoms": [{"e": e, "a": a, "v": v, "added": bool(ad)} for e, a, v, ad in datoms],
            })
            if len(out) >= limit:
                break
        if len(rows) < limit:
            break
    return out


def cursor(conn: sqlite3.Connection) -> int:
    """Largest local tx id — the resume marker a peer sends back as since."""
    row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM tx").fetchone()
    return row[0]
