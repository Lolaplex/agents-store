"""Schema/bootstrap contract tests. The store itself is T01; this file owns only bootstrap."""
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from agents_store import connect
from agents_store.db import SCHEMA_VERSION


class TestBootstrap(unittest.TestCase):
    def setUp(self):
        self.conn = connect()

    def test_connect_is_idempotent(self):
        conn = connect()
        conn.execute("SELECT 1")
        conn.close()

    def test_tables_exist(self):
        names = {
            r[0]
            for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
            )
        }
        for expected in (
            "entity", "attr", "tx", "datom", "v_current", "lineage", "kind",
            "certificate", "wrapper", "grant_", "correspondence", "capability",
            "mediator", "provenance", "refusal",
        ):
            self.assertIn(expected, names)

    def test_core_attrs_seeded(self):
        attrs = {r[0] for r in self.conn.execute("SELECT name FROM attr")}
        self.assertTrue({"title", "body", "when", "end", "status", "md:path"} <= attrs)

    def test_core_kinds_seeded(self):
        kinds = {r[0] for r in self.conn.execute("SELECT name FROM kind")}
        self.assertTrue({"event", "task", "note"} <= kinds)

    def test_wal_conversion_waits_for_rollback_writer(self):
        """The WAL upgrade retry covers SQLite's immediate BUSY transition."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            path = Path(td) / "store.db"
            locker = sqlite3.connect(str(path), isolation_level=None)
            try:
                locker.execute("CREATE TABLE outside(x)")
                locker.execute("BEGIN IMMEDIATE")
                locker.execute("INSERT INTO outside VALUES (1)")
                outcome = []

                def open_store():
                    try:
                        conn = connect(str(path))
                        conn.close()
                        outcome.append("ok")
                    except Exception as exc:  # noqa: BLE001 - collected for assertion
                        outcome.append(exc)

                thread = threading.Thread(target=open_store)
                thread.start()
                time.sleep(0.1)
                locker.execute("COMMIT")
                thread.join(timeout=3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(outcome, ["ok"])
            finally:
                if locker.in_transaction:
                    locker.execute("ROLLBACK")
                locker.close()

    def test_concurrent_cold_connects_serialize_bootstrap(self):
        """Simultaneous first opens must not race WAL conversion or DDL."""
        workers = 8
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            path = Path(td) / "store.db"
            barrier = threading.Barrier(workers)
            errors = []
            errors_lock = threading.Lock()

            def open_store():
                try:
                    barrier.wait(timeout=5)
                    conn = connect(str(path), check_same_thread=False)
                    try:
                        conn.execute("SELECT COUNT(*) FROM attr").fetchone()
                    finally:
                        conn.close()
                except Exception as exc:  # noqa: BLE001 - collected for assertion
                    with errors_lock:
                        errors.append(exc)

            threads = [
                threading.Thread(target=open_store) for _ in range(workers)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
            self.assertFalse(any(thread.is_alive() for thread in threads))
            self.assertEqual(errors, [])

            conn = connect(str(path))
            try:
                self.assertEqual(
                    conn.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                    "wal")
                self.assertEqual(
                    conn.execute("PRAGMA user_version").fetchone()[0],
                    SCHEMA_VERSION)
                self.assertGreater(
                    conn.execute("SELECT COUNT(*) FROM attr").fetchone()[0], 0)
            finally:
                conn.close()

    def test_foreign_keys_enforced(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO datom (e, a, v, tx, added) VALUES ('noent','title','x',1,1)"
            )

    def test_datom_is_append_only(self):
        cur = self.conn.execute(
            "INSERT INTO tx (op, agent) VALUES ('assert','test') RETURNING id"
        )
        tx = cur.fetchone()[0]
        self.conn.execute("INSERT INTO entity (id, created_tx) VALUES ('e1', ?)", (tx,))
        self.conn.execute(
            "INSERT INTO datom (e,a,v,tx,added) VALUES ('e1','title','x',?,1)", (tx,)
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE datom SET v = 'y' WHERE e = 'e1'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("DELETE FROM datom WHERE e = 'e1'")


if __name__ == "__main__":
    unittest.main()
