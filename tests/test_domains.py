"""Canonical sync-domain registry extraction."""
import ast
from pathlib import Path

import pytest

from agents_store.db import connect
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
    USER_KEY_ATTRS,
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
)


def test_group_sizes_and_all_attrs_exact_union():
    assert len(MSG_ATTRS) == 28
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
    names = [name for group in _GROUPS for name in group]
    assert len(names) == 137
    assert len(set(names)) == 137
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
