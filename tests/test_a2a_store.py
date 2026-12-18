"""Append-only signed A2A store lane, fencing, projection, and sync."""
import copy
import json

import pytest
from agents_store.db import connect
from agents_store.ingest import cursor, ingest, ops_since
from agents_wire._keys import did_from_secret
from agents_wire.a2a import (A2AWireError, sign_a2a_claim,
                             sign_a2a_message)

from agents_wire.origin import local_origin_prefixes

from agents_store import a2a_store
from agents_store.a2a_store import (append_a2a_message, project_a2a_threads,
                               record_a2a_claim)
from agents_store.domains import A2A_ATTRS, ensure_domains

SEED_A = bytes(range(32))
SEED_B = bytes(range(32, 64))
DID_A = did_from_secret(SEED_A)
DID_B = did_from_secret(SEED_B)
WS = "ws-a2a"
NONCE = "0123456789abcdef"


def endpoint(persona, *, host_id=None, ws_id=WS, did=None):
    return {
        "did": did,
        "host_id": host_id if host_id is not None else f"host-{persona.lower()}",
        "ws_id": ws_id,
        "persona": persona,
    }


def msg(seed=SEED_A, *, persona="A", target="B", **overrides):
    kwargs = {
        "message_id": f"msg-{persona.lower()}-1",
        "conversation_id": "conv-1",
        "root_task_id": "root-1",
        "parent_message_id": None,
        "kind": "request",
        "sender": endpoint(persona),
        "to": endpoint(target),
        "budget": {"max_messages": 6, "max_fanout": 3},
        "idempotency_key": f"idem-{persona.lower()}-1",
        "issued_at": 1_000,
        "expires_at": 1_300,
        "nonce": NONCE,
        "payload": {"subject": "a2a subject", "text": "hello"},
    }
    kwargs.update(overrides)
    return sign_a2a_message(seed, **kwargs)


def child(parent, seed=SEED_B, *, persona="B", target="A", kind="reply", **overrides):
    kwargs = {
        "message_id": f"msg-{kind}-{persona.lower()}",
        "parent_message_id": parent["message_id"],
        "kind": kind,
        "sender": endpoint(persona),
        "to": endpoint(target),
        "lineage": parent["lineage"] + [f"{persona}@{WS}"],
        "hop_count": parent["hop_count"] + 1,
        "idempotency_key": f"idem-{kind}-{persona.lower()}",
        "issued_at": 1_010,
    }
    kwargs.update(overrides)
    return msg(seed, persona=persona, target=target, **kwargs)


def claim(seed=SEED_A, **overrides):
    kwargs = {
        "claim_id": "claim-1",
        "message_id": "msg-a-1",
        "ws_id": WS,
        "persona": "A",
        "claimer_device_id": "device-a",
        "fence_token": 1,
        "lease_sec": 20,
        "issued_at": 1_000,
        "nonce": NONCE,
    }
    kwargs.update(overrides)
    return sign_a2a_claim(seed, **kwargs)


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "store.db", check_same_thread=False)
    ensure_domains(c)
    yield c
    c.close()


def test_a2a_attrs_registered(conn):
    attrs = {r[0] for r in conn.execute("SELECT name FROM attr")}
    assert set(A2A_ATTRS) <= attrs
    assert len(A2A_ATTRS) == 10


def test_append_message_write_once_and_idempotency(conn):
    env = msg()
    first = append_a2a_message(conn, env, now=1_010, trusted_signers={DID_A})
    assert first["created"] is True
    again = append_a2a_message(conn, env, now=1_010, trusted_signers={DID_A})
    assert again == {"created": False, "message_id": env["message_id"],
                     "entity": f"a2a_msg:{env['message_id']}", "idempotent": True}

    same_key_different_id = msg(message_id="msg-other", idempotency_key=env["idempotency_key"])
    deduped = append_a2a_message(conn, same_key_different_id, now=1_010,
                                 trusted_signers={DID_A})
    assert deduped["created"] is False
    assert deduped["message_id"] == env["message_id"]

    replacement = msg(nonce="abcdef0123456789", payload={"subject": "a2a subject", "text": "different"})
    with pytest.raises(A2AWireError, match="write_once_conflict"):
        append_a2a_message(conn, replacement, now=1_010, trusted_signers={DID_A})


def test_transition_cycle_hop_and_budget_fail_closed(conn, tmp_path):
    root = msg()
    append_a2a_message(conn, root, now=1_010, trusted_signers={DID_A})

    bad_hop = child(root, kind="request", target="C", message_id="msg-bad-hop",
                    hop_count=root["hop_count"] + 2)
    with pytest.raises(A2AWireError):
        append_a2a_message(conn, bad_hop, now=1_020, trusted_signers={DID_B})

    valid_child = child(root, kind="request", target="C", message_id="msg-valid-child")
    cycle = copy.deepcopy(valid_child)
    cycle["to"] = endpoint("A")
    from agents_wire.a2a import validate_a2a_transition
    with pytest.raises(A2AWireError):
        validate_a2a_transition(root, cycle, conversation_msg_count=1,
                                parent_fanout_count=0)

    tight = msg(message_id="msg-tight", idempotency_key="idem-tight",
                budget={"max_messages": 1, "max_fanout": 3})
    c2 = connect(tmp_path / "budget.db", check_same_thread=False)
    try:
        ensure_domains(c2)
        # A fresh root with a one-message budget cannot admit any child.
        append_a2a_message(c2, tight, now=1_010, trusted_signers={DID_A})
        over_budget = child(tight, kind="request", target="C", message_id="msg-over-budget")
        with pytest.raises(A2AWireError):
            append_a2a_message(c2, over_budget, now=1_020, trusted_signers={DID_B})
    finally:
        c2.close()


def test_claim_update_expiry_and_split_brain_winner(conn):
    original = claim()
    out = record_a2a_claim(conn, original, now=1_001, trusted_signers={DID_A})
    assert out["created"] is True
    done = record_a2a_claim(conn, original, state="done", result_msg_id="msg-result",
                            now=1_001, trusted_signers={DID_A})
    assert done["state"] == "done"
    row = conn.execute(
        "SELECT v FROM v_current WHERE e='a2a_claim:msg-a-1' AND a='a2a_claim:state'"
    ).fetchone()
    assert row[0] == "done"

    loser = claim(seed=SEED_B, claim_id="claim-b", message_id="msg-split",
                  claimer_device_id="device-b")
    winner = claim(claim_id="claim-a", message_id="msg-split",
                   claimer_device_id="device-a")
    record_a2a_claim(conn, loser, now=1_001, trusted_signers={DID_B})
    converged = record_a2a_claim(conn, winner, now=1_001, trusted_signers={DID_A})
    assert converged["created"] is True
    with pytest.raises(A2AWireError, match="claim_fenced"):
        record_a2a_claim(conn, loser, now=1_001, trusted_signers={DID_B})

    expired = claim(claim_id="claim-old", message_id="msg-expire", lease_sec=5)
    record_a2a_claim(conn, expired, now=1_001, trusted_signers={DID_A})
    higher = claim(seed=SEED_B, claim_id="claim-new", message_id="msg-expire",
                   claimer_device_id="device-b", fence_token=2,
                   lease_sec=20, issued_at=1_010)
    fenced = record_a2a_claim(conn, higher, now=1_010, trusted_signers={DID_B})
    assert fenced["created"] is True


def _pump(src, dst, node, highwater):
    ensure_domains(dst)
    key = id(src)
    since = highwater.get(key, 0)
    rows = ops_since(src, since, origin_only=True,
                     local_origins=local_origin_prefixes(node))
    for op in rows:
        datoms = [(d["e"], d["a"], d["v"], bool(d["added"])) for d in op["datoms"]]
        res = ingest(dst, op["origin_actor"], int(op["origin_seq"]), op["hlc"], datoms)
        assert res.refused == 0
    highwater[key] = cursor(src)


def test_two_host_concurrent_reply_and_ack_sync_zero_lww(tmp_path, monkeypatch):
    conn_a = connect(tmp_path / "a.db", check_same_thread=False)
    conn_b = connect(tmp_path / "b.db", check_same_thread=False)
    try:
        ensure_domains(conn_a)
        ensure_domains(conn_b)
        highwater = {}
        monkeypatch.setattr(a2a_store, "local_node_id", lambda: "node-a")
        root = msg()
        append_a2a_message(conn_a, root, now=1_010, trusted_signers={DID_A})
        _pump(conn_a, conn_b, "node-a", highwater)

        # Host B writes a reply while host A concurrently writes an ack;
        # neither has seen the other's tx yet.
        monkeypatch.setattr(a2a_store, "local_node_id", lambda: "node-b")
        reply = child(root, SEED_B, kind="reply", message_id="msg-b-reply",
                      persona="B", target="A")
        append_a2a_message(conn_b, reply, now=1_020, trusted_signers={DID_B})
        monkeypatch.setattr(a2a_store, "local_node_id", lambda: "node-a")
        ack = child(root, SEED_A, kind="ack", message_id="msg-a-ack",
                    persona="A", target="B")
        append_a2a_message(conn_a, ack, now=1_020, trusted_signers={DID_A})

        _pump(conn_b, conn_a, "node-b", highwater)
        _pump(conn_a, conn_b, "node-a", highwater)

        for side in (conn_a, conn_b):
            threads = project_a2a_threads(side)
            assert len(threads) == 1
            ids = {m["message_id"] for m in threads[0]["messages"]}
            assert ids == {root["message_id"], "msg-b-reply", "msg-a-ack"}
            count = side.execute(
                "SELECT COUNT(DISTINCT e) FROM v_current WHERE e LIKE 'a2a_msg:%'"
            ).fetchone()[0]
            assert count == 3
    finally:
        conn_a.close()
        conn_b.close()


def test_projection_shape_and_legacy_merge(conn):
    env = msg()
    append_a2a_message(conn, env, now=1_010, trusted_signers={DID_A})
    record_a2a_claim(conn, claim(), now=1_001, trusted_signers={DID_A})
    rows = project_a2a_threads(conn, legacy_inbox_rows=[{"conversation_id": "legacy", "subject": "old"}])
    assert len(rows) == 2
    thread = rows[0]
    assert thread["legacy"] is False
    for key in ("conversation_id", "root_task_id", "messages", "latest_claim", "status",
                "hop_count", "max_hops", "from_persona", "to_persona", "subject", "updated_at"):
        assert key in thread
    assert thread["latest_claim"]["state"] == "claimed"
    assert rows[1]["legacy"] is True


@pytest.fixture(autouse=True)
def isolated_host_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTS_HOST_DIR", str(tmp_path / "host"))


def test_actor_shape_is_byte_exact():
    assert a2a_store.actor("relay", "node-a", "a2a:worker") == "relay@node-a:a2a:worker"
    assert a2a_store.actor("kind", "n", "x y:z") == "kind@n:x y:z"


def test_next_seq_continues_actor_highwater(conn):
    env = msg()
    out = append_a2a_message(conn, env, now=1_010, trusted_signers={DID_A})
    row = conn.execute("SELECT origin_actor, origin_seq FROM tx WHERE id = ?", (out["tx"],)).fetchone()
    assert row is not None
    assert a2a_store.next_seq(conn, row[0]) == row[1] + 1
    assert a2a_store.next_seq(conn, "relay@node-a:a2a:never") == 1


def test_local_node_id_reads_configured_host_id(tmp_path, monkeypatch):
    host = tmp_path / "configured-host"
    host.mkdir()
    (host / "agents.json").write_text('{"host_id":" host-configured "}', encoding="utf-8")
    monkeypatch.setenv("AGENTS_HOST_DIR", str(host))
    assert a2a_store.local_node_id() == "host-configured"


def test_local_node_id_mints_and_persists_host_id(tmp_path, monkeypatch):
    host = tmp_path / "minted-host"
    monkeypatch.setenv("AGENTS_HOST_DIR", str(host))
    first = a2a_store.local_node_id()
    assert first.startswith("host_")
    assert len(first) == len("host_") + 32
    assert a2a_store.local_node_id() == first
    assert json.loads((host / "agents.json").read_text(encoding="utf-8"))["host_id"] == first


def test_local_node_id_derives_host_key_did(tmp_path, monkeypatch):
    from agents_wire._keys import ed25519_public_from_seed

    host = tmp_path / "key-host"
    keys = host / "keys"
    keys.mkdir(parents=True)
    seed = bytes(range(32))
    (keys / "host.ed25519").write_bytes(seed + ed25519_public_from_seed(seed))
    monkeypatch.setenv("AGENTS_HOST_DIR", str(host))
    assert a2a_store.local_node_id() == DID_A
    assert not (host / "agents.json").exists()


def test_conn_adapter_accepts_conn_wrapper_and_rejects_bad_store(conn):
    class Wrapper:
        pass

    wrapper = Wrapper()
    wrapper.conn = conn
    assert a2a_store._conn(wrapper) is conn
    assert a2a_store._conn(conn) is conn
    with pytest.raises(TypeError, match="sqlite connection"):
        a2a_store._conn(object())


def test_missing_parent_and_invalid_claim_state_roll_back_atomically(conn):
    root = msg()
    orphan = child(root, message_id="msg-orphan")
    tx_before = conn.execute("SELECT COUNT(*) FROM tx").fetchone()[0]
    datom_before = conn.execute("SELECT COUNT(*) FROM datom").fetchone()[0]
    with pytest.raises(A2AWireError, match="missing_parent"):
        append_a2a_message(conn, orphan, now=1_020, trusted_signers={DID_B})
    with pytest.raises(A2AWireError, match="bad_claim_state"):
        record_a2a_claim(conn, claim(), state="bogus", now=1_001, trusted_signers={DID_A})
    assert conn.execute("SELECT COUNT(*) FROM tx").fetchone()[0] == tx_before
    assert conn.execute("SELECT COUNT(*) FROM datom").fetchone()[0] == datom_before


def test_claim_exact_redelivery_is_idempotent(conn):
    original = claim()
    first = record_a2a_claim(conn, original, now=1_001, trusted_signers={DID_A})
    tx_count = conn.execute("SELECT COUNT(*) FROM tx").fetchone()[0]
    again = record_a2a_claim(conn, original, now=1_001, trusted_signers={DID_A})
    assert again == {"created": False, "message_id": original["message_id"],
                     "entity": f"a2a_claim:{original['message_id']}",
                     "state": "claimed", "idempotent": True}
    assert first["created"] is True
    assert conn.execute("SELECT COUNT(*) FROM tx").fetchone()[0] == tx_count


def test_append_inside_existing_transaction_does_not_commit_outer(conn):
    env = msg()
    conn.execute("BEGIN IMMEDIATE")
    try:
        out = append_a2a_message(conn, env, now=1_010, trusted_signers={DID_A})
        assert out["created"] is True
        assert conn.in_transaction
    finally:
        conn.execute("ROLLBACK")
    assert conn.execute("SELECT COUNT(*) FROM datom WHERE e = ?", (out["entity"],)).fetchone()[0] == 0


def test_secret_bytes_matches_key_file_length_precedence():
    seed_nl = b"s" * 31 + b"\n"
    assert a2a_store._secret_bytes(seed_nl) == seed_nl
    seed = b"s" * 32
    assert a2a_store._secret_bytes(seed + b"\r\n") == seed
    raw64 = bytes(range(64))
    assert a2a_store._secret_bytes(raw64) == raw64
    assert a2a_store._secret_bytes(raw64.hex().encode()) == raw64
    assert a2a_store._secret_bytes(b"bad") is None
