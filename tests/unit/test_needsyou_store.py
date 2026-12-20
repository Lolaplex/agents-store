"""Unified needs-you queue + mission budgets (klanker#396)."""
import tempfile
import unittest
from pathlib import Path

from agents_store.db import connect
from agents_store.domains import ALL_ATTRS, ensure_domains
from agents_store.mission_store import create_mission, get_mission
from agents_store.needsyou_store import (
    NeedsYouError,
    NeedsYouNotFound,
    budget_exceeded,
    create_item,
    enforce_mission_budget,
    extend_budget,
    get_budget,
    get_item,
    list_items,
    record_spend,
    reopen_item,
    resolve_item,
    set_budget,
    snooze_item,
)

NOW = 1_770_000_000.0


class NeedsYouTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.conn = connect(Path(self._tmp.name) / "store.db")
        ensure_domains(self.conn)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def test_attrs_registered(self):
        self.assertEqual(ALL_ATTRS["needs_you:meta"], ("json", "one"))
        self.assertEqual(ALL_ATTRS["mission:budget"], ("json", "one"))

    def test_create_list_resolve_roundtrip(self):
        item = create_item(
            self.conn,
            type="approval",
            title="approve deploy to vps",
            recommended_action="approve in the approval plane",
            evidence_ref="approval/abc",
            blocking_mission_id="m1",
            now=NOW,
        )
        self.assertEqual(item["status"], "open")
        self.assertEqual(item["type"], "approval")
        fetched = get_item(self.conn, item["id"])
        self.assertEqual(fetched["title"], "approve deploy to vps")
        queue = list_items(self.conn)
        self.assertEqual(len(queue), 1)

        resolved = resolve_item(self.conn, item["id"], action="approve", note="lgtm", now=NOW)
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(resolved["resolution"]["action"], "approve")
        self.assertEqual(resolved["resolution"]["note"], "lgtm")
        self.assertEqual(list_items(self.conn), [])
        self.assertEqual(len(list_items(self.conn, include_resolved=True)), 1)

    def test_snooze_and_reopen(self):
        item = create_item(self.conn, type="secret", title="missing openai key", now=NOW)
        snoozed = snooze_item(self.conn, item["id"])
        self.assertEqual(snoozed["status"], "snoozed")
        self.assertEqual([i["id"] for i in list_items(self.conn, status="snoozed")], [item["id"]])
        reopened = reopen_item(self.conn, item["id"])
        self.assertEqual(reopened["status"], "open")

    def test_type_validation_and_missing_item(self):
        with self.assertRaises(NeedsYouError):
            create_item(self.conn, type="nonsense", title="x", now=NOW)
        with self.assertRaises(NeedsYouError):
            create_item(self.conn, type="approval", title="", now=NOW)
        with self.assertRaises(NeedsYouNotFound):
            resolve_item(self.conn, "never-existed", action="approve")
        with self.assertRaises(NeedsYouError):
            create_item(self.conn, type="blocker", title="x", now=NOW)
            resolve_item(self.conn, "whatever", action="snooze")

    def test_unified_queue_orders_open_before_snoozed_fifo(self):
        first = create_item(self.conn, type="approval", title="a1", now=NOW)
        second = create_item(self.conn, type="blocker", title="b1", now=NOW + 10)
        third = create_item(self.conn, type="secret", title="s1", now=NOW + 20)
        snooze_item(self.conn, first["id"])
        queue = list_items(self.conn)
        self.assertEqual([i["id"] for i in queue], [second["id"], third["id"], first["id"]])


class MissionBudgetTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.conn = connect(Path(self._tmp.name) / "store.db")
        ensure_domains(self.conn)
        created = create_mission(
            self.conn, title="budget mission", goal="g", workspace_id="ws-1", now=NOW
        )
        self.mission_id = created["mission_id"]

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def test_set_and_record_spend(self):
        blob = set_budget(
            self.conn, self.mission_id, token_budget=1000, time_budget_s=300, max_parallel_children=2
        )
        self.assertEqual(blob["spent_tokens"], 0)
        blob = record_spend(self.conn, self.mission_id, tokens=400, elapsed_s=30)
        self.assertEqual(blob["spent_tokens"], 400)
        blob = record_spend(self.conn, self.mission_id, tokens=250)
        self.assertEqual(blob["spent_tokens"], 650)
        self.assertEqual(budget_exceeded(blob), "")
        self.assertEqual(get_budget(self.conn, self.mission_id)["spent_tokens"], 650)

    def test_guardrail_write_never_clobbers_spend(self):
        set_budget(self.conn, self.mission_id, token_budget=1000)
        record_spend(self.conn, self.mission_id, tokens=500)
        blob = set_budget(self.conn, self.mission_id, max_parallel_children=3)
        self.assertEqual(blob["spent_tokens"], 500)

    def test_token_budget_exhaustion_pauses_and_escalates(self):
        set_budget(self.conn, self.mission_id, token_budget=100)
        record_spend(self.conn, self.mission_id, tokens=100)
        result = enforce_mission_budget(self.conn, self.mission_id, now=NOW)
        self.assertEqual(result["exceeded"], "token_budget")
        self.assertTrue(result["budget"]["paused"])
        self.assertEqual(result["budget"]["paused_reason"], "token_budget")
        item = result["item"]
        self.assertEqual(item["type"], "budget")
        self.assertEqual(item["blocking_mission_id"], self.mission_id)
        self.assertEqual(item["status"], "open")
        self.assertIn("token_budget", item["evidence_ref"])

    def test_parallel_children_cap_escalates(self):
        set_budget(self.conn, self.mission_id, max_parallel_children=1)
        result = enforce_mission_budget(self.conn, self.mission_id, active_children=2, now=NOW)
        self.assertEqual(result["exceeded"], "max_parallel_children")

    def test_enforcement_is_idempotent_no_duplicate_items(self):
        set_budget(self.conn, self.mission_id, token_budget=10)
        record_spend(self.conn, self.mission_id, tokens=20)
        first = enforce_mission_budget(self.conn, self.mission_id, now=NOW)
        # unpause forcibly then re-exceed: still one item
        extend_budget(self.conn, self.mission_id, token_budget=100)
        set_budget(self.conn, self.mission_id, token_budget=5)
        second = enforce_mission_budget(self.conn, self.mission_id, now=NOW)
        self.assertEqual(first["item"]["id"], second["item"]["id"])
        budget_items = [i for i in list_items(self.conn) if i["type"] == "budget"]
        self.assertEqual(len(budget_items), 1)

    def test_extend_budget_clears_pause(self):
        set_budget(self.conn, self.mission_id, token_budget=10)
        record_spend(self.conn, self.mission_id, tokens=10)
        enforce_mission_budget(self.conn, self.mission_id, now=NOW)
        blob = extend_budget(self.conn, self.mission_id, token_budget=10000)
        self.assertFalse(blob["paused"])
        self.assertEqual(blob["token_budget"], 10000)
        self.assertEqual(budget_exceeded(blob), "")

    def test_no_budget_noop(self):
        result = enforce_mission_budget(self.conn, self.mission_id, now=NOW)
        self.assertEqual(result["exceeded"], "")
        self.assertIsNone(result["item"])


if __name__ == "__main__":
    unittest.main()
