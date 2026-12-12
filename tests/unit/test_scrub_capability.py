"""Board #325: op='scrub' ingest is capability-gated.

A remote scrub physically deletes datom rows on every peer it lands on.
Ingest therefore accepts an explicit ``allow_scrub`` capability: callers
that cannot vouch for the origin's authority (a remote peer that is not
the workspace owner host) pass ``False``; the scrub then audits as a
'scrub_capability' refusal row and purges nothing.  The default keeps
direct operator/projector ingest working unchanged.
"""
import unittest


from agents_store.ingest import ingest

from tests.unit.test_distributed import make_node

PRE = "0000000000050.00000.nodeB"
CUT = "0000000000100.00000.nodeA"


def _datom_count(conn, e):
    return conn.execute(
        "SELECT COUNT(*) FROM datom WHERE e = ?", (e,)).fetchone()[0]


def _refusals(conn, reason):
    return conn.execute(
        "SELECT COUNT(*) FROM refusal WHERE reason = ?", (reason,)).fetchone()[0]


class TestScrubCapability(unittest.TestCase):
    def setUp(self):
        self.conn, self.store = make_node("nodeA")
        # the victim entity exists only at ord PRE, below the scrub cutoff,
        # so a purge of the entity removes every datom it carries
        self.entity = "victim1"
        ingest(self.conn, "nodeB", 1, PRE,
               [(self.entity, "status", "open", True)])

    def test_scrub_refused_without_capability(self):
        res = ingest(self.conn, "mallory", 1, CUT, [],
                     op="scrub", note=self.entity, allow_scrub=False)
        self.assertEqual(res.applied, 0)
        self.assertEqual(res.refused, 1)
        # rows survive — nothing purged, no tombstone written
        self.assertGreater(_datom_count(self.conn, self.entity), 0)
        self.assertIsNone(conn_scrubbed(self.conn, self.entity))
        # audit: exactly one loud refusal row, deduped on redelivery
        self.assertEqual(_refusals(self.conn, "scrub_capability"), 1)
        ingest(self.conn, "mallory", 1, CUT, [],
               op="scrub", note=self.entity, allow_scrub=False)
        self.assertEqual(_refusals(self.conn, "scrub_capability"), 1)

    def test_scrub_applies_with_capability(self):
        # first a refused attempt — the dedupe index must stay untouched,
        # so the later authorized delivery of the SAME origin still applies
        ingest(self.conn, "owner", 1, CUT, [],
               op="scrub", note=self.entity, allow_scrub=False)
        res = ingest(self.conn, "owner", 1, CUT, [],
                     op="scrub", note=self.entity, allow_scrub=True)
        self.assertGreaterEqual(res.applied, 0)
        self.assertEqual(res.refused, 0)
        self.assertEqual(_datom_count(self.conn, self.entity), 0)
        self.assertIsNotNone(conn_scrubbed(self.conn, self.entity))

    def test_scrub_default_unchanged(self):
        # direct operator/tooling ingest keeps working without the kwarg
        res = ingest(self.conn, "owner", 1, CUT, [],
                     op="scrub", note=self.entity)
        self.assertEqual(res.refused, 0)
        self.assertEqual(_datom_count(self.conn, self.entity), 0)

    def test_attr_scrub_refused_without_capability(self):
        res = ingest(self.conn, "mallory", 2, CUT, [],
                     op="scrub", note="attr:status", allow_scrub=False)
        self.assertEqual(res.refused, 1)
        rows = self.conn.execute(
            "SELECT COUNT(*) FROM scrubbed_attr").fetchone()[0]
        self.assertEqual(rows, 0)


def conn_scrubbed(conn, e):
    row = conn.execute(
        "SELECT hlc FROM scrubbed WHERE e = ?", (e,)).fetchone()
    return row[0] if row else None


if __name__ == "__main__":
    unittest.main()
