"""Mission project-layer lane (klanker#390, MISSION-1): CRUD round-trips,
manual merge/split/move_link/lock/dismiss corrections, and lock gating."""
import tempfile
import unittest
from pathlib import Path

from agents_store.db import connect
from agents_store.domains import MISSION_ATTRS, ensure_domains
from agents_store.mission_store import (
    MissionError,
    MissionLockedError,
    MissionNotFound,
    add_link,
    add_milestone,
    add_participant,
    create_mission,
    dismiss_mission,
    get_mission,
    list_missions,
    lock_mission,
    merge_missions,
    move_link,
    remove_link,
    remove_participant,
    set_summary,
    split_mission,
    update_mission,
)

NOW = 1_770_000_000.0


class MissionStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.conn = connect(Path(self._tmp.name) / "store.db")
        ensure_domains(self.conn)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def make(self, title="mission alpha", **kw):
        kw.setdefault("now", NOW)
        return create_mission(self.conn, title=title, goal="ship wave A",
                              workspace_id="ws-1", **kw)

    def test_domain_shape(self):
        self.assertEqual(MISSION_ATTRS, {
            "mission:meta": ("json", "one"),
            "mission:summary": ("json", "one"),
            "mission:participant": ("text", "many"),
            "mission:milestone": ("json", "many"),
            "mission:link": ("json", "many"),
            "mission:budget": ("json", "one"),
        })

    def test_create_and_read_roundtrip(self):
        created = self.make()
        self.assertTrue(created["created"])
        mission = get_mission(self.conn, created["mission_id"])
        meta = mission["meta"]
        self.assertEqual(meta["title"], "mission alpha")
        self.assertEqual(meta["goal"], "ship wave A")
        self.assertEqual(meta["status"], "active")
        self.assertEqual(meta["workspace_id"], "ws-1")
        self.assertFalse(meta["auto_managed"])
        self.assertFalse(meta["title_locked"])
        self.assertFalse(meta["status_locked"])
        self.assertTrue(meta["created_at"])
        self.assertTrue(meta["updated_at"])
        self.assertIsNone(meta["closed_at"])
        self.assertEqual(mission["summary"], {
            "decisions": [], "outcomes": [], "open_questions": [], "next_action": ""})
        self.assertEqual(mission["participants"], [])
        self.assertEqual(mission["milestones"], [])
        self.assertEqual(mission["links"], [])

    def test_create_duplicate_id_refused(self):
        created = self.make()
        with self.assertRaisesRegex(MissionError, "write_once_conflict"):
            self.make(mission_id=created["mission_id"])

    def test_create_requires_title(self):
        with self.assertRaisesRegex(MissionError, "title"):
            create_mission(self.conn, title="  ", now=NOW)

    def test_update_roundtrip(self):
        created = self.make()
        mid = created["mission_id"]
        out = update_mission(self.conn, mid, title="renamed", status="blocked", now=NOW + 1)
        self.assertTrue(out["updated"])
        meta = get_mission(self.conn, mid)["meta"]
        self.assertEqual(meta["title"], "renamed")
        self.assertEqual(meta["status"], "blocked")
        self.assertIsNone(meta["closed_at"])
        done = update_mission(self.conn, mid, status="done", now=NOW + 2)
        self.assertTrue(done["meta"]["closed_at"])
        back = update_mission(self.conn, mid, status="active", now=NOW + 3)
        self.assertIsNone(back["meta"]["closed_at"])

    def test_update_noop_and_bad_status(self):
        created = self.make()
        mid = created["mission_id"]
        self.assertFalse(update_mission(self.conn, mid, title="mission alpha")["updated"])
        with self.assertRaisesRegex(MissionError, "bad_status"):
            update_mission(self.conn, mid, status="bogus")

    def test_update_missing_mission(self):
        with self.assertRaises(MissionNotFound):
            update_mission(self.conn, "nope", title="x")

    def test_summary_roundtrip(self):
        created = self.make()
        mid = created["mission_id"]
        set_summary(self.conn, mid, decisions=["d1"], outcomes=["o1"],
                    open_questions=["q1"], next_action="do x")
        summary = get_mission(self.conn, mid)["summary"]
        self.assertEqual(summary["decisions"], ["d1"])
        self.assertEqual(summary["next_action"], "do x")
        set_summary(self.conn, mid, decisions=["d1", "d2"])
        summary = get_mission(self.conn, mid)["summary"]
        self.assertEqual(summary["decisions"], ["d1", "d2"])
        self.assertEqual(summary["next_action"], "do x")  # untouched keys persist

    def test_participants_roundtrip(self):
        created = self.make()
        mid = created["mission_id"]
        add_participant(self.conn, mid, "spec-1")
        add_participant(self.conn, mid, "spec-2")
        self.assertFalse(add_participant(self.conn, mid, "spec-1")["updated"])
        self.assertEqual(get_mission(self.conn, mid)["participants"], ["spec-1", "spec-2"])
        remove_participant(self.conn, mid, "spec-1")
        self.assertEqual(get_mission(self.conn, mid)["participants"], ["spec-2"])
        with self.assertRaisesRegex(MissionError, "participant"):
            remove_participant(self.conn, mid, "spec-1")

    def test_milestones_and_links_roundtrip(self):
        created = self.make()
        mid = created["mission_id"]
        ms = add_milestone(self.conn, mid, kind="decision", text="use datoms",
                           evidence_ref="turn-1", ts=NOW)
        self.assertTrue(ms["milestone"]["id"])
        link = add_link(self.conn, mid, kind="task", ref="job-1")
        add_link(self.conn, mid, kind="artifact", ref="https://example.pr/1")
        add_link(self.conn, mid, kind="evidence", ref="trace-9")
        mission = get_mission(self.conn, mid)
        self.assertEqual(len(mission["milestones"]), 1)
        self.assertEqual(mission["milestones"][0]["evidence_ref"], "turn-1")
        self.assertEqual(len(mission["links"]), 3)
        with self.assertRaisesRegex(MissionError, "bad_link_kind"):
            add_link(self.conn, mid, kind="bogus", ref="x")
        remove_link(self.conn, mid, link["link"]["id"])
        self.assertEqual(len(get_mission(self.conn, mid)["links"]), 2)
        with self.assertRaisesRegex(MissionError, "link not on mission"):
            remove_link(self.conn, mid, link["link"]["id"])

    def test_mission_ref_link_kinds_roundtrip(self):
        mid = self.make()["mission_id"]
        for kind, ref in (
            ("thread", "thread-1"), ("repo", "repo-1"),
            ("pr", "pr-1"), ("issue", "issue-1"),
        ):
            add_link(self.conn, mid, kind=kind, ref=ref)
        got = {(l["kind"], l["ref"]) for l in get_mission(self.conn, mid)["links"]}
        self.assertEqual(got, {
            ("thread", "thread-1"), ("repo", "repo-1"),
            ("pr", "pr-1"), ("issue", "issue-1"),
        })

    def test_move_link(self):
        a = self.make(title="a")
        b = self.make(title="b")
        link = add_link(self.conn, a["mission_id"], kind="task", ref="job-7")["link"]
        out = move_link(self.conn, link["id"], a["mission_id"], b["mission_id"])
        self.assertEqual(out["link"]["ref"], "job-7")
        self.assertEqual(get_mission(self.conn, a["mission_id"])["links"], [])
        target_links = get_mission(self.conn, b["mission_id"])["links"]
        self.assertEqual([l["id"] for l in target_links], [link["id"]])
        self.assertEqual(target_links[0]["ref"], "job-7")  # value moved verbatim
        with self.assertRaisesRegex(MissionError, "not on mission"):
            move_link(self.conn, link["id"], a["mission_id"], b["mission_id"])

    def test_merge_missions(self):
        src = self.make(title="src")
        tgt = self.make(title="tgt")
        add_link(self.conn, src["mission_id"], kind="task", ref="job-1", link_id="L1")
        add_link(self.conn, src["mission_id"], kind="artifact", ref="sha-1", link_id="L2")
        add_link(self.conn, tgt["mission_id"], kind="task", ref="job-2", link_id="L3")
        add_milestone(self.conn, src["mission_id"], kind="outcome", text="merged bit",
                      milestone_id="M1", ts=NOW)
        add_participant(self.conn, src["mission_id"], "spec-1")
        out = merge_missions(self.conn, src["mission_id"], tgt["mission_id"], now=NOW + 1)
        self.assertEqual(out["moved"], {"links": 2, "milestones": 1, "participants": 1})
        target = get_mission(self.conn, tgt["mission_id"])
        self.assertEqual(sorted(l["id"] for l in target["links"]), ["L1", "L2", "L3"])
        self.assertEqual([m["id"] for m in target["milestones"]], ["M1"])
        self.assertEqual(target["participants"], ["spec-1"])
        source = get_mission(self.conn, src["mission_id"])
        self.assertEqual(source["meta"]["status"], "archived")
        self.assertEqual(source["meta"]["merged_into"], tgt["mission_id"])
        self.assertTrue(source["meta"]["closed_at"])
        self.assertEqual(source["links"], [])
        self.assertEqual(source["milestones"], [])
        self.assertEqual(source["participants"], [])
        with self.assertRaisesRegex(MissionError, "already merged"):
            merge_missions(self.conn, src["mission_id"], tgt["mission_id"])
        with self.assertRaisesRegex(MissionError, "itself"):
            merge_missions(self.conn, tgt["mission_id"], tgt["mission_id"])

    def test_split_mission(self):
        src = self.make(title="src")
        add_link(self.conn, src["mission_id"], kind="task", ref="job-1", link_id="L1")
        add_link(self.conn, src["mission_id"], kind="task", ref="job-2", link_id="L2")
        add_milestone(self.conn, src["mission_id"], kind="decision", text="d",
                      milestone_id="M1", ts=NOW)
        out = split_mission(self.conn, src["mission_id"], ["L2", "M1"], "extracted", now=NOW + 1)
        self.assertTrue(out["split"])
        new = get_mission(self.conn, out["mission_id"])
        self.assertEqual(new["meta"]["title"], "extracted")
        self.assertEqual(new["meta"]["split_from"], src["mission_id"])
        self.assertEqual([l["id"] for l in new["links"]], ["L2"])
        self.assertEqual([m["id"] for m in new["milestones"]], ["M1"])
        source = get_mission(self.conn, src["mission_id"])
        self.assertEqual([l["id"] for l in source["links"]], ["L1"])
        self.assertEqual(source["milestones"], [])
        self.assertEqual(source["meta"]["status"], "active")  # source stays live
        with self.assertRaisesRegex(MissionError, "not on mission"):
            split_mission(self.conn, src["mission_id"], ["L2"], "again", now=NOW + 2)
        with self.assertRaisesRegex(MissionError, "non-empty"):
            split_mission(self.conn, src["mission_id"], [], "empty", now=NOW + 2)

    def test_lock_gates_automatic_writes(self):
        created = self.make()
        mid = created["mission_id"]
        lock_mission(self.conn, mid, title_locked=True, now=NOW + 1)
        with self.assertRaisesRegex(MissionLockedError, "title_locked"):
            update_mission(self.conn, mid, title="distiller rename", automatic=True, now=NOW + 2)
        # status is not locked: automatic status writes still apply
        out = update_mission(self.conn, mid, status="waiting", automatic=True, now=NOW + 2)
        self.assertTrue(out["updated"])
        lock_mission(self.conn, mid, status_locked=True, now=NOW + 3)
        with self.assertRaisesRegex(MissionLockedError, "status_locked"):
            update_mission(self.conn, mid, status="done", automatic=True, now=NOW + 4)
        # refused writes wrote nothing
        meta = get_mission(self.conn, mid)["meta"]
        self.assertEqual(meta["title"], "mission alpha")
        self.assertEqual(meta["status"], "waiting")
        # manual writes always win, even on locked fields
        manual = update_mission(self.conn, mid, title="user rename", status="done", now=NOW + 5)
        self.assertTrue(manual["updated"])
        self.assertEqual(get_mission(self.conn, mid)["meta"]["title"], "user rename")
        # unlocking re-opens the automatic path
        lock_mission(self.conn, mid, title_locked=False, status_locked=False, now=NOW + 6)
        auto = update_mission(self.conn, mid, title="auto ok", automatic=True, now=NOW + 7)
        self.assertTrue(auto["updated"])

    def test_lock_requires_a_field(self):
        created = self.make()
        with self.assertRaisesRegex(MissionError, "title_locked"):
            lock_mission(self.conn, created["mission_id"])

    def test_dismiss_mission_nondestructive(self):
        created = self.make()
        mid = created["mission_id"]
        add_link(self.conn, mid, kind="evidence", ref="turn-3", link_id="L1")
        out = dismiss_mission(self.conn, mid, now=NOW + 1)
        self.assertTrue(out["dismissed"])
        mission = get_mission(self.conn, mid)
        self.assertEqual(mission["meta"]["status"], "archived")
        self.assertTrue(mission["meta"]["dismissed"])
        self.assertTrue(mission["meta"]["closed_at"])
        # links survive dismissal — evidence refs stay readable
        self.assertEqual([l["ref"] for l in mission["links"]], ["turn-3"])
        self.assertFalse(dismiss_mission(self.conn, mid, now=NOW + 2)["dismissed"])
        # archived missions are filtered from the default listing but still read
        self.assertEqual(list_missions(self.conn), [])
        self.assertEqual([m["mission_id"] for m in list_missions(self.conn, include_archived=True)], [mid])

    def test_list_missions_ordering(self):
        self.make(title="first")
        second = create_mission(self.conn, title="second", now=NOW + 10)
        names = [m["meta"]["title"] for m in list_missions(self.conn)]
        self.assertEqual(names, ["first", "second"])
        update_mission(self.conn, second["mission_id"], status="archived", now=NOW + 11)
        self.assertEqual([m["meta"]["title"] for m in list_missions(self.conn)], ["first"])

    def test_writes_enter_oplog_and_sync_tail(self):
        """Mission writes are ordinary ingest ops: they drain via ops_since."""
        from agents_store.ingest import cursor, ops_since
        created = self.make()
        cur = cursor(self.conn)
        add_link(self.conn, created["mission_id"], kind="task", ref="job-1")
        ops = ops_since(self.conn, cur)
        datoms = [d for op in ops for d in op["datoms"]]
        self.assertTrue(any(d["a"] == "mission:link" for d in datoms))


if __name__ == "__main__":
    unittest.main()
