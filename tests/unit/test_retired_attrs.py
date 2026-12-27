"""Retired domains: old peers may still send them, nothing keeps them."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agents_store import connect
from agents_store.domains import ensure_domains
from agents_store.ingest import ingest, ops_since
from agents_store.scrub import scrub_datoms

HLC = "0000000000050.00000.peer"
OLD = ("chat_msg:u/w/s/k", "chat_msg:content", "hello", True)
LIVE = ("msg:s:k", "msg:text", "hello", True)


def attrs(conn):
    return {r[0] for r in conn.execute("SELECT a FROM datom")}


def seed_old_row(conn):
    """A row an earlier release stored."""
    tx = conn.execute(
        "INSERT INTO tx (op, agent, wrapper, hlc) VALUES ('assert','old','sync',?)",
        (HLC,)).lastrowid
    conn.execute("INSERT INTO entity (id, created_tx) VALUES (?, ?)", (OLD[0], tx))
    conn.execute(
        "INSERT INTO datom (e, a, v, tx, added, ord) VALUES (?,?,?,?,1,?)",
        (*OLD[:3], tx, HLC))
    conn.commit()


class TestRetiredAttrs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.conn = self.open("store.db")

    def open(self, name):
        conn = connect(self.dir / name)
        self.addCleanup(conn.close)
        ensure_domains(conn)
        return conn

    def test_rows_of_an_older_peer_are_acked_but_not_stored(self):
        res = ingest(self.conn, "peer", 1, HLC, [OLD, LIVE])
        self.assertEqual((res.applied, res.dupes, res.refused), (1, 1, 0))
        self.assertEqual(attrs(self.conn), {"msg:text"})
        self.assertEqual(
            self.conn.execute("SELECT 1 FROM refusal").fetchall(), [])

    def test_stored_rows_no_longer_travel(self):
        seed_old_row(self.conn)
        ingest(self.conn, "peer", 1, HLC, [LIVE])
        sent = [d["a"] for op in ops_since(self.conn, 0) for d in op["datoms"]]
        self.assertEqual(sent, ["msg:text"])

    def test_a_scrub_clears_old_rows_and_reaches_the_peer(self):
        seed_old_row(self.conn)
        scrub_datoms(self.conn, a="chat_msg:content")
        self.assertEqual(attrs(self.conn), set())
        scrub, = [op for op in ops_since(self.conn, 0) if op["op"] == "scrub"]
        self.assertEqual(scrub["note"], "attr:chat_msg:content")

        peer = self.open("peer.db")
        seed_old_row(peer)
        res = ingest(peer, "peer", scrub["tx"], scrub["hlc"], [],
                     op="scrub", note=scrub["note"])
        self.assertEqual(res.refused, 0)
        self.assertEqual(attrs(peer), set())


if __name__ == "__main__":
    unittest.main()
