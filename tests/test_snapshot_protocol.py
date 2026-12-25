"""Phase 5.4 signed snapshot + compaction-floor protocol tests."""
from __future__ import annotations

import unittest

from agents_wire._keys import did_from_secret
from agents_wire.errors import SnapshotError
from agents_wire.snapshot import build_snapshot_envelope

from agents_store import Change, compact_store, compaction_floor, connect, head_ord
from agents_store.code_hash import code_hash_for_impl_ref
from agents_store.domains import ensure_domains
from agents_store.grant import grant
from agents_store.ingest import ResyncRequired, cursor, ops_since
from agents_store.store import Store

_IMPL = "agents_store.wrappers.markdown.MarkdownWrapper"
_CODE_HASH = code_hash_for_impl_ref(_IMPL)
_ATTRS = ("title", "body", "status", "md:path")
SIGNER_SEED = bytes(range(32))
OTHER_SEED = bytes(reversed(range(32)))
SIGNER_DID = did_from_secret(SIGNER_SEED)
OTHER_DID = did_from_secret(OTHER_SEED)


def make_node(node_id):
    conn = connect()
    conn.execute(
        "INSERT INTO wrapper (id, namespace, impl_ref) VALUES ('test', 'test', ?)",
        (_IMPL,),
    )
    cert = conn.execute(
        "INSERT INTO certificate (tier, subject, ref, result, code_hash)"
        " VALUES ('witness', 'wrapper:test', 't', 'pass', ?)",
        (_CODE_HASH,),
    ).lastrowid
    for attr in _ATTRS:
        grant(conn, "test", attr, cert)
    return conn, Store(conn, node_id)


def write_ops(store: Store, start: int, stop: int, entities: list[str]) -> list[str]:
    """Write tx ordinals start..stop: odd creates, even completes that entity."""
    for ordinal in range(start, stop + 1):
        if ordinal % 2:
            entity = store.transact(
                [Change(e=None, a="title", v=f"doc{(ordinal + 1)//2}")],
                wrapper="test",
            ).entity
            entities.append(entity)
        else:
            store.transact(
                [Change(e=entities[-1], a="status", v="open")],
                wrapper="test",
            )
    return entities


def live_rows(conn):
    return conn.execute(
        "SELECT e, a, v FROM v_current ORDER BY e, a, v"
    ).fetchall()


def db_fingerprint(conn):
    return {
        "entity": conn.execute("SELECT id, created_tx FROM entity ORDER BY id").fetchall(),
        "tx": conn.execute(
            "SELECT id, agent, wrapper, op, note, hlc, origin_actor, origin_seq"
            " FROM tx ORDER BY id"
        ).fetchall(),
        "datom": conn.execute(
            "SELECT e, a, v, tx, added, ord FROM datom ORDER BY e, a, v, tx, added"
        ).fetchall(),
        "meta": conn.execute("SELECT key, value FROM meta ORDER BY key").fetchall(),
        "refusal": conn.execute(
            "SELECT wrapper, entity, attr, reason, payload FROM refusal ORDER BY id"
        ).fetchall(),
    }


def export50(store: Store, conn, *, seed=SIGNER_SEED, issued_at=1000):
    return store.export_snapshot(
        seed,
        plane="workspace",
        plane_id="ws-alpha",
        origin_host_id="nodeA",
        issued_at=issued_at,
    )


def ensure_user_ws_test_attrs(conn):
    ensure_domains(conn)
    for name, value_type in (
        ("user_ws:lifecycle_epoch", "int"),
        ("user_ws:deleted_at", "instant"),
    ):
        conn.execute(
            "INSERT OR IGNORE INTO attr (name, value_type, cardinality, doc)"
            " VALUES (?, ?, 'one', 'snapshot lifecycle test attr')",
            (name, value_type),
        )


def write_user_ws_state(conn, entity, values, *, ord_key="000000000004"):
    tx_id = conn.execute(
        "INSERT INTO tx (op, agent, wrapper, note, hlc) VALUES (?, ?, ?, ?, ?)",
        ("assert", "test", "test", "user-ws lifecycle fixture", ord_key),
    ).lastrowid
    conn.execute("INSERT INTO entity (id, created_tx) VALUES (?, ?)", (entity, tx_id))
    for attr, value in sorted(values.items()):
        conn.execute(
            "INSERT INTO datom (e, a, v, tx, added, ord) VALUES (?, ?, ?, ?, 1, ?)",
            (entity, attr, str(value), tx_id, ord_key),
        )
    return tx_id


def user_ws_snapshot_datoms(entity, *, status, epoch, deleted_at=None):
    rows = [
        {"e": entity, "a": "user_ws:workspace_id", "v": "ws-alpha", "added": True},
        {"e": entity, "a": "user_ws:status", "v": status, "added": True},
        {"e": entity, "a": "user_ws:lifecycle_epoch", "v": str(epoch), "added": True},
    ]
    if deleted_at is not None:
        rows.append({"e": entity, "a": "user_ws:deleted_at", "v": deleted_at, "added": True})
    return rows


def signed_user_ws_snapshot(datoms, *, head_ord):
    envelope = build_snapshot_envelope(
        SIGNER_SEED,
        plane="workspace",
        plane_id="ws-alpha",
        floor_ord=0,
        head_ord=head_ord,
        datoms=datoms,
        origin_host_id="nodeA",
        issued_at=1000,
    )
    return {"envelope": envelope, "datoms": list(datoms)}


def current_attrs(conn, entity):
    return dict(conn.execute(
        "SELECT a, v FROM v_current WHERE e = ?", (entity,)
    ).fetchall())


class SnapshotProtocolTests(unittest.TestCase):
    def test_lagging_store_installs_snapshot_then_incremental_tail(self):
        ca, sa = make_node("nodeA")
        self.addCleanup(ca.close)
        cb, sb = make_node("nodeB")
        self.addCleanup(cb.close)

        entities = write_ops(sa, 1, 20, [])
        for op in ops_since(ca, 0):
            sb.apply_remote_op(op, actor="nodeA")
        self.assertEqual(cursor(cb), 20)

        write_ops(sa, 21, 50, entities)
        compact_store(ca, 30)
        with self.assertRaises(ResyncRequired) as blocked:
            ops_since(ca, 20)
        self.assertEqual((blocked.exception.cursor, blocked.exception.floor), (20, 30))

        snapshot = export50(sa, ca)
        envelope = snapshot["envelope"]
        self.assertEqual((envelope["floor_ord"], envelope["head_ord"]), (30, 50))
        self.assertEqual(envelope["datom_count"], 50)
        self.assertEqual(len(snapshot["datoms"]), 50)
        self.assertTrue(all(row["added"] is True for row in snapshot["datoms"]))
        self.assertEqual(
            snapshot["datoms"],
            sorted(snapshot["datoms"], key=lambda d: (d["e"], d["a"], d["v"], d["added"])),
        )

        result = sb.install_snapshot(
            snapshot,
            trusted_signers={SIGNER_DID},
            expected_plane="workspace",
            expected_plane_id="ws-alpha",
        )
        self.assertEqual(result["tx"], 50)
        self.assertEqual((result["floor_ord"], result["head_ord"]), (30, 50))
        self.assertEqual(head_ord(cb), 50)
        self.assertEqual(sb.head_ord(), 50)
        self.assertEqual(sb.floor_ord(), 30)
        self.assertEqual(compaction_floor(cb), 30)
        self.assertEqual(cursor(cb), 50)
        self.assertEqual(live_rows(cb), live_rows(ca))
        self.assertEqual(len(live_rows(cb)), 50)
        with self.assertRaises(ResyncRequired):
            ops_since(cb, 20)
        self.assertEqual(ops_since(cb, 30), [])  # the install marker is not a replayable origin op

        for ordinal in range(51, 61):
            sa.transact(
                [Change(e=entities[0], a="status", v=f"s{ordinal}")],
                wrapper="test",
            )
        tail = ops_since(ca, 50)
        self.assertEqual([op["origin_seq"] for op in tail], list(range(51, 61)))
        for op in tail:
            applied = sb.apply_remote_op(op, actor="nodeA")
            self.assertEqual(applied.refused, 0)
            self.assertEqual(applied.applied, len(op["datoms"]))
        self.assertEqual(live_rows(cb), live_rows(ca))
        self.assertEqual(head_ord(cb), 60)
        self.assertEqual(sb.head_ord(), 60)
        self.assertEqual(sb.view(entities[0])["status"], "s60")
        replay_tail = ops_since(cb, 30)
        self.assertEqual(len(replay_tail), 10)
        self.assertTrue(all(op["origin_actor"] == "nodeA" for op in replay_tail))

        redelivered = sb.apply_remote_op(tail[-1], actor="nodeA")
        self.assertEqual(redelivered.applied, 0)
        self.assertEqual(redelivered.dupes, len(tail[-1]["datoms"]))
        self.assertEqual(live_rows(cb), live_rows(ca))

    def test_fresh_store_installs_snapshot(self):
        ca, sa = make_node("nodeA")
        self.addCleanup(ca.close)
        cb, sb = make_node("nodeB")
        self.addCleanup(cb.close)
        write_ops(sa, 1, 50, [])
        compact_store(ca, 30)
        snapshot = export50(sa, ca)

        sb.install_snapshot(snapshot, trusted_signers={SIGNER_DID})
        self.assertEqual(live_rows(cb), live_rows(ca))
        self.assertEqual(head_ord(cb), 50)
        self.assertEqual(cursor(cb), 50)

    def signed_snapshot_pair(self):
        ca, sa = make_node("nodeA")
        self.addCleanup(ca.close)
        write_ops(sa, 1, 50, [])
        compact_store(ca, 30)
        return ca, sa, export50(sa, ca)

    def installed_store(self, snapshot):
        cb, sb = make_node("nodeB")
        self.addCleanup(cb.close)
        sb.install_snapshot(
            snapshot,
            trusted_signers={SIGNER_DID},
            expected_plane="workspace",
            expected_plane_id="ws-alpha",
        )
        return cb, sb

    def mutable_copy(self, snapshot):
        return {
            "envelope": dict(snapshot["envelope"]),
            "datoms": [dict(row) for row in snapshot["datoms"]],
        }

    def assert_fail_closed(self, store_conn, snapshot, **kwargs):
        before = db_fingerprint(store_conn)
        with self.assertRaises(SnapshotError):
            Store(store_conn).install_snapshot(snapshot, **kwargs)
        self.assertEqual(db_fingerprint(store_conn), before)

    def test_tampered_datom_fails_closed_and_leaves_store_untouched(self):
        _ca, _sa, snapshot = self.signed_snapshot_pair()
        cb, sb = self.installed_store(snapshot)
        bad = self.mutable_copy(snapshot)
        bad["datoms"][0]["v"] = "tampered-value"
        self.assert_fail_closed(cb, bad, trusted_signers={SIGNER_DID})

    def test_tampered_signature_fails_closed(self):
        _ca, _sa, snapshot = self.signed_snapshot_pair()
        cb, _sb = self.installed_store(snapshot)
        bad = self.mutable_copy(snapshot)
        sig = bad["envelope"]["sig"]
        bad["envelope"]["sig"] = ("A" if sig[0] != "A" else "B") + sig[1:]
        self.assert_fail_closed(cb, bad, trusted_signers={SIGNER_DID})

    def test_untrusted_signer_fails_closed(self):
        _ca, _sa, snapshot = self.signed_snapshot_pair()
        cb, _sb = self.installed_store(snapshot)
        wrong_signer = build_snapshot_envelope(
            OTHER_SEED,
            plane="workspace",
            plane_id="ws-alpha",
            floor_ord=snapshot["envelope"]["floor_ord"],
            head_ord=snapshot["envelope"]["head_ord"],
            datoms=snapshot["datoms"],
            origin_host_id="nodeA",
            issued_at=snapshot["envelope"]["issued_at"],
        )
        bad = {"envelope": wrong_signer, "datoms": snapshot["datoms"]}
        self.assert_fail_closed(cb, bad, trusted_signers={SIGNER_DID})

    def test_wrong_plane_or_plane_id_fails_closed(self):
        _ca, _sa, snapshot = self.signed_snapshot_pair()
        for kwargs in (
            {"expected_plane": "user"},
            {"expected_plane_id": "ws-beta"},
        ):
            with self.subTest(kwargs=kwargs):
                cb, _sb = self.installed_store(snapshot)
                self.assert_fail_closed(cb, snapshot, trusted_signers={SIGNER_DID}, **kwargs)

    def test_signed_unknown_or_retraction_state_rows_fail_closed(self):
        _ca, _sa, snapshot = self.signed_snapshot_pair()
        cb, _sb = self.installed_store(snapshot)
        env = snapshot["envelope"]
        for name, mutation in (
            ("unknown attr", lambda row: dict(row, a="missing:attr")),
            ("retraction", lambda row: dict(row, added=False)),
        ):
            with self.subTest(name=name):
                datoms = [dict(row) for row in snapshot["datoms"]]
                datoms[0] = mutation(datoms[0])
                bad_env = build_snapshot_envelope(
                    SIGNER_SEED,
                    plane="workspace",
                    plane_id="ws-alpha",
                    floor_ord=env["floor_ord"],
                    head_ord=env["head_ord"],
                    datoms=datoms,
                    origin_host_id="nodeA",
                    issued_at=env["issued_at"],
                )
                self.assert_fail_closed(
                    cb,
                    {"envelope": bad_env, "datoms": datoms},
                    trusted_signers={SIGNER_DID},
                )

    def test_compaction_floor_is_monotonic_and_head_bounded(self):
        ca, sa = make_node("nodeA")
        self.addCleanup(ca.close)
        write_ops(sa, 1, 50, [])
        compact_store(ca, 30)
        with self.assertRaises(ValueError):
            compact_store(ca, 29)
        with self.assertRaises(ValueError):
            compact_store(ca, 51)
        with self.assertRaises(ValueError):
            compact_store(ca, -1)
        self.assertEqual(compaction_floor(ca), 30)

    def test_downgrade_refused_unless_explicitly_allowed(self):
        ca, sa = make_node("nodeA")
        self.addCleanup(ca.close)
        entities = write_ops(sa, 1, 40, [])
        snap40 = export50(sa, ca)
        self.assertEqual(snap40["envelope"]["head_ord"], 40)
        write_ops(sa, 41, 50, entities)
        compact_store(ca, 30)
        snap50 = export50(sa, ca)

        cb, sb = self.installed_store(snap50)
        self.assertEqual(head_ord(cb), 50)
        before = db_fingerprint(cb)
        with self.assertRaises(SnapshotError):
            sb.install_snapshot(snap40, trusted_signers={SIGNER_DID})
        self.assertEqual(db_fingerprint(cb), before)

        result = sb.install_snapshot(
            snap40,
            trusted_signers={SIGNER_DID},
            allow_downgrade=True,
        )
        self.assertEqual(result["head_ord"], 40)
        self.assertEqual(head_ord(cb), 40)
        self.assertEqual(len(live_rows(cb)), 40)

        op41 = ops_since(ca, 40, limit=1)[0]
        applied = sb.apply_remote_op(op41, actor="nodeA")
        self.assertEqual(applied.refused, 0)
        self.assertGreater(head_ord(cb), 40)

    def test_same_head_reinstall_is_refused(self):
        conn = connect()
        self.addCleanup(conn.close)
        store = Store(conn)
        snapshot = signed_user_ws_snapshot([], head_ord=1)
        store.install_snapshot(snapshot, trusted_signers={SIGNER_DID})
        before = db_fingerprint(conn)
        with self.assertRaises(SnapshotError) as raised:
            store.install_snapshot(snapshot, trusted_signers={SIGNER_DID})
        self.assertIn("below or equal", str(raised.exception))
        self.assertEqual(db_fingerprint(conn), before)

    def test_user_ws_tombstone_survives_lower_epoch_active_snapshot(self):
        conn = connect()
        self.addCleanup(conn.close)
        ensure_user_ws_test_attrs(conn)
        entity = "user_ws:ws-alpha"
        write_user_ws_state(conn, entity, {
            "user_ws:workspace_id": "ws-alpha",
            "user_ws:status": "deleted",
            "user_ws:lifecycle_epoch": 1,
            "user_ws:deleted_at": "2026-12-25T00:00:00Z",
        })
        snapshot = signed_user_ws_snapshot(
            user_ws_snapshot_datoms(entity, status="active", epoch=0),
            head_ord=5,
        )

        Store(conn).install_snapshot(snapshot, trusted_signers={SIGNER_DID})

        current = current_attrs(conn, entity)
        self.assertEqual(current["user_ws:workspace_id"], "ws-alpha")
        self.assertEqual(current["user_ws:status"], "deleted")
        self.assertEqual(current["user_ws:lifecycle_epoch"], "1")
        self.assertEqual(current["user_ws:deleted_at"], "2026-12-25T00:00:00Z")

    def test_user_ws_higher_epoch_active_snapshot_restores_entity(self):
        conn = connect()
        self.addCleanup(conn.close)
        ensure_user_ws_test_attrs(conn)
        entity = "user_ws:ws-alpha"
        write_user_ws_state(conn, entity, {
            "user_ws:workspace_id": "ws-alpha",
            "user_ws:status": "deleted",
            "user_ws:lifecycle_epoch": 1,
            "user_ws:deleted_at": "2026-12-25T00:00:00Z",
        })
        snapshot = signed_user_ws_snapshot(
            user_ws_snapshot_datoms(entity, status="active", epoch=2),
            head_ord=5,
        )

        Store(conn).install_snapshot(snapshot, trusted_signers={SIGNER_DID})

        current = current_attrs(conn, entity)
        self.assertEqual(current["user_ws:workspace_id"], "ws-alpha")
        self.assertEqual(current["user_ws:status"], "active")
        self.assertEqual(current["user_ws:lifecycle_epoch"], "2")
        self.assertNotIn("user_ws:deleted_at", current)


if __name__ == "__main__":
    unittest.main()
