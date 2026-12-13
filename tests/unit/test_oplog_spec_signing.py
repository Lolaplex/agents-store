"""D3 op-frame signing substrate: schema v9, signer/sig persistence,
audited auth refusals, and spec-conformance proof."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from agents_store import connect
from agents_store.db import SCHEMA_VERSION
from agents_store.ingest import ingest, ops_since, record_auth_refusal

SIGNER = "did:key:z" + "a" * 32
SIG = "A" * 86
HLC = "0000000017000.00000.nodeB"

SPEC_VECTORS = (
    Path(__file__).resolve().parents[3]
    / "agents-oplog-spec" / "vectors" / "ingest_conformance.json"
)


def _seed_title(conn):
    conn.execute(
        "INSERT OR IGNORE INTO attr (name, value_type, cardinality) VALUES ('test:title','text','one')")


class TestSchemaV9Migration(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.remove, self.path)

    def _seed_v8_db(self):
        """v8-shape DB: schema.sql with the v9 signer columns stripped out,
        so _migrate_v9 must add them back on open."""
        import sqlite3
        from agents_store.db import _sql
        ddl = _sql("schema.sql")
        ddl = ddl.replace(
            "  origin_seq    INTEGER, -- sender-local tx id, dedupe key with origin_actor\n"
            "  origin_signer TEXT,    -- did:key of the op-log envelope signer (oplog-sig-ed25519/1)\n"
            "  origin_sig    TEXT     -- unpadded base64url ed25519 signature over the signing preimage",
            "  origin_seq    INTEGER  -- sender-local tx id, dedupe key with origin_actor")
        self.assertNotIn("origin_signer", ddl)
        raw = sqlite3.connect(self.path, isolation_level=None)
        try:
            raw.executescript(ddl)
            raw.execute(
                "INSERT INTO tx (op, agent, wrapper, note, hlc, origin_actor, origin_seq)"
                " VALUES ('assert', 'nodeA', 'sync', NULL, ?, 'nodeA', 1)",
                (HLC,),
            )
            raw.execute("PRAGMA user_version = 8")
        finally:
            raw.close()

    def test_v8_db_upgrades_additively(self):
        self._seed_v8_db()
        conn = connect(self.path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertGreaterEqual(SCHEMA_VERSION, 9)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(tx)")}
        self.assertIn("origin_signer", cols)
        self.assertIn("origin_sig", cols)
        # Legacy rows carry no provenance — exactly what they were.
        row = conn.execute("SELECT origin_signer, origin_sig FROM tx WHERE id = 1").fetchone()
        self.assertEqual(row, (None, None))
        # Migration is idempotent on re-open.
        conn.close()
        conn2 = connect(self.path)
        self.addCleanup(conn2.close)
        self.assertEqual(conn2.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)


class TestSignerPersistence(unittest.TestCase):
    def setUp(self):
        self.conn = connect()
        self.addCleanup(self.conn.close)
        _seed_title(self.conn)

    def test_datom_op_signer_round_trip(self):
        res = ingest(self.conn, "nodeB", 1, HLC,
                     [("e1", "test:title", "hello", True)],
                     origin_signer=SIGNER, origin_sig=SIG)
        self.assertEqual(res.applied, 1)
        row = self.conn.execute(
            "SELECT origin_signer, origin_sig FROM tx WHERE id = ?", (res.tx,)).fetchone()
        self.assertEqual(row, (SIGNER, SIG))
        ops = ops_since(self.conn, 0)
        self.assertEqual(ops[-1]["origin_signer"], SIGNER)
        self.assertEqual(ops[-1]["origin_sig"], SIG)

    def test_scrub_op_signer_round_trip(self):
        ingest(self.conn, "nodeB", 1, HLC, [("e1", "test:title", "x", True)])
        res = ingest(self.conn, "nodeB", 2, "0000000017001.00000.nodeB", [],
                     op="scrub", note="e1", origin_signer=SIGNER, origin_sig=SIG)
        self.assertGreater(res.tx, 0)
        scrubs = [o for o in ops_since(self.conn, 0) if o["op"] == "scrub"]
        self.assertTrue(scrubs)
        self.assertEqual(scrubs[-1]["origin_signer"], SIGNER)
        self.assertEqual(scrubs[-1]["origin_sig"], SIG)

    def test_unsigned_op_reads_none(self):
        ingest(self.conn, "nodeB", 1, HLC, [("e1", "test:title", "x", True)])
        ops = ops_since(self.conn, 0)
        self.assertIsNone(ops[-1]["origin_signer"])
        self.assertIsNone(ops[-1]["origin_sig"])


class TestSignatureIntegrityOnMutation(unittest.TestCase):
    """Whenever stored datoms diverge from the signed wire datoms (ingest
    collapse/partial refusal/tombstone drop or later physical scrub),
    tx.origin_signer/origin_sig MUST be cleared so fan-out never broadcasts
    a broken author signature that deadlocks downstream peers."""

    def setUp(self):
        self.conn = connect()
        self.addCleanup(self.conn.close)
        _seed_title(self.conn)
        self.conn.execute(
            "INSERT OR IGNORE INTO attr (name, value_type, cardinality)"
            " VALUES ('test:status','text','one')")
        self.conn.execute(
            "INSERT OR IGNORE INTO attr (name, value_type, cardinality)"
            " VALUES ('signer_rev:did','text','one')")

    def _tx_sig(self, tx_id: int):
        return self.conn.execute(
            "SELECT origin_signer, origin_sig FROM tx WHERE id = ?",
            (tx_id,)).fetchone()

    def test_card_one_same_ord_clears_origin_sig(self):
        res = ingest(
            self.conn, "nodeB", 1, HLC,
            [("e1", "test:title", "aaa-low", True),
             ("e1", "test:title", "zzz-high", True)],
            origin_signer=SIGNER, origin_sig=SIG,
        )
        self.assertEqual(res.applied, 1)
        self.assertEqual(res.refused, 1)
        self.assertEqual(self._tx_sig(res.tx), (None, None))
        winner = self.conn.execute(
            "SELECT v FROM v_current WHERE e = 'e1' AND a = 'test:title'"
        ).fetchone()
        self.assertEqual(winner, ("zzz-high",))

    def test_retract_wins_collapse_clears_origin_sig(self):
        res = ingest(
            self.conn, "nodeB", 2, HLC,
            [("e1", "test:title", "same", True),
             ("e1", "test:title", "same", False)],
            origin_signer=SIGNER, origin_sig=SIG,
        )
        self.assertEqual(res.applied, 1)
        self.assertEqual(self._tx_sig(res.tx), (None, None))

    def test_partial_unknown_attr_clears_origin_sig(self):
        res = ingest(
            self.conn, "nodeB", 3, HLC,
            [("e1", "test:title", "ok", True),
             ("e1", "test:unknown_future_attr", "x", True)],
            origin_signer=SIGNER, origin_sig=SIG,
        )
        self.assertEqual(res.applied, 1)
        self.assertEqual(res.refused, 1)
        self.assertEqual(self._tx_sig(res.tx), (None, None))

    def test_partial_tombstone_drop_clears_origin_sig(self):
        from agents_store.scrub import scrub_entity

        scrub_entity(self.conn, "e_dead", ord_key="0000000019000.00000.nodeA")
        res = ingest(
            self.conn, "nodeB", 4, HLC,
            [("e_dead", "test:title", "zombie", True),
             ("e_alive", "test:title", "ok", True)],
            origin_signer=SIGNER, origin_sig=SIG,
        )
        self.assertEqual(res.applied, 1)
        self.assertEqual(res.dupes, 1)
        self.assertEqual(self._tx_sig(res.tx), (None, None))

    def test_non_exact_signed_signer_rev_refuses_atomically(self):
        res = ingest(
            self.conn, "nodeB", 5, HLC,
            [("signer_rev:did:key:z1", "signer_rev:did", "did:key:z1", True),
             ("signer_rev:did:key:z1", "test:unknown_attr", "x", True)],
            origin_signer=SIGNER, origin_sig=SIG,
        )
        self.assertEqual(res.tx, 0)
        self.assertEqual(res.applied, 0)
        self.assertGreaterEqual(res.refused, 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tx").fetchone()[0], 0)
        reasons = [r[0] for r in self.conn.execute(
            "SELECT reason FROM refusal").fetchall()]
        self.assertIn("non_exact_privileged", reasons)

    def test_post_ingest_scrub_entity_clears_only_affected_tx_sig_and_restores_trigger(self):
        import sqlite3
        from agents_store.scrub import scrub_entity

        res_multi = ingest(
            self.conn, "nodeB", 10, HLC,
            [("e_drop", "test:title", "pii", True),
             ("e_keep", "test:title", "safe", True)],
            origin_signer=SIGNER, origin_sig=SIG,
        )
        res_other = ingest(
            self.conn, "nodeB", 11, "0000000017001.00000.nodeB",
            [("e_other", "test:title", "untouched", True)],
            origin_signer=SIGNER, origin_sig=SIG,
        )
        self.assertEqual(self._tx_sig(res_multi.tx), (SIGNER, SIG))
        self.assertEqual(self._tx_sig(res_other.tx), (SIGNER, SIG))

        scrub_entity(self.conn, "e_drop", ord_key="0000000018000.00000.nodeA")
        self.assertEqual(self._tx_sig(res_multi.tx), (None, None))
        self.assertEqual(self._tx_sig(res_other.tx), (SIGNER, SIG))

        # tx_no_update trigger MUST be restored after scrub
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE tx SET note = 'tamper' WHERE id = ?", (res_other.tx,))

    def test_post_ingest_scrub_datoms_hash_and_hmac_clear_only_affected_tx_sig(self):
        import sqlite3
        from agents_store.scrub import scrub_datoms

        res_hash = ingest(
            self.conn, "nodeB", 20, HLC,
            [("e1", "test:title", "keep-1", True),
             ("e1", "test:status", "secret-unkeyed", True)],
            origin_signer=SIGNER, origin_sig=SIG,
        )
        res_hmac = ingest(
            self.conn, "nodeB", 21, "0000000017002.00000.nodeB",
            [("e2", "test:title", "keep-2", True),
             ("e2", "test:status", "secret-keyed", True)],
            origin_signer=SIGNER, origin_sig=SIG,
        )
        res_clean = ingest(
            self.conn, "nodeB", 22, "0000000017003.00000.nodeB",
            [("e3", "test:title", "clean", True)],
            origin_signer=SIGNER, origin_sig=SIG,
        )

        scrub_datoms(self.conn, a="test:status", v="secret-unkeyed",
                     ord_key="0000000018000.00000.nodeA")
        self.assertEqual(self._tx_sig(res_hash.tx), (None, None))
        self.assertEqual(self._tx_sig(res_hmac.tx), (SIGNER, SIG))
        self.assertEqual(self._tx_sig(res_clean.tx), (SIGNER, SIG))

        scrub_datoms(self.conn, a="test:status", v="secret-keyed",
                     ord_key="0000000018001.00000.nodeA",
                     scrub_key=b"k" * 32, key_gen=1)
        self.assertEqual(self._tx_sig(res_hmac.tx), (None, None))
        self.assertEqual(self._tx_sig(res_clean.tx), (SIGNER, SIG))

        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE tx SET note = 'tamper' WHERE id = ?", (res_clean.tx,))


class TestRecordAuthRefusal(unittest.TestCase):
    def setUp(self):
        self.conn = connect()
        self.addCleanup(self.conn.close)
        _seed_title(self.conn)

    def test_refusal_row_and_unblocked_redelivery(self):
        res = record_auth_refusal(self.conn, "nodeC", 5, "bad_signature", "ws:alpha")
        self.assertEqual(res, type(res)(tx=0, applied=0, dupes=0, refused=1))
        rows = self.conn.execute(
            "SELECT wrapper, entity, attr, reason, payload FROM refusal").fetchall()
        self.assertEqual(rows, [("sync", None, None, "bad_signature", "nodeC@5 ws:alpha")])
        # No tx row, no dedupe entry: the exact same (actor, seq) still applies.
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tx").fetchone()[0], 0)
        redelivered = ingest(self.conn, "nodeC", 5, HLC, [("e1", "test:title", "x", True)])
        self.assertEqual(redelivered.applied, 1)

    def test_detail_stripped_when_empty(self):
        record_auth_refusal(self.conn, "nodeC", 5, "unsigned")
        row = self.conn.execute("SELECT payload FROM refusal").fetchone()
        self.assertEqual(row[0], "nodeC@5")


@unittest.skipUnless(SPEC_VECTORS.is_file(), "sibling agents-oplog-spec checkout unavailable")
class TestOplogSpecConformance(unittest.TestCase):
    def test_ingest_conformance_vectors(self):
        import sys
        spec_src = SPEC_VECTORS.parents[1] / "src"
        if str(spec_src) not in sys.path:
            sys.path.insert(0, str(spec_src))
        from agents_oplog_spec.conformance import run_vector_file

        stats = run_vector_file(
            lambda: connect(":memory:"),
            ingest,
            SPEC_VECTORS,
        )
        self.assertEqual(stats, {"vectors": 7, "steps": 16})


if __name__ == "__main__":
    unittest.main()
