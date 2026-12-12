---
type: belief
id: frag-scrub-purge-set-equals-gate-set
provenance: 2026-12-12 — agents-board #271 D1: attr scrubs had no persistent tombstone and purge deletes were ord-unbounded; delivery order decided whether scrubbed values resurrected or legitimate post-cutoff writes were physically deleted
ts: 2026-12-12
---

A scrub converges only when the physical purge deletes exactly the set
the tombstone gates at ingest: rows with `ord <= cutoff`. Every delivery
order — write-then-scrub, scrub-then-write, redelivery after schema
catch-up — must converge to the same state on every peer. Three
consequences are load-bearing:

- Tombstones are persistent and per-scope. Entity scrubs write
  `scrubbed(e,T)`; attr and value-scoped scrubs write
  `scrubbed_attr(a,vhash,T)`. A scrub event without a durable tombstone
  is a local accident, not a distributed fact — it cannot gate late
  arrivals and redelivery can never repair it.
- The purge is ord-bounded (`AND ord <= T`). A post-cutoff write is
  legitimate new data everywhere: it survives the purge where
  pre-applied and is admitted where it arrives late. An unbounded delete
  makes the peer that applied early lose data the origin kept.
- Zero local matches still emit the scrub event. Absence of local rows
  is not absence of the data fleet-wide; the tombstone must reach peers
  that do carry it.

Value-scoped fingerprinting must be deterministic across peers
(unsalted truncated sha256): every peer computes the same fingerprint
for the same wire value, or replay diverges. The fingerprint is
plaintext avoidance, not cryptographic erasure — purge and gate must
both match on the fingerprint, never one on plaintext and one on hash,
or a collision splits the fleet.
