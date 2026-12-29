"""Folder adapter: md:rev sidecar tracking + 3-way conflict detection."""
import tempfile
import unittest
from pathlib import Path

from agents_store import Change, connect
from agents_store.adapters.folder import (
    SIDECAR,
    _sha,
    detect_folder_conflict,
    sync,
)
from agents_store.certify import certify, grant_roundtrip
from agents_store.store import Store
from agents_store.wrappers.markdown import MarkdownWrapper

CORPUS = [
    {"title": "t1", "body": "b1"},
    {"title": "t2", "status": "open", "body": "b2"},
    {"body": "b", "md:extra": {"k": "v"}},
    {"when": "2026-10-12T10:00:00Z", "end": "2026-10-12T11:00:00Z", "body": "b3"},
]


class TestDetectFolderConflict(unittest.TestCase):
    def test_clean_when_file_and_store_agree(self):
        self.assertEqual(detect_folder_conflict("a", "b", "b"), "clean")
        self.assertEqual(detect_folder_conflict("a", "a", "a"), "clean")
        self.assertEqual(detect_folder_conflict(None, "x", "x"), "clean")

    def test_file_only(self):
        self.assertEqual(detect_folder_conflict("a", "a", "b"), "file_only")

    def test_store_only(self):
        self.assertEqual(detect_folder_conflict("a", "b", "a"), "store_only")

    def test_conflict_when_both_diverged(self):
        self.assertEqual(detect_folder_conflict("a", "b", "c"), "conflict")

    def test_no_base_is_legacy_file_wins(self):
        self.assertEqual(detect_folder_conflict(None, "b", "c"), "file_only")


class FolderMergeCase(unittest.TestCase):
    def setUp(self):
        self.conn = connect()
        self.store = Store(self.conn)
        self.w = MarkdownWrapper()
        cert = certify(self.conn, self.w, CORPUS)
        grant_roundtrip(self.conn, self.w, cert)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, text):
        (self.root / name).write_text(text, encoding="utf-8")

    def read(self, name):
        return (self.root / name).read_text(encoding="utf-8")

    def the_entity(self):
        return self.conn.execute(
            "SELECT e FROM v_current WHERE a='title'").fetchone()[0]

    def store_edit_title(self, e, title):
        cur = self.store.view(e)["title"]
        r = self.store.transact([Change(e=e, a="title", v=title)],
                                wrapper="md", note="store-side edit")
        self.assertFalse(r.refusals)
        return cur


class TestSidecar(FolderMergeCase):
    def test_sidecar_written_on_sync(self):
        self.write("n.md", "---\ntitle: t\n---\nb")
        sync(self.store, self.root, self.w)
        self.assertTrue((self.root / SIDECAR).exists())
        import json
        revs = json.loads((self.root / SIDECAR).read_text())
        self.assertIn("n.md", revs)
        self.assertEqual(revs["n.md"], _sha(self.read("n.md")))

    def test_sidecar_pruned_when_file_vanishes(self):
        self.write("n.md", "---\ntitle: t\n---\nb")
        sync(self.store, self.root, self.w)
        (self.root / "n.md").unlink()
        sync(self.store, self.root, self.w)
        import json
        sidecar = self.root / SIDECAR
        if sidecar.exists():
            self.assertNotIn("n.md", json.loads(sidecar.read_text()))


class TestMergeStates(FolderMergeCase):
    def seed(self):
        self.write("n.md", "---\ntitle: v1\n---\nbody")
        sync(self.store, self.root, self.w)
        return self.the_entity()

    def test_clean_resync_is_quiescent(self):
        e = self.seed()
        txs_before = self.conn.execute("SELECT COUNT(*) FROM tx").fetchone()[0]
        content_before = self.read("n.md")
        rep = sync(self.store, self.root, self.w)
        self.assertEqual(rep.created, 0)
        self.assertEqual(rep.refusals, [])
        self.assertEqual(self.read("n.md"), content_before)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM tx").fetchone()[0], txs_before)
        self.assertEqual(self.store.view(e)["title"], "v1")

    def test_file_only_edit_propagates(self):
        e = self.seed()
        self.write("n.md", self.read("n.md").replace("title: v1", "title: v2"))
        rep = sync(self.store, self.root, self.w)
        self.assertEqual(rep.refusals, [])
        self.assertEqual(self.store.view(e)["title"], "v2")

    def test_store_only_edit_not_reverted_by_stale_file(self):
        e = self.seed()
        self.store_edit_title(e, "store-wins")
        rep = sync(self.store, self.root, self.w)
        self.assertEqual(rep.refusals, [])
        # store value survives: the quiescent file must not revert it
        self.assertEqual(self.store.view(e)["title"], "store-wins")
        # and the file is re-rendered to the store state
        self.assertIn("title: store-wins", self.read("n.md"))

    def test_conflict_is_loud_and_nothing_overwritten(self):
        e = self.seed()
        self.store_edit_title(e, "store-edit")
        file_text = self.read("n.md").replace("title: v1", "title: file-edit")
        self.write("n.md", file_text)
        rep = sync(self.store, self.root, self.w)
        self.assertIn("edit_conflict", {r.reason for r in rep.refusals})
        # neither side clobbered
        self.assertEqual(self.store.view(e)["title"], "store-edit")
        self.assertEqual(self.read("n.md"), file_text)

    def test_conflict_resolves_after_manual_alignment(self):
        e = self.seed()
        self.store_edit_title(e, "store-edit")
        self.write("n.md", self.read("n.md").replace("title: v1", "title: file-edit"))
        sync(self.store, self.root, self.w)
        # user resolves by copying the store value into the file
        self.write("n.md", self.read("n.md").replace("title: file-edit", "title: store-edit"))
        rep = sync(self.store, self.root, self.w)
        self.assertNotIn("edit_conflict", {r.reason for r in rep.refusals})
        self.assertEqual(self.store.view(e)["title"], "store-edit")
        self.assertIn("title: store-edit", self.read("n.md"))


class TestRoundtrip(FolderMergeCase):
    def test_render_ingest_roundtrip_converges(self):
        self.write("note.md", "---\ntitle: hello\nstatus: open\n---\nfirst body")
        sync(self.store, self.root, self.w)
        text1 = self.read("note.md")
        self.assertIn("id: ", text1)
        eid = [l for l in text1.splitlines() if l.startswith("id: ")][0][4:]
        view = self.store.view(eid)
        self.assertEqual(view["title"], "hello")
        self.assertEqual(view["status"], "open")
        self.assertEqual(view["body"], "first body")
        # second sync is a fixed point: same file content, no new entities
        rep2 = sync(self.store, self.root, self.w)
        self.assertEqual(rep2.created, 0)
        self.assertEqual(rep2.files_written, 0)
        self.assertEqual(self.read("note.md"), text1)

    def test_writeback_entity_gets_sidecar_rev(self):
        r = self.store.transact(
            [Change(e=None, a="title", v="wb"), Change(e=None, a="body", v="text")],
            wrapper="md", note="seed")
        self.assertFalse(r.refusals)
        rep = sync(self.store, self.root, self.w)
        self.assertEqual(rep.files_written, 1)
        name = list(p.name for p in self.root.glob("*.md"))[0]
        # store-side edit then sync: file must update, not revert
        e = self.the_entity()
        self.store_edit_title(e, "wb2")
        sync(self.store, self.root, self.w)
        self.assertIn("title: wb2", self.read(name))


if __name__ == "__main__":
    unittest.main()
