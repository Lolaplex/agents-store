"""D2 refused-op reprocessing: redelivery heals schema skew.

The ack contract (agents-sync opdist + klanker wssync) withholds the ack
for any op that reports refusals, so redelivery is the only healing path
for datoms refused against a stale attr registry. Ingest must reprocess
a known-origin op instead of reporting dupes for never-applied datoms —
reporting dupes acks them into a blackhole (agents-board #271 D2).

Deterministic ordering: pinned hlc keys, no wall-clock dependence.
"""
import unittest

from agents_store import connect
from agents_store.ingest import ingest

from tests.unit.test_distributed import make_node

T1 = "0000000000100.00000.nodeA"
T2 = "0000000000200.00000.nodeA"


def _register_attr(conn, attr):
    """Schema catch-up: the attr becomes known + syncable, as a registry
    rollout would deliver it."""
    conn.execute(
        "INSERT INTO attr (name, value_type, cardinality) VALUES (?, 'text', 'one')",
        (attr,))


def _refusal_count(conn, reason=None):
    sql, params = "SELECT COUNT(*) FROM refusal WHERE 1=1", []
    if reason is not None:
        sql += " AND reason = ?"
        params.append(reason)
    return conn.execute(sql, params).fetchone()[0]


def _tx_count_for(conn, actor, seq):
    return conn.execute(
        "SELECT COUNT(*) FROM tx WHERE origin_actor = ? AND origin_seq = ?",
        (actor, seq)).fetchone()[0]


class TestUnknownAttrHealsOnRedelivery(unittest.TestCase):
    def setUp(self):
        self.ca, self.sa = make_node("nodeA")
        self.cb, self.sb = make_node("nodeB")

    def test_schema_catchup_applies_datoms(self):
        # first delivery: future-attr unknown on nodeB
        r1 = ingest(self.cb, "nodeA", 1, T1,
                    [("e1", "future-attr", "v1", True)])
        self.assertEqual(r1.refused, 1)
        self.assertEqual(r1.applied, 0)
        self.assertEqual(
            self.cb.execute(
                "SELECT COUNT(*) FROM datom WHERE a = 'future-attr'").fetchone()[0],
            0)
        # schema catch-up: the attr becomes known + syncable
        _register_attr(self.cb, "future-attr")
        # redelivery of the SAME (actor, seq): datoms apply late
        r2 = ingest(self.cb, "nodeA", 1, T1,
                    [("e1", "future-attr", "v1", True)])
        self.assertEqual(r2.applied, 1)
        self.assertEqual(r2.refused, 0,
                         "fully healed redelivery must not withhold the ack")
        rows = self.cb.execute(
            "SELECT v FROM datom WHERE a = 'future-attr'").fetchall()
        self.assertEqual(rows, [("v1",)])
        # late-applied datom joins the SAME origin tx, no second tx row
        self.assertEqual(_tx_count_for(self.cb, "nodeA", 1), 1)
        self.assertEqual(r2.tx, r1.tx)

    def test_still_unknown_reports_refused_again(self):
        ingest(self.cb, "nodeA", 1, T1,
               [("e1", "never-attr", "v1", True)])
        r2 = ingest(self.cb, "nodeA", 1, T1,
                    [("e1", "never-attr", "v1", True)])
        self.assertEqual(r2.refused, 1,
                         "still-refused must withhold the ack for the next heal window")
        self.assertEqual(r2.applied, 0)
        self.assertEqual(r2.dupes, 0,
                         "never-applied datoms are not dupes — that lie is the blackhole")

    def test_refusal_rows_do_not_pile_up(self):
        for _ in range(3):
            ingest(self.cb, "nodeA", 1, T1,
                   [("e1", "never-attr", "v1", True)])
        self.assertEqual(_refusal_count(self.cb, "unknown_attr"), 1)


class TestPartialOpHeals(unittest.TestCase):
    def setUp(self):
        self.ca, self.sa = make_node("nodeA")
        self.cb, self.sb = make_node("nodeB")

    def test_valid_applies_first_invalid_heals_later(self):
        datoms = [("e1", "title", "known", True),
                  ("e1", "future-attr", "late", True)]
        r1 = ingest(self.cb, "nodeA", 1, T1, datoms)
        self.assertEqual(r1.applied, 1)
        self.assertEqual(r1.refused, 1)
        # redelivery before catch-up: valid is dupe, invalid still refused
        r2 = ingest(self.cb, "nodeA", 1, T1, datoms)
        self.assertEqual(r2.dupes, 1)
        self.assertEqual(r2.refused, 1)
        self.assertEqual(r2.applied, 0)
        # catch-up, then redelivery completes the op
        _register_attr(self.cb, "future-attr")
        r3 = ingest(self.cb, "nodeA", 1, T1, datoms)
        self.assertEqual(r3.applied, 1)
        self.assertEqual(r3.dupes, 1)
        self.assertEqual(r3.refused, 0)
        self.assertEqual(_tx_count_for(self.cb, "nodeA", 1), 1)


class TestTrueDupeRegression(unittest.TestCase):
    def setUp(self):
        self.ca, self.sa = make_node("nodeA")
        self.cb, self.sb = make_node("nodeB")

    def test_fully_applied_redelivery_reports_dupes(self):
        datoms = [("e1", "title", "x", True), ("e1", "body", "b", True)]
        r1 = ingest(self.cb, "nodeA", 1, T1, datoms)
        self.assertEqual(r1.applied, 2)
        r2 = ingest(self.cb, "nodeA", 1, T1, datoms)
        self.assertEqual(r2.applied, 0)
        self.assertEqual(r2.dupes, 2)
        self.assertEqual(r2.refused, 0)
        self.assertEqual(_tx_count_for(self.cb, "nodeA", 1), 1)


class TestTombstoneInteraction(unittest.TestCase):
    def setUp(self):
        self.ca, self.sa = make_node("nodeA")
        self.cb, self.sb = make_node("nodeB")

    def test_scrubbed_attr_redelivery_is_dupe_not_retriable(self):
        from agents_store.scrub import scrub_datoms
        # write + scrub locally on nodeB first, then a redelivered pre-scrub
        # datom must count as dupe (final tombstone), never as retriable refusal
        ingest(self.cb, "nodeA", 1, T1, [("e1", "status", "open", True)])
        scrub_datoms(self.cb, a="status", ord_key=T2)
        r = ingest(self.cb, "nodeA", 1, T1, [("e1", "status", "open", True)])
        self.assertEqual(r.refused, 0)
        self.assertEqual(r.dupes, 1)
        self.assertEqual(r.applied, 0)


class TestPoisonBatchConsistency(unittest.TestCase):
    def setUp(self):
        self.ca, self.sa = make_node("nodeA")
        self.cb, self.sb = make_node("nodeB")

    def test_bad_hlc_redelivery_never_multiplies_tx(self):
        for _ in range(2):
            r = ingest(self.cb, "nodeA", 1, "not-an-hlc",
                       [("e1", "title", "x", True)])
            self.assertEqual(r.refused, 1)
        self.assertEqual(_tx_count_for(self.cb, "nodeA", 1), 0)
        self.assertEqual(_refusal_count(self.cb, "bad_hlc"), 1)


if __name__ == "__main__":
    unittest.main()
