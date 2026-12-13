"""D1 scrub convergence: attr tombstones, ord-bounded purges, zero-match
propagation.

The purge must delete exactly the set the tombstone gates at ingest —
datoms with ord <= the scrub cutoff — so reordering, redelivery and
offline writes cannot resurrect scrubbed content, and post-cutoff
concurrent writes survive the scrub on every peer.

Deterministic ordering: datoms are ingested with pinned hlc keys and
scrubs pin ord_key, so nothing here depends on wall-clock ms timing.

  PRE  = ord below the scrub cutoff   (concurrent pre-scrub write)
  CUT  = the scrub cutoff
  POST = ord above the scrub cutoff   (post-scrub write)
"""
import hashlib
import unittest

from agents_store import Change, connect
from agents_store.db import SCHEMA_VERSION
from agents_store.ingest import cursor, ingest, ops_since
from agents_store.scrub import scrub_datoms, scrub_entity
from agents_store.store import Store

from tests.unit.test_distributed import deliver, make_node

PRE = "0000000000050.00000.nodeB"
PRE2 = "0000000000060.00000.nodeB"
CUT = "0000000000100.00000.nodeA"
CUT2 = "0000000000200.00000.nodeA"
POST = "0000000000300.00000.nodeB"


def _vhash(v):
    return hashlib.sha256(v.encode("utf-8")).hexdigest()[:12]


def _datom_count(conn, e=None, a=None):
    sql, params = "SELECT COUNT(*) FROM datom WHERE 1=1", []
    if e is not None:
        sql += " AND e = ?"
        params.append(e)
    if a is not None:
        sql += " AND a = ?"
        params.append(a)
    return conn.execute(sql, params).fetchone()[0]


def _attr_tomb(conn, a, vhash=""):
    row = conn.execute(
        "SELECT hlc FROM scrubbed_attr WHERE a = ? AND vhash = ?",
        (a, vhash)).fetchone()
    return row[0] if row else None


class TestAttrConvergesAbsentBothOrders(unittest.TestCase):
    def setUp(self):
        self.ca, self.sa = make_node("nodeA")
        self.cb, self.sb = make_node("nodeB")

    def test_attr_write_then_scrub_converges_absent(self):
        # write propagates first, scrub catches up: both peers end absent
        e = self.sa.transact([Change(e=None, a="status", v="open")],
                             wrapper="test").entity
        deliver(self.ca, self.cb, "nodeA")
        self.assertEqual(Store(self.cb).view(e), {"status": "open"})
        n = scrub_datoms(self.ca, a="status")
        self.assertEqual(n, 1)
        deliver(self.ca, self.cb, "nodeA")
        for conn in (self.ca, self.cb):
            self.assertEqual(_datom_count(conn, a="status"), 0)
            self.assertNotIn("status", Store(conn).view(e))
            # same tombstone on both peers
            self.assertIsNotNone(_attr_tomb(conn, "status"))
        self.assertEqual(_attr_tomb(self.ca, "status"),
                         _attr_tomb(self.cb, "status"))

    def test_attr_scrub_then_write_converges_absent(self):
        # the write exists on B (ord PRE) while A scrubs unaware at CUT;
        # after both directions sync, neither peer may carry the datom
        ingest(self.cb, "nodeB", 1, PRE, [("e1", "status", "open", True)])
        self.assertEqual(_datom_count(self.cb, a="status"), 1)
        n = scrub_datoms(self.ca, a="status", ord_key=CUT)
        self.assertEqual(n, 0)  # zero local match: A never saw the write
        deliver(self.ca, self.cb, "nodeA")  # scrub event -> B replays purge
        deliver(self.cb, self.ca, "nodeB")  # B's write op -> dropped at A
        for conn in (self.ca, self.cb):
            self.assertEqual(_datom_count(conn, a="status"), 0)
            self.assertNotIn("status", Store(conn).view("e1"))

    def test_entity_write_then_scrub_converges_absent(self):
        e = self.sa.transact([Change(e=None, a="title", v="x")],
                             wrapper="test").entity
        deliver(self.ca, self.cb, "nodeA")
        scrub_entity(self.ca, e)
        deliver(self.ca, self.cb, "nodeA")
        for conn in (self.ca, self.cb):
            self.assertEqual(_datom_count(conn, e=e), 0)
            self.assertFalse(Store(conn).exists(e))

    def test_entity_scrub_then_write_converges_absent(self):
        # B writes e1 unaware of the scrub; both directions must converge
        ingest(self.cb, "nodeB", 1, PRE, [("e1", "title", "x", True)])
        scrub_entity(self.ca, "e1", ord_key=CUT)
        deliver(self.ca, self.cb, "nodeA")
        deliver(self.cb, self.ca, "nodeB")
        for conn in (self.ca, self.cb):
            self.assertEqual(_datom_count(conn, e="e1"), 0)
            self.assertNotIn("title", Store(conn).view("e1"))


class TestZeroMatchAttrScrubPropagates(unittest.TestCase):
    def setUp(self):
        self.ca, self.sa = make_node("nodeA")
        self.cb, self.sb = make_node("nodeB")

    def test_zero_match_emits_tx_and_envelope(self):
        n = scrub_datoms(self.ca, a="status", ord_key=CUT)
        self.assertEqual(n, 0)
        rows = self.ca.execute(
            "SELECT note, hlc FROM tx WHERE op = 'scrub'").fetchall()
        self.assertEqual(rows, [("attr:status", CUT)])
        envs = [op for op in ops_since(self.ca, 0) if op["op"] == "scrub"]
        self.assertEqual(len(envs), 1)
        self.assertEqual(envs[0]["note"], "attr:status")
        # and the local tombstone exists even though nothing matched
        self.assertEqual(_attr_tomb(self.ca, "status"), CUT)

    def test_peer_tombstones_and_drops_late_low_ord_datom(self):
        scrub_datoms(self.ca, a="status", ord_key=CUT)
        op = [o for o in ops_since(self.ca, 0) if o["op"] == "scrub"][0]
        r = ingest(self.cb, op["origin_actor"] or "nodeA", op["origin_seq"],
                   op["hlc"], [], op="scrub", note=op["note"])
        self.assertEqual(r.applied, 0)  # nothing to delete on B either
        self.assertEqual(_attr_tomb(self.cb, "status"), CUT)
        # a late-arriving pre-cutoff datom is dropped, counted as a dupe
        r2 = ingest(self.cb, "nodeB", 9, PRE, [("e1", "status", "zombie", True)])
        self.assertEqual((r2.applied, r2.dupes), (0, 1))
        self.assertEqual(_datom_count(self.cb, a="status"), 0)

    def test_zero_match_value_scrub_propagates_without_plaintext(self):
        secret = "zero-match-secret"
        n = scrub_datoms(self.ca, a="status", v=secret, ord_key=CUT)
        self.assertEqual(n, 0)
        self.assertEqual(_attr_tomb(self.ca, "status", _vhash(secret)), CUT)
        envs = [op for op in ops_since(self.ca, 0) if op["op"] == "scrub"]
        self.assertEqual(len(envs), 1)
        self.assertNotIn(secret, str(envs[0]["note"]))


class TestRedeliveryCannotResurrect(unittest.TestCase):
    def setUp(self):
        self.ca, self.sa = make_node("nodeA")
        self.cb, self.sb = make_node("nodeB")

    def test_attr_reorigined_redelivery_dropped(self):
        # scrub lands first; the same fact re-broadcast under a fresh
        # (actor, seq) — e.g. a hub re-origin — must still be dropped
        ingest(self.cb, "nodeB", 1, PRE, [("e1", "status", "open", True)])
        scrub_datoms(self.ca, a="status", ord_key=CUT)
        deliver(self.ca, self.cb, "nodeA")
        self.assertEqual(_datom_count(self.cb, a="status"), 0)
        r = ingest(self.cb, "hubX", 1, PRE, [("e1", "status", "open", True)])
        self.assertEqual((r.applied, r.dupes), (0, 1))
        self.assertEqual(_datom_count(self.cb, a="status"), 0)

    def test_attr_out_of_order_delivery_to_fresh_peer(self):
        # peer C receives the scrub BEFORE the write it kills: the write
        # op ships from B, which never saw the scrub (delivery may lag),
        # so the scrubbed node correctly has no copy of it to re-send
        cc, sc = make_node("nodeC")
        ingest(self.cb, "nodeB", 1, PRE, [("e1", "status", "open", True)])
        write_op = ops_since(self.cb, 0)[0]
        scrub_datoms(self.ca, a="status", ord_key=CUT)
        scrub_op = [o for o in ops_since(self.ca, 0) if o["op"] == "scrub"][0]
        for op, src in ((scrub_op, "nodeA"), (write_op, "nodeB")):  # reversed
            ingest(cc, op["origin_actor"] or src, op["origin_seq"],
                   op["hlc"],
                   [(d["e"], d["a"], d["v"], d["added"]) for d in op["datoms"]],
                   op=op["op"], note=op["note"])
        self.assertEqual(_datom_count(cc, a="status"), 0)
        self.assertNotIn("status", Store(cc).view("e1"))

    def test_entity_redelivery_after_scrub_no_resurrection(self):
        ingest(self.cb, "nodeB", 1, PRE, [("e1", "title", "x", True)])
        scrub_entity(self.ca, "e1", ord_key=CUT)
        deliver(self.ca, self.cb, "nodeA")
        self.assertEqual(_datom_count(self.cb, e="e1"), 0)
        # re-origined redelivery of the pre-scrub fact: dedupe-by-origin
        # cannot fire (fresh origin), the tombstone must
        r = ingest(self.cb, "hubX", 1, PRE, [("e1", "title", "x", True)])
        self.assertEqual((r.applied, r.dupes), (0, 1))
        self.assertEqual(_datom_count(self.cb, e="e1"), 0)


class TestPostCutoffWritesSurvive(unittest.TestCase):
    def setUp(self):
        self.ca, self.sa = make_node("nodeA")
        self.cb, self.sb = make_node("nodeB")

    def test_entity_post_cutoff_datom_survives_scrub_replay(self):
        # B applied a post-cutoff write BEFORE the scrub event arrived:
        # the replayed purge must not physically delete it — the tombstone
        # only ever gated ord <= T, so the delete may not either
        ingest(self.cb, "nodeB", 1, POST, [("e1", "title", "after", True)])
        r = ingest(self.cb, "nodeA", 5, CUT, [], op="scrub", note="e1")
        self.assertEqual(r.applied, 0)  # nothing pre-cutoff existed
        self.assertEqual(Store(self.cb).view("e1"), {"title": "after"})
        self.assertTrue(Store(self.cb).exists("e1"))
        self.assertEqual(_datom_count(self.cb, e="e1"), 1)
        # convergent with the scrubbing node: the same post-cutoff datom
        # is admitted there too (ord > tombstone)
        r2 = ingest(self.ca, "nodeB", 1, POST, [("e1", "title", "after", True)])
        self.assertEqual(r2.applied, 1)
        self.assertEqual(Store(self.ca).view("e1"), {"title": "after"})

    def test_entity_pre_cutoff_datom_purged_post_cutoff_survives(self):
        # one entity with datoms on both sides of the cutoff: only the
        # pre-cutoff rows are physically removed
        ingest(self.cb, "nodeB", 1, PRE, [("e1", "title", "before", True)])
        ingest(self.cb, "nodeB", 2, POST, [("e1", "body", "after", True)])
        ingest(self.cb, "nodeA", 5, CUT, [], op="scrub", note="e1")
        self.assertEqual(_datom_count(self.cb, e="e1"), 1)
        self.assertEqual(Store(self.cb).view("e1"), {"body": "after"})

    def test_attr_post_cutoff_write_admitted_everywhere(self):
        scrub_datoms(self.ca, a="status", ord_key=CUT)
        deliver(self.ca, self.cb, "nodeA")
        # a post-cutoff write for the same attr is legitimate new data:
        # admitted at the tombstoned peer and propagated to the other
        r = ingest(self.ca, "nodeB", 7, POST, [("e1", "status", "reopened", True)])
        self.assertEqual(r.applied, 1)
        deliver(self.ca, self.cb, "nodeA")
        r2 = ingest(self.cb, "nodeB", 7, POST, [("e1", "status", "reopened", True)])
        self.assertEqual((r2.applied, r2.dupes), (0, 1))  # origin dedupe
        for conn in (self.ca, self.cb):
            self.assertEqual(Store(conn).view("e1"), {"status": "reopened"})

    def test_transact_after_attr_scrub_writes_live_data(self):
        # a scrub is not a permanent ban: local re-writes mint ord keys
        # above the cutoff, land normally and propagate to replayed peers
        e = self.sa.transact([Change(e=None, a="status", v="leak")],
                             wrapper="test").entity
        deliver(self.ca, self.cb, "nodeA")
        scrub_datoms(self.ca, a="status")
        deliver(self.ca, self.cb, "nodeA")
        self.assertNotIn("status", Store(self.cb).view(e))
        self.sa.transact([Change(e=e, a="status", v="reopened")], wrapper="test")
        deliver(self.ca, self.cb, "nodeA")
        for conn in (self.ca, self.cb):
            self.assertEqual(Store(conn).view(e)["status"], "reopened")

    def test_legacy_plaintext_spec_event_replays_hash_consistently(self):
        # defensive parse path: a pre-tombstone-era 'attr:a=v' wire note
        # writes the same value-scoped tombstone a hash-form note would
        ingest(self.cb, "nodeB", 1, PRE, [("e1", "md:path", "secret.md", True)])
        r = ingest(self.cb, "nodeA", 5, CUT, [], op="scrub",
                   note="attr:md:path=secret.md")
        self.assertEqual(r.applied, 1)
        self.assertEqual(_attr_tomb(self.cb, "md:path", _vhash("secret.md")), CUT)
        self.assertIsNone(_attr_tomb(self.cb, "md:path"))
        r2 = ingest(self.cb, "hubX", 1, PRE, [("e1", "md:path", "secret.md", True)])
        self.assertEqual((r2.applied, r2.dupes), (0, 1))

    def test_repeat_attr_scrub_stricter_cutoff_purges_remainder(self):
        scrub_datoms(self.ca, a="status", ord_key=CUT)
        # post-first-scrub write survives the first tombstone...
        r = ingest(self.ca, "nodeB", 7, "0000000000150.00000.nodeB",
                   [("e1", "status", "mid", True)])
        self.assertEqual(r.applied, 1)
        # ...until a stricter scrub covers it
        n = scrub_datoms(self.ca, a="status", ord_key=CUT2)
        self.assertEqual(n, 1)
        self.assertEqual(_attr_tomb(self.ca, "status"), CUT2)
        r2 = ingest(self.ca, "hubX", 3, "0000000000150.00000.nodeB",
                    [("e1", "status", "mid", True)])
        self.assertEqual((r2.applied, r2.dupes), (0, 1))


class TestValueScopedTombstones(unittest.TestCase):
    def setUp(self):
        self.ca, self.sa = make_node("nodeA")
        self.cb, self.sb = make_node("nodeB")

    def test_value_scrub_gates_only_matching_value(self):
        scrub_datoms(self.ca, a="md:path", v="secret.md", ord_key=CUT)
        # same attr, other value, pre-cutoff: admitted
        r1 = ingest(self.ca, "nodeB", 1, PRE, [("e1", "md:path", "other.md", True)])
        self.assertEqual(r1.applied, 1)
        # same attr, scrubbed value, pre-cutoff: dropped
        r2 = ingest(self.ca, "nodeB", 2, PRE2, [("e1", "md:path", "secret.md", True)])
        self.assertEqual((r2.applied, r2.dupes), (0, 1))
        # scrubbed value but post-cutoff ord: admitted (new write)
        r3 = ingest(self.ca, "nodeB", 3, POST, [("e1", "md:path", "secret.md", True)])
        self.assertEqual(r3.applied, 1)

    def test_value_scrub_tombstone_replays_on_peer(self):
        # peer replays a value-scoped scrub event: tombstone written with
        # the sha256[:12] fingerprint — plaintext never in the note
        ingest(self.cb, "nodeB", 1, PRE,
               [("e1", "md:path", "secret.md", True),
                ("e1", "md:path", "other.md", True)])
        note = f"attr-hash:md:path:{_vhash('secret.md')}"
        r = ingest(self.cb, "nodeA", 5, CUT, [], op="scrub", note=note)
        self.assertEqual(r.applied, 1)
        self.assertEqual(_attr_tomb(self.cb, "md:path", _vhash("secret.md")), CUT)
        self.assertIsNone(_attr_tomb(self.cb, "md:path"))  # no whole-attr row
        remaining = {row[0] for row in self.cb.execute(
            "SELECT v FROM v_current WHERE e = 'e1' AND a = 'md:path'")}
        self.assertEqual(remaining, {"other.md"})
        # late low-ord redelivery of the scrubbed value drops at the peer
        r2 = ingest(self.cb, "hubX", 1, PRE, [("e1", "md:path", "secret.md", True)])
        self.assertEqual((r2.applied, r2.dupes), (0, 1))

    def test_whole_attr_tombstone_does_not_gate_other_attrs(self):
        scrub_datoms(self.ca, a="status", ord_key=CUT)
        r = ingest(self.ca, "nodeB", 1, PRE,
                   [("e1", "title", "kept", True), ("e1", "status", "gone", True)])
        self.assertEqual(r.applied, 1)
        self.assertEqual(r.dupes, 1)
        self.assertEqual(Store(self.ca).view("e1"), {"title": "kept"})


class TestAttrTombstoneMerge(unittest.TestCase):
    def setUp(self):
        self.ca, self.sa = make_node("nodeA")

    def test_out_of_order_events_keep_max_cutoff(self):
        note = "attr:status"
        ingest(self.ca, "nodeA", 5, CUT2, [], op="scrub", note=note)
        ingest(self.ca, "nodeA", 6, CUT, [], op="scrub", note=note)
        self.assertEqual(_attr_tomb(self.ca, "status"), CUT2)
        # a datom between the two cutoffs stays gated by the stricter one
        r = ingest(self.ca, "nodeB", 1, "0000000000150.00000.nodeB",
                   [("e1", "status", "mid", True)])
        self.assertEqual((r.applied, r.dupes), (0, 1))

    def test_weaker_then_stricter_advances(self):
        note = "attr:status"
        ingest(self.ca, "nodeA", 5, CUT, [], op="scrub", note=note)
        ingest(self.ca, "nodeA", 6, CUT2, [], op="scrub", note=note)
        self.assertEqual(_attr_tomb(self.ca, "status"), CUT2)


class TestRefusalPayloadRedaction(unittest.TestCase):
    def setUp(self):
        self.ca, self.sa = make_node("nodeA")

    def _payloads(self, attr):
        return [row[0] for row in self.ca.execute(
            "SELECT payload FROM refusal WHERE attr = ? ORDER BY id", (attr,))]

    def test_value_scrub_nulls_exact_payloads_only(self):
        self.ca.execute(
            "INSERT INTO refusal (wrapper, entity, attr, reason, payload)"
            " VALUES ('sync', 'e1', 'md:path', 'bad_value', 'secret.md')")
        self.ca.execute(
            "INSERT INTO refusal (wrapper, entity, attr, reason, payload)"
            " VALUES ('sync', 'e2', 'md:path', 'bad_value', 'other.md')")
        scrub_datoms(self.ca, a="md:path", v="secret.md")
        self.assertEqual(self._payloads("md:path"), [None, "other.md"])

    def test_whole_attr_scrub_nulls_all_attr_payloads(self):
        self.ca.execute(
            "INSERT INTO refusal (wrapper, entity, attr, reason, payload)"
            " VALUES ('sync', 'e1', 'status', 'bad_value', 'pii-one')")
        self.ca.execute(
            "INSERT INTO refusal (wrapper, entity, attr, reason, payload)"
            " VALUES ('sync', 'e2', 'status', 'no_grant', 'pii-two')")
        self.ca.execute(
            "INSERT INTO refusal (wrapper, entity, attr, reason, payload)"
            " VALUES ('sync', 'e3', 'title', 'bad_value', 'unrelated')")
        scrub_datoms(self.ca, a="status")
        self.assertEqual(self._payloads("status"), [None, None])
        self.assertEqual(self._payloads("title"), ["unrelated"])

    def test_remote_replay_nulls_payloads_too(self):
        self.ca.execute(
            "INSERT INTO refusal (wrapper, entity, attr, reason, payload)"
            " VALUES ('sync', 'e1', 'md:path', 'bad_value', 'secret.md')")
        note = f"attr-hash:md:path:{_vhash('secret.md')}"
        # the peer must hold the value locally for the fingerprint match
        ingest(self.ca, "nodeB", 1, PRE, [("e1", "md:path", "secret.md", True)])
        ingest(self.ca, "nodeA", 5, CUT, [], op="scrub", note=note)
        self.assertEqual(self._payloads("md:path"), [None])

    def test_refusal_update_trigger_restored_after_attr_scrub(self):
        scrub_datoms(self.ca, a="status")
        with self.assertRaises(Exception):
            self.ca.execute(
                "UPDATE refusal SET payload = NULL")

    def test_hash_replay_nulls_payload_even_without_datom(self):
        # the plaintext lives ONLY in a refusal payload here (the write
        # was refused, never applied): fingerprint matching must reach it
        self.ca.execute(
            "INSERT INTO refusal (wrapper, entity, attr, reason, payload)"
            " VALUES ('sync', 'e1', 'md:path', 'bad_value', 'secret.md')")
        self.assertEqual(
            self.ca.execute("SELECT COUNT(*) FROM datom WHERE a = 'md:path'")
            .fetchone()[0], 0)
        note = f"attr-hash:md:path:{_vhash('secret.md')}"
        r = ingest(self.ca, "nodeA", 5, CUT, [], op="scrub", note=note)
        self.assertEqual(r.applied, 0)  # no datoms to delete
        self.assertEqual(self._payloads("md:path"), [None])

    def test_empty_fingerprint_scrub_refused(self):
        # 'attr-hash:a:' with an empty fingerprint is malformed — accepting
        # it would write a whole-attr (vhash='') tombstone while purging
        # nothing, breaking purge-set == gate-set convergence
        r = ingest(self.ca, "nodeA", 5, CUT, [], op="scrub",
                   note="attr-hash:status:")
        self.assertEqual(r.refused, 1)
        self.assertIn("bad_scrub", {row[0] for row in self.ca.execute(
            "SELECT reason FROM refusal WHERE wrapper = 'sync'")})
        self.assertIsNone(self.ca.execute(
            "SELECT 1 FROM scrubbed_attr").fetchone())


class TestMigrationV8(unittest.TestCase):
    def test_fresh_connect_has_scrubbed_attr_and_v8(self):
        conn = connect()
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table'"
            " AND name='scrubbed_attr'").fetchone()
        self.assertIsNotNone(row)
        self.assertIn("vhash", row[0])
        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)

    def test_scrubbed_attr_pk_allows_whole_and_value_rows(self):
        conn = connect()
        conn.execute(
            "INSERT INTO scrubbed_attr (a, vhash, hlc) VALUES ('status', '', ?)",
            (CUT,))
        conn.execute(
            "INSERT INTO scrubbed_attr (a, vhash, hlc) VALUES ('status', 'abc123', ?)",
            (CUT,))
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM scrubbed_attr").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
