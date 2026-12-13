# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Keyed value-scoped scrub tombstones (klanker#316): `scrub_datoms(..., scrub_key=..., key_gen=n)` scrubs a leaked value under a fleet-held HMAC key. The fingerprint is HMAC-SHA256[:32 hex] over the NUL-separated `attr\x00value` pair (byte-for-byte the future agents-oplog-spec contract — cross-attr domain-separated, key-sensitive), wire notes ship as `attr-hmac:v<gen>:<attr>:<hex32>` and tombstones store as `hmac:v<gen>:<mac>` in the existing `scrubbed_attr.vhash` column — zero schema migration, coexisting with legacy unkeyed and whole-attr rows. Unlike the legacy unkeyed `sha256[:12]` fingerprint, a keyed mac is not dictionary-confirmable, so scrubbing low-entropy values no longer leaves a plaintext oracle in the log. `ingest(..., scrub_keys=...)` accepts a `{gen: bytes}` mapping or callable: keyed scrub events replay the purge under the resolved generation, keyed tombstones gate late pre-cutoff arrivals, and legacy `attr-hash:` behavior is unchanged.
- Fail-closed `missing_scrub_key` refusals: a keyed scrub event whose generation is not in the vault purges nothing, writes no tombstone and no tx row (dedupe untouched — redelivery heals once the key arrives); a late pre-cutoff datom gated by a keyed tombstone it cannot evaluate refuses loudly instead of silently resurrecting redacted content. Malformed `attr-hmac:` notes refuse as `bad_scrub` and are never misparsed as entity ids.
- `ResyncRequired` now carries structured `.cursor`/`.floor` attributes (klanker#326), backwards-compatible with the 1-arg form; `floor_tx` documents the honest v1 bounded-full-history contract (no producer advances the floor; a nonzero floor requires the future snapshot protocol — resetting a peer cursor to 0 cannot close the gap).
- D3 op-frame signing substrate (adopting `agents-oplog-spec`, new dependency `agents-oplog-spec>=0.1.0,<1`): schema v9 adds nullable `origin_signer`/`origin_sig` columns to `tx` (`_migrate_v9` purely additive — existing databases upgrade in place, legacy rows read `None`). `ingest(...)` accepts optional `origin_signer`/`origin_sig` and persists them on both datom and scrub txs; `ops_since` re-emits them per op, so a hub re-broadcast carries the original author's signature end-to-end instead of stripping or re-signing it.
- `record_auth_refusal(conn, actor, seq, reason, detail="")`: writes one auditable `refusal` row for a signature/authorization rejection WITHOUT touching the `tx` table or the `(origin_actor, origin_seq)` dedupe index — transport-level rejection is not store content, so a correctly signed redelivery of the same op still applies.

### Changed
- `hlc.py` is now a thin adoption layer over `agents_oplog_spec.hlc` — one canonical HLC implementation across the suite, same exported symbols and behavior (`Hlc`, `MAX_DRIFT_MS`, `is_hlc`, `normalize_node_id`, `HLC_GLOB`).

### Security
- `ingest(..., allow_scrub=False)` capability gate (agents-board #325): `op='scrub'` physically deletes datom rows on every peer it lands on, and ingest deliberately does not re-check grants — so callers that ingest REMOTE ops can now refuse scrubs whose origin authority they cannot vouch for. A refused scrub writes a loud `scrub_capability` refusal audit row, purges nothing, writes no tombstone, and leaves the dedupe index untouched so a later authorized redelivery of the same origin still applies. The default (`True`) keeps direct operator tooling and projector ingest unchanged; the gate is opt-in for remote ingest paths (klanker's ws hub passes it for non-owner-fleet senders).

### Added
- `connect(path, check_same_thread=False)` for owners that serialize one connection across threads themselves.
- `ops_since(..., local_origins=(prefix, ...))`: ingest-based local projections/imports whose `origin_actor` starts with a listed prefix count as locally minted for the `origin_only` echo filter. Prefix match is parameterized (`substr(origin_actor, 1, ?) = ?`), so quotes and `%`/`_` are literal.
- Schema v8: persistent attr-scrub tombstones (`scrubbed_attr`). `scrub_datoms` always emits its scrub tx (a zero-match scrub now propagates), the tombstone merges cutoffs by max on conflict, and ingest drops late pre-cutoff datoms matching a whole-attr or value-scoped tombstone as dupes — scrub-then-write can no longer resurrect redacted values. Attr scrubs also null refusal payloads holding the scrubbed plaintext (fingerprint-matched for value-scoped replays). `scrub_datoms` accepts an optional `ord_key` pin mirroring `scrub_entity`.

### Fixed
- Refused-op redelivery no longer blackholes datoms (agents-board #271 D2): a known (origin_actor, origin_seq) is reprocessed against the current attr registry instead of reporting dupes for never-applied datoms. Datoms once refused as unknown_attr apply late after schema catch-up under the same origin tx, still-refused datoms report refused again so the ack stays withheld, and refusal audit rows dedupe exact-match instead of piling up per retry. Scrub redelivery still dedupes without reprocessing — a tombstone is final.
- Scrub purges are ord-bounded (`AND ord <= cutoff`): the physical delete now covers exactly the set the tombstone gates at ingest, so a post-cutoff concurrent write already applied is no longer destroyed by a replayed scrub — write-then-scrub and scrub-then-write converge to the same state on every peer. A malformed `attr-hash` scrub note with an empty fingerprint is refused instead of widening into a whole-attr tombstone.

### Changed
- Lower `requires-python` floor to `>=3.10`; no 3.11-only syntax in `src/` (the floor had blocked editable installs in the 3.10 MCP environment).
- Acceptance tests skip cleanly when `radicale` is not installed (Windows dev hosts); EOL pin handling fixed.
- CI triggers now match suite policy: `pull_request` to `main` + `workflow_dispatch` only.
- Added `publish.yml` (PyPI trusted publishing) and `notify-feature.yml` workflows, `.mailmap`, and this changelog.
- Packaging aligned with the suite for the first PyPI release: `__version__` from distribution metadata, project URLs, classifiers, README install section.
- `acceptance` extra pins `agents-calendar>=0.2.0` from PyPI instead of a git commit URL (PyPI rejects direct URL dependencies).
- ical wrapper accepts the time forms agents-calendar and other CalDAV clients write: `TZID=<IANA zone>` wall times, floating times (resolved in `AGENTS_STORE_TIMEZONE`, then `TZ`, then the host zone, then UTC) and all-day `VALUE=DATE`, plus `TZID` on a UTC value. Canonical `when`/`end` stay UTC instants; the client's form is kept in `ical:tz` and VTIMEZONE blocks in `ical:vtimezone`, so the projection renders the same form back. Unknown TZIDs, wall times the zone skips (DST gap) and mixed DATE/DATE-TIME values still refuse with `tz_unsupported`. The Radicale surfaces may write both new attrs.

### Fixed
- `connect()` crashed on pre-v6 databases whose `datom` table carried repeated `(e,a,v)` history: the v6 `ord` backfill now runs inside one migration transaction, before schema DDL, grouped by `(e,a,v,tx)` so `ux_datom_eav_ord` cannot collide. All schema-version migrations run transactionally.
- `connect()` crashed on pre-v2 databases (`OperationalError: no such column: hlc`): the v2 lineage rebuild now reads the six-column `tx` shape and adds `hlc`/`origin_actor`/`origin_seq` when absent.
- `transact()` and `ingest()` are atomic (`BEGIN IMMEDIATE`/commit/rollback): a mid-write exception leaves no half-applied op. `transact` collapses encoded duplicates per tx (retract wins on a shared `(e,a,v)`; the last card-one value wins) and refuses to write into a scrubbed entity.
- Ingest rejects malformed HLC strings and unknown `op` values, refuses non-syncable/never-syncable attrs instead of recording raw datoms, dedupes local self-echo before minting phantom tx rows, dedupes `(origin_actor, origin_seq)` before scrub side effects, and ignores empty scrub target notes. `scrub` ops propagate physically: the peer writes a tombstone (`max` of any existing cutoff), deletes the entity's datoms/lineage/provenance/refusal payloads, and the tombstone replicates on to block stale resends.
- `scrub()`/`scrub_datoms()` mint an HLC cutoff when none is given, take the max of an existing tombstone cutoff, and re-create the append-only triggers inside the same transaction.
- The HLC parser rejects malformed values, node ids normalize into the hlc alphabet (`did:key:...` hashes to a deterministic `k_<sha256[:16]>` part rather than being rejected), the clock bounds remote drift at 60 s past local wall time, the counter wraps past 99,999 by advancing the millisecond, and `Store` re-seeds its clock from `MAX(tx.hlc)` before each local tick.
- `view(e, tx=…)` orders on `ord` (the global HLC key) with card-one argmax, matching `v_current`; `ops_since` and ingest filter the never-sync prefixes case-insensitively and never emit empty non-scrub envelopes; `local_origins` rejects a bare string.
- `lineage` tx rows carry a real HLC, `merge` records conflict references without writing divergent same-`ord` card-one datoms, and `view()` picks the max-`v` winner for a same-`ord` card-one tie (same rule ingest applies).
