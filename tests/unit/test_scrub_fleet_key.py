"""#316 keyed fleet scrub tombstones + #326 ResyncRequired metadata."""
from __future__ import annotations

import unittest

from agents_store import connect
from agents_store.ingest import ResyncRequired, ingest, ops_since
from agents_store.scrub import _v_hmac, scrub_datoms

KEY1 = b"fleet-key-generation-one!!"  # 26 bytes
KEY2 = b"fleet-key-generation-two!!"
SECRET = "hunter2-supersecret"

H0 = "0000000010000.00000.nodeA"
H1 = "0000000011000.00000.nodeA"
H2 = "0000000012000.00000.nodeA"
H3 = "0000000013000.00000.nodeA"
H4 = "0000000014000.00000.nodeA"


def _seed(conn):
    conn.execute(
        "INSERT OR IGNORE INTO attr (name, value_type, cardinality, doc)"
        " VALUES ('api:token', 'text', 'one', '')")
    conn.execute(
        "INSERT OR IGNORE INTO attr (name, value_type, cardinality, doc)"
        " VALUES ('other:field', 'text', 'one', '')")


def _view(conn, e, a):
    rows = conn.execute(
        "SELECT v FROM v_current WHERE e = ? AND a = ?", (e, a)).fetchall()
    return [r[0] for r in rows]


def _datoms(conn):
    return conn.execute("SELECT e, a, v FROM datom").fetchall()


class TestKeyedScrubReplication(unittest.TestCase):
    def setUp(self):
        self.a = connect()
        self.b = connect()
        self.addCleanup(self.a.close)
        self.addCleanup(self.b.close)
        _seed(self.a)
        _seed(self.b)

    def _ship(self, src, dst, since=0, scrub_keys=None):
        """Simulate wire replication: pack ops_since and ingest on dst."""
        for op in ops_since(src, since):
            datoms = [(d["e"], d["a"], d["v"], d["added"]) for d in op["datoms"]]
            return ingest(dst, op["origin_actor"] or "nodeA", op["origin_seq"],
                          op["hlc"], datoms, op=op["op"], note=op["note"],
                          scrub_keys=scrub_keys)

    def test_keyed_scrub_replicates_purge_and_gates(self):
        ingest(self.a, "nodeA", 1, H0, [("e1", "api:token", SECRET, True)])
        self.assertEqual(_view(self.a, "e1", "api:token"), [SECRET])
        # replicate the write to B first
        ingest(self.b, "nodeA", 1, H0, [("e1", "api:token", SECRET, True)])
        # keyed scrub on A — cutoff pinned deterministically between the
        # pre-cutoff (H1) and post-cutoff (H2) synthetic write times
        n = scrub_datoms(self.a, a="api:token", v=SECRET,
                         scrub_key=KEY1, key_gen=1,
                         ord_key="0000000011500.00000.nodeA")
        self.assertEqual(n, 1)
        self.assertEqual(_view(self.a, "e1", "api:token"), [])
        # plaintext never in tx note or scrubbed_attr
        notes = [r[0] for r in self.a.execute(
            "SELECT note FROM tx WHERE op = 'scrub'")]
        self.assertTrue(all(SECRET not in (note or "") for note in notes))
        mac = _v_hmac("api:token", SECRET, KEY1)
        self.assertIn(f"attr-hmac:v1:api:token:{mac}", notes)
        rows = self.a.execute("SELECT vhash FROM scrubbed_attr").fetchall()
        self.assertIn((f"hmac:v1:{mac}",), rows)
        self.assertNotIn((SECRET,), rows)
        # replicate scrub event to B (with the fleet key): same purge
        scrub_ops = [o for o in ops_since(self.a, 0) if o["op"] == "scrub"]
        self.assertTrue(scrub_ops)
        sop = scrub_ops[-1]
        res = ingest(self.b, sop["origin_actor"] or "scrub", sop["origin_seq"],
                     sop["hlc"], [], op="scrub", note=sop["note"],
                     scrub_keys={1: KEY1})
        self.assertEqual(res.refused, 0)
        self.assertEqual(_view(self.b, "e1", "api:token"), [])
        # post-cutoff write survives on both stores
        ingest(self.a, "nodeA", 2, H2, [("e1", "api:token", "newtoken", True)])
        ingest(self.b, "nodeA", 2, H2, [("e1", "api:token", "newtoken", True)],
               scrub_keys={1: KEY1})
        self.assertEqual(_view(self.a, "e1", "api:token"), ["newtoken"])
        self.assertEqual(_view(self.b, "e1", "api:token"), ["newtoken"])
        # late PRE-cutoff arrival of the scrubbed value is gated on both
        res_a = ingest(self.a, "nodeC", 9, H1, [("e9", "api:token", SECRET, True)])
        res_b = ingest(self.b, "nodeC", 9, H1, [("e9", "api:token", SECRET, True)],
                       scrub_keys={1: KEY1})
        self.assertEqual(res_a.applied, 0)
        self.assertEqual(res_b.applied, 0)
        self.assertEqual(_view(self.a, "e9", "api:token"), [])
        self.assertEqual(_view(self.b, "e9", "api:token"), [])

    def test_indistinguishability(self):
        from agents_store.scrub import _v_hash
        keyed = _v_hmac("api:token", SECRET, KEY1)
        self.assertNotEqual(keyed, _v_hash(SECRET))
        self.assertNotEqual(keyed, _v_hmac("api:token", SECRET, KEY2))
        # cross-attr domain separation
        self.assertNotEqual(keyed, _v_hmac("other:field", SECRET, KEY1))
        self.assertEqual(len(keyed), 32)
        self.assertEqual(keyed, keyed.lower())

    def test_rotation_generations_coexist(self):
        # v1 scrub of the first leak
        scrub_datoms(self.a, a="api:token", v="leak-one",
                     scrub_key=KEY1, key_gen=1, ord_key=H2)
        # rotate: v2 scrub of the second leak under the new key
        scrub_datoms(self.a, a="api:token", v="leak-two",
                     scrub_key=KEY2, key_gen=2, ord_key=H3)
        keys = {1: KEY1, 2: KEY2}
        # scrub events replicate under their own generation FIRST — the
        # tombstones must exist on B before they can gate anything
        for sop in [o for o in ops_since(self.a, 0) if o["op"] == "scrub"]:
            res = ingest(self.b, sop["origin_actor"] or "scrub", sop["origin_seq"],
                         sop["hlc"], [], op="scrub", note=sop["note"],
                         scrub_keys=keys)
            self.assertEqual(res.refused, 0)
        # both historical tombstones gate their own generation's value
        r1 = ingest(self.b, "nodeC", 1, H1, [("e1", "api:token", "leak-one", True)],
                    scrub_keys=keys)
        self.assertEqual(r1.applied, 0)
        r2 = ingest(self.b, "nodeC", 2, H1, [("e2", "api:token", "leak-two", True)],
                    scrub_keys=keys)
        self.assertEqual(r2.applied, 0)
        # a non-scrubbed value still applies
        r3 = ingest(self.b, "nodeC", 3, H1, [("e3", "api:token", "fine", True)],
                    scrub_keys=keys)
        self.assertEqual(r3.applied, 1)

    def test_missing_key_on_scrub_ingest_refuses_and_heals(self):
        mac = _v_hmac("api:token", SECRET, KEY1)
        note = f"attr-hmac:v1:api:token:{mac}"
        ingest(self.b, "nodeA", 1, H0, [("e1", "api:token", SECRET, True)])
        res = ingest(self.b, "nodeB", 5, H2, [], op="scrub", note=note)
        self.assertEqual(res.refused, 1)
        self.assertEqual(res.tx, 0)
        rows = self.b.execute(
            "SELECT reason, payload FROM refusal WHERE reason = 'missing_scrub_key'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        # nothing purged, no tombstone, dedupe untouched
        self.assertEqual(_view(self.b, "e1", "api:token"), [SECRET])
        self.assertEqual(self.b.execute(
            "SELECT COUNT(*) FROM scrubbed_attr").fetchone()[0], 0)
        self.assertIsNone(self.b.execute(
            "SELECT 1 FROM tx WHERE origin_actor = 'nodeB' AND origin_seq = 5"
        ).fetchone())
        # redelivery once the key arrives heals cleanly
        res2 = ingest(self.b, "nodeB", 5, H2, [], op="scrub", note=note,
                      scrub_keys={1: KEY1})
        self.assertEqual(res2.refused, 0)
        self.assertGreater(res2.tx, 0)
        self.assertEqual(_view(self.b, "e1", "api:token"), [])

    def test_missing_key_on_late_datom_fails_closed(self):
        scrub_datoms(self.a, a="api:token", v=SECRET,
                     scrub_key=KEY1, key_gen=1, ord_key=H2)
        # replicate the scrub event to B WITH the key so the tombstone lands
        sop = [o for o in ops_since(self.a, 0) if o["op"] == "scrub"][-1]
        ingest(self.b, sop["origin_actor"] or "scrub", sop["origin_seq"],
               sop["hlc"], [], op="scrub", note=sop["note"], scrub_keys={1: KEY1})
        # now a pre-cutoff datom arrives on B but the key is NOT supplied:
        # cannot prove innocence -> loud refusal, never silent resurrection
        res = ingest(self.b, "nodeC", 7, H1, [("e7", "api:token", "anything", True)])
        self.assertEqual(res.applied, 0)
        self.assertEqual(res.refused, 1)
        rows = self.b.execute(
            "SELECT reason FROM refusal WHERE reason = 'missing_scrub_key'"
        ).fetchall()
        self.assertTrue(rows)
        # same datom WITH the key: non-scrubbed value applies fine
        res2 = ingest(self.b, "nodeC", 8, H1, [("e8", "api:token", "anything", True)],
                      scrub_keys={1: KEY1})
        self.assertEqual(res2.applied, 1)

    def test_legacy_attr_hash_still_works(self):
        from agents_store.scrub import _v_hash
        vh = _v_hash(SECRET)
        note = f"attr-hash:api:token:{vh}"
        ingest(self.b, "nodeA", 1, H0, [("e1", "api:token", SECRET, True)])
        res = ingest(self.b, "nodeB", 5, H2, [], op="scrub", note=note)
        self.assertEqual(res.refused, 0)
        self.assertEqual(_view(self.b, "e1", "api:token"), [])
        # late pre-cutoff arrival gated without any key
        res2 = ingest(self.b, "nodeC", 7, H1, [("e7", "api:token", SECRET, True)])
        self.assertEqual(res2.applied, 0)

    def test_malformed_attr_hmac_refused_as_bad_scrub(self):
        bad_notes = [
            "attr-hmac:bogus",                       # no v<gen> prefix at all —
            # must never fall through to an entity-scrub misparse
            "attr-hmac:v0:api:token:" + "a" * 32,   # gen must be >= 1
            "attr-hmac:vX:api:token:" + "a" * 32,   # non-int gen
            "attr-hmac:v1:api:token:short",          # bad hex length
            "attr-hmac:v1:api:token:" + "A" * 32,   # uppercase hex
            "attr-hmac:v1::" + "a" * 32,            # empty attr
        ]
        for i, note in enumerate(bad_notes, 1):
            res = ingest(self.b, "nodeB", 100 + i, H3, [], op="scrub", note=note)
            self.assertEqual(res.refused, 1, note)
            self.assertEqual(res.tx, 0, note)
        rows = self.b.execute(
            "SELECT COUNT(*) FROM refusal WHERE reason = 'bad_scrub'").fetchone()
        self.assertGreaterEqual(rows[0], len(bad_notes))
        # crucially: nothing was misparsed into an entity tombstone
        self.assertEqual(self.b.execute(
            "SELECT COUNT(*) FROM scrubbed").fetchone()[0], 0)

    def test_keyed_scrub_note_roundtrip_through_ops_since(self):
        scrub_datoms(self.a, a="api:token", v=SECRET, scrub_key=KEY1, key_gen=1)
        ops = [o for o in ops_since(self.a, 0) if o["op"] == "scrub"]
        self.assertTrue(ops)
        mac = _v_hmac("api:token", SECRET, KEY1)
        self.assertEqual(ops[-1]["note"], f"attr-hmac:v1:api:token:{mac}")

    def test_bad_key_material_rejected(self):
        with self.assertRaises(ValueError):
            scrub_datoms(self.a, a="api:token", v=SECRET, scrub_key=b"short")
        with self.assertRaises(ValueError):
            scrub_datoms(self.a, a="api:token", v=SECRET,
                         scrub_key=KEY1, key_gen=0)
        with self.assertRaises(ValueError):
            scrub_datoms(self.a, a="api:token", v=SECRET,
                         scrub_key=KEY1, key_gen=True)

    def test_lookup_scrub_key_shapes(self):
        from agents_store.ingest import _lookup_scrub_key
        self.assertEqual(_lookup_scrub_key({1: KEY1}, 1), KEY1)
        self.assertEqual(_lookup_scrub_key({"1": KEY1}, 1), KEY1)  # str tolerated
        self.assertEqual(_lookup_scrub_key(lambda g: KEY1 if g == 1 else None, 1), KEY1)
        self.assertIsNone(_lookup_scrub_key({1: b"short"}, 1))
        self.assertIsNone(_lookup_scrub_key(None, 1))
        self.assertIsNone(_lookup_scrub_key({}, 1))


class TestResyncRequiredMetadata(unittest.TestCase):
    def test_cursor_and_floor_attributes(self):
        conn = connect()
        self.addCleanup(conn.close)
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('floor_tx', '10')")
        with self.assertRaises(ResyncRequired) as ctx:
            ops_since(conn, 3)
        self.assertEqual(ctx.exception.cursor, 3)
        self.assertEqual(ctx.exception.floor, 10)

    def test_one_arg_construction_backwards_compatible(self):
        exc = ResyncRequired("plain message")
        self.assertIsNone(exc.cursor)
        self.assertIsNone(exc.floor)
        self.assertEqual(str(exc), "plain message")

    def test_no_floor_no_raise(self):
        conn = connect()
        self.addCleanup(conn.close)
        self.assertEqual(ops_since(conn, 0), [])


if __name__ == "__main__":
    unittest.main()
