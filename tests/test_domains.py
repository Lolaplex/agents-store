"""Canonical sync-domain registry extraction."""
import ast
from pathlib import Path

import pytest

from agents_store import Change
from agents_store.db import connect
from agents_store.ingest import ingest, ops_since
from agents_store.store import Store
from agents_store.domains import (
    A2A_ATTRS,
    ALL_ATTRS,
    ARTIFACT_ATTRS,
    BOARD_ATTRS,
    FLEET_KEY_ATTRS,
    INBOX_ATTRS,
    MAP_ATTRS,
    MISSION_ATTRS,
    NEEDS_YOU_ATTRS,
    MIGRATE_ATTRS,
    MSG_ATTRS,
    NOTIF_ATTRS,
    NOTIF_PREF_ATTRS,
    SCHED_RUN_ATTRS,
    SIGNER_REV_ATTRS,
    STATE_ATTRS,
    UFILE_ATTRS,
    USER_DEVICE_ATTRS,
    USER_KEY_ATTRS,
    USER_SPECIALIST_ATTRS,
    USER_WS_ATTRS,
    WS_MEMBER_ATTRS,
    CHAT_MSG_ATTRS,
    CHAT_SESSION_ATTRS,
    ensure_domains,
)

_GROUPS = (
    MSG_ATTRS,
    MIGRATE_ATTRS,
    NOTIF_ATTRS,
    NOTIF_PREF_ATTRS,
    MAP_ATTRS,
    MISSION_ATTRS,
    BOARD_ATTRS,
    STATE_ATTRS,
    INBOX_ATTRS,
    UFILE_ATTRS,
    ARTIFACT_ATTRS,
    SCHED_RUN_ATTRS,
    A2A_ATTRS,
    SIGNER_REV_ATTRS,
    FLEET_KEY_ATTRS,
    NEEDS_YOU_ATTRS,
    USER_KEY_ATTRS,
    USER_DEVICE_ATTRS,
    USER_WS_ATTRS,
    WS_MEMBER_ATTRS,
    USER_SPECIALIST_ATTRS,
    CHAT_SESSION_ATTRS,
    CHAT_MSG_ATTRS,
)


def test_group_sizes_and_all_attrs_exact_union():
    assert len(MSG_ATTRS) == 29
    assert len(MIGRATE_ATTRS) == 20
    assert len(NOTIF_ATTRS) == 21
    assert len(NOTIF_PREF_ATTRS) == 5
    assert len(MAP_ATTRS) == 7
    assert len(MISSION_ATTRS) == 6
    assert len(NEEDS_YOU_ATTRS) == 1
    assert len(BOARD_ATTRS) == 1
    assert len(INBOX_ATTRS) == 2
    assert len(UFILE_ATTRS) == 9
    assert len(STATE_ATTRS) == 5
    assert len(ARTIFACT_ATTRS) == 4
    assert len(SCHED_RUN_ATTRS) == 7
    assert len(A2A_ATTRS) == 10
    assert len(SIGNER_REV_ATTRS) == 4
    assert len(FLEET_KEY_ATTRS) == 5
    assert len(USER_KEY_ATTRS) == 2
    assert len(USER_DEVICE_ATTRS) == 9
    assert len(USER_WS_ATTRS) == 7
    assert len(WS_MEMBER_ATTRS) == 6
    assert len(USER_SPECIALIST_ATTRS) == 7
    assert len(CHAT_SESSION_ATTRS) == 6
    assert len(CHAT_MSG_ATTRS) == 8
    names = [name for group in _GROUPS for name in group]
    assert len(names) == 181
    assert len(set(names)) == 181
    assert set(ALL_ATTRS) == set(names)


def test_attr_shapes_are_valid_and_syncable():
    for name, (value_type, cardinality) in ALL_ATTRS.items():
        assert isinstance(name, str) and name
        assert value_type in {"text", "instant", "int", "bool", "ref", "json"}
        assert cardinality in {"one", "many"}
        assert not name.lower().startswith(("local:", "secret:", "vault:", "host:"))


@pytest.mark.parametrize(
    "name,spec",
    [
        ("msg:session", ("text", "one")),
        ("session:deleted", ("bool", "one")),
        ("frame:retired", ("bool", "one")),
        ("persona:json", ("text", "one")),
        ("notif:read", ("bool", "one")),
        ("map:x", ("json", "one")),
        ("inbox:task", ("json", "one")),
        ("ufile:size", ("int", "one")),
        ("artifact:row", ("json", "one")),
        ("sched_run:fired_at", ("instant", "one")),
        ("a2a_msg:envelope", ("json", "one")),
        ("a2a_claim:envelope", ("json", "one")),
        ("signer_rev:after_ord", ("text", "one")),
        ("fleet_key:active", ("bool", "one")),
        ("user_key:did", ("text", "one")),
        ("mission:meta", ("json", "one")),
        ("mission:link", ("json", "many")),
        ("user_device:capabilities", ("json", "one")),
        ("user_device:paired_at", ("instant", "one")),
        ("user_ws:grant_sig", ("text", "one")),
        ("ws_member:updated_at", ("instant", "one")),
        ("user_specialist:enabled", ("bool", "one")),
        ("chat_session:telemetry", ("json", "one")),
        ("chat_msg:content", ("text", "one")),
    ],
)
def test_canonical_attr_representatives(name, spec):
    assert ALL_ATTRS[name] == spec


def test_ensure_domains_registers_all_attrs_idempotently(tmp_path):
    conn = connect(tmp_path / "store.db", check_same_thread=False)
    try:
        ensure_domains(conn)
        rows = {r[0]: r[1:] for r in conn.execute(
            "SELECT name, value_type, cardinality, syncable, doc FROM attr")}
        for name, (value_type, cardinality) in ALL_ATTRS.items():
            assert rows[name][:3] == (value_type, cardinality, 1)
        before = conn.execute("SELECT COUNT(*) FROM attr").fetchone()[0]
        ensure_domains(conn)
        assert conn.execute("SELECT COUNT(*) FROM attr").fetchone()[0] == before
    finally:
        conn.close()


def test_ensure_domains_does_not_overwrite_existing_registration(tmp_path):
    conn = connect(tmp_path / "store.db", check_same_thread=False)
    try:
        conn.execute(
            "INSERT INTO attr (name, value_type, cardinality, syncable, doc)"
            " VALUES ('a2a_msg:kind', 'text', 'one', 0, 'custom')"
        )
        ensure_domains(conn)
        row = conn.execute(
            "SELECT syncable, doc FROM attr WHERE name = 'a2a_msg:kind'").fetchone()
        assert row == (0, "custom")
    finally:
        conn.close()


def test_extracted_modules_have_no_upward_imports():
    forbidden = {"klanker", "agents_sync", "agents_relay", "agents_harness", "agents_workspace"}
    root = Path(__file__).resolve().parents[1] / "src" / "agents_store"
    for filename in ("domains.py", "a2a_store.py"):
        tree = ast.parse((root / filename).read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".", 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".", 1)[0])
        assert not (imported & forbidden), (filename, imported & forbidden)


def test_legacy_domain_provider_import_path_remains_compatible():
    import agents_store.domains.more as legacy_more
    import agents_store.domains.more_violations as legacy_violations
    from agents_store.domains import more_factory

    assert legacy_more.factory().name == "more"
    assert more_factory().name == "more"
    assert legacy_violations.more_violation_registry()


def test_own1_domain_schemas_exact():
    assert USER_DEVICE_ATTRS == {
        "user_device:device_id": ("text", "one"),
        "user_device:pubkey": ("text", "one"),
        "user_device:label": ("text", "one"),
        "user_device:capabilities": ("json", "one"),
        "user_device:status": ("text", "one"),
        "user_device:excluded_workspaces": ("json", "one"),
        "user_device:sync_mode": ("text", "one"),
        "user_device:paired_at": ("instant", "one"),
        "user_device:revoked_at": ("instant", "one"),
    }
    assert USER_WS_ATTRS == {
        "user_ws:workspace_id": ("text", "one"),
        "user_ws:role": ("text", "one"),
        "user_ws:hub_url": ("text", "one"),
        "user_ws:grant_sig": ("text", "one"),
        "user_ws:status": ("text", "one"),
        "user_ws:joined_at": ("instant", "one"),
        "user_ws:origin_host_id": ("text", "one"),
    }
    assert WS_MEMBER_ATTRS == {
        "ws_member:uid": ("text", "one"),
        "ws_member:role": ("text", "one"),
        "ws_member:granted_by": ("text", "one"),
        "ws_member:grant_sig": ("text", "one"),
        "ws_member:status": ("text", "one"),
        "ws_member:updated_at": ("instant", "one"),
    }
    assert USER_SPECIALIST_ATTRS == {
        "user_specialist:slug": ("text", "one"),
        "user_specialist:name": ("text", "one"),
        "user_specialist:role_prompt": ("text", "one"),
        "user_specialist:avatar": ("text", "one"),
        "user_specialist:model": ("text", "one"),
        "user_specialist:enabled": ("bool", "one"),
        "user_specialist:updated_at": ("instant", "one"),
    }
    assert CHAT_SESSION_ATTRS == {
        "chat_session:uid": ("text", "one"),
        "chat_session:workspace_id": ("text", "one"),
        "chat_session:session_id": ("text", "one"),
        "chat_session:ts": ("instant", "one"),
        "chat_session:model": ("text", "one"),
        "chat_session:telemetry": ("json", "one"),
    }
    assert CHAT_MSG_ATTRS == {
        "chat_msg:uid": ("text", "one"),
        "chat_msg:workspace_id": ("text", "one"),
        "chat_msg:session_id": ("text", "one"),
        "chat_msg:role": ("text", "one"),
        "chat_msg:content": ("text", "one"),
        "chat_msg:ts": ("instant", "one"),
        "chat_msg:model": ("text", "one"),
        "chat_msg:telemetry": ("json", "one"),
    }


def _own1_store(path):
    conn = connect(path, check_same_thread=False)
    ensure_domains(conn)
    return conn, Store(conn, "nodeA")


def _write_entity(store, entity, values):
    result = store.transact(
        [Change(e=None, a=a, v=v) for a, v in values.items()],
        wrapper="store",
        entity=entity,
    )
    assert result.entity == entity
    assert result.refusals == ()
    return result


def test_own1_roundtrip_store_writes_and_lifecycle_update(tmp_path):
    conn, store = _own1_store(tmp_path / "store.db")
    try:
        device = "user_device:own1-test-device"
        device_values = {
            "user_device:device_id": "dev-felixpc",
            "user_device:pubkey": "ed25519:device-public-key",
            "user_device:label": "FelixPC",
            "user_device:capabilities": {"compute": True, "filesystem": True},
            "user_device:status": "active",
            "user_device:excluded_workspaces": ["ws-private"],
            "user_device:sync_mode": "full",
            "user_device:paired_at": "2026-12-20T00:00:00Z",
        }
        _write_entity(store, device, device_values)
        assert store.view(device) == device_values

        store.transact(
            [
                Change(e=device, a="user_device:status", v="revoked"),
                Change(e=device, a="user_device:revoked_at", v="2026-12-20T01:00:00Z"),
            ],
            wrapper="store",
        )
        view = store.view(device)
        assert view["user_device:status"] == "revoked"
        assert view["user_device:revoked_at"] == "2026-12-20T01:00:00Z"
        assert any(
            d.a == "user_device:status" and d.v == "active" and not d.added
            for d in store.history(device)
        )

        user_ws = "user_ws:own1-test-catalog-entry"
        user_ws_values = {
            "user_ws:workspace_id": "ws-alpha",
            "user_ws:role": "owner",
            "user_ws:hub_url": "https://hub.example.test",
            "user_ws:grant_sig": "sig-workspace-grant",
            "user_ws:status": "active",
            "user_ws:joined_at": "2026-12-20T00:05:00Z",
        }
        _write_entity(store, user_ws, user_ws_values)
        assert store.view(user_ws) == user_ws_values

        member = "ws_member:own1-test-membership"
        member_values = {
            "ws_member:uid": "uid-alice",
            "ws_member:role": "owner",
            "ws_member:granted_by": "uid-alice",
            "ws_member:grant_sig": "sig-owner-grant",
            "ws_member:status": "active",
            "ws_member:updated_at": "2026-12-20T00:10:00Z",
        }
        _write_entity(store, member, member_values)
        assert store.view(member) == member_values

        specialist = "user_specialist:own1-test-specialist"
        specialist_values = {
            "user_specialist:slug": "researcher",
            "user_specialist:name": "Researcher",
            "user_specialist:role_prompt": "Research deeply and cite sources.",
            "user_specialist:avatar": "avatar:researcher",
            "user_specialist:model": "model-default",
            "user_specialist:enabled": True,
            "user_specialist:updated_at": "2026-12-20T00:15:00Z",
        }
        _write_entity(store, specialist, specialist_values)
        assert store.view(specialist) == specialist_values

        session = "chat_session:own1-test-session"
        session_values = {
            "chat_session:uid": "uid-alice",
            "chat_session:workspace_id": "ws-alpha",
            "chat_session:session_id": "ses-continuum-1",
            "chat_session:ts": "2026-12-20T00:20:00Z",
            "chat_session:model": "model-default",
            "chat_session:telemetry": {"turns": 2},
        }
        _write_entity(store, session, session_values)
        assert store.view(session) == session_values

        message = "chat_msg:own1-test-message"
        message_values = {
            "chat_msg:uid": "uid-alice",
            "chat_msg:workspace_id": "ws-alpha",
            "chat_msg:session_id": "ses-continuum-1",
            "chat_msg:role": "user",
            "chat_msg:content": "hello continuum",
            "chat_msg:ts": "2026-12-20T00:21:00Z",
            "chat_msg:model": "model-default",
            "chat_msg:telemetry": {"tokens_in": 3},
        }
        _write_entity(store, message, message_values)
        assert store.view(message) == message_values
    finally:
        conn.close()


@pytest.mark.parametrize(
    "attr,bad_value",
    [
        ("user_device:paired_at", "not-an-instant"),
        ("user_specialist:enabled", "yes"),
        ("chat_msg:telemetry", object()),
    ],
)
def test_own1_value_validation_refuses_bad_types(tmp_path, attr, bad_value):
    conn, store = _own1_store(tmp_path / "store.db")
    try:
        seed = _write_entity(store, "user_device:validation-target", {
            "user_device:device_id": "dev-validation",
        })
        result = store.transact(
            [Change(e=seed.entity, a=attr, v=bad_value)],
            wrapper="store",
        )
        assert [r.reason for r in result.refusals] == ["bad_value"]
        assert attr not in store.view(seed.entity)
    finally:
        conn.close()


def test_own1_opsync_roundtrip_preserves_wire_values(tmp_path):
    src_conn, src_store = _own1_store(tmp_path / "source.db")
    dst_conn, dst_store = _own1_store(tmp_path / "destination.db")
    try:
        entity = "msg:own1-synced-message"
        values = {
            "msg:session": "ses-continuum-1",
            "msg:role": "assistant",
            "msg:text": "synced reply",
            "msg:ts": "2026-12-20T00:30:00Z",
            "msg:memory_context": {"items": 7, "trace": {"span": "turn-1"}},
        }
        _write_entity(src_store, entity, values)
        ops = ops_since(src_conn, 0)
        assert any(d["a"] == "msg:memory_context" for op in ops for d in op["datoms"])
        for op in ops:
            result = ingest(
                dst_conn,
                op["origin_actor"] or "nodeA",
                op["origin_seq"],
                op["hlc"],
                [(d["e"], d["a"], d["v"], d["added"]) for d in op["datoms"]],
                op=op["op"],
                note=op["note"],
            )
            assert result.refused == 0
        assert dst_store.view(entity) == values
    finally:
        src_conn.close()
        dst_conn.close()


def test_chat_owner_reaches_a_device_that_never_wrote_one(tmp_path):
    here = connect(tmp_path / "here.db")
    there = connect(tmp_path / "there.db")
    try:
        ensure_domains(here)
        ensure_domains(there)
        ingest(here, "dev", 1, "0000000000001.00000.dev",
               [("session:s1", "session:uid", "u_1", True)])
        ops = ops_since(here, 0)
        assert ops
        for op in ops:
            result = ingest(there, "dev", op["origin_seq"], op["hlc"],
                            [(d["e"], d["a"], d["v"], d["added"]) for d in op["datoms"]],
                            op=op["op"], note=op["note"])
            assert result.refused == 0
        assert there.execute(
            "SELECT v FROM v_current WHERE a = 'session:uid'").fetchall() == [("u_1",)]
    finally:
        here.close()
        there.close()
