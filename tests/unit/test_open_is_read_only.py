"""Opening an up-to-date store must not need the write lock."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agents_store import connect


class TestOpenIsReadOnly(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "store.db"
        connect(self.path).close()

    def test_open_works_while_another_process_writes(self):
        writer = sqlite3.connect(self.path, isolation_level=None)
        writer.execute("BEGIN IMMEDIATE")
        try:
            conn = connect(self.path, timeout=0.05)
            self.assertGreater(conn.execute("SELECT COUNT(*) FROM attr").fetchone()[0], 0)
            conn.close()
        finally:
            writer.execute("ROLLBACK")
            writer.close()

    def test_a_store_from_another_version_is_brought_up_to_date(self):
        for damage in ("UPDATE meta SET value = 'older schema' WHERE key = 'bootstrap'",
                       "DELETE FROM meta WHERE key = 'bootstrap'"):
            with self.subTest(damage):
                conn = connect(self.path)
                conn.execute("DROP INDEX idx_datom_tx")
                conn.execute(damage)
                conn.close()
                conn = connect(self.path)
                self.assertIsNotNone(conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name = 'idx_datom_tx'").fetchone())
                conn.close()


if __name__ == "__main__":
    unittest.main()
