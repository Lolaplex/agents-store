"""Shared store.db schema registry: every attr a remote op may carry.

``ingest`` refuses unknown attrs, so hub AND spokes must register the
full domain set before any sync or import runs — otherwise migrated
``persona:*``/``cfg:*``/``mem:*`` datoms die as ``unknown_attr``
refusals on the receiving host. ``ensure_domains`` is the one call that
guarantees that; projectors and importers share this
one registry.
"""
from __future__ import annotations

from importlib import import_module
from pathlib import Path

# ``agents_store.domains`` was already the public import path of the domain
# provider package when the canonical sync registry landed here. Keep those
# submodule imports working without letting the provider package shadow this
# module: domain implementations now physically live in ``domain_providers``.
__path__ = [str(Path(__file__).with_name("domain_providers"))]

__all__ = [
    "MSG_ATTRS",
    "MIGRATE_ATTRS",
    "NOTIF_ATTRS",
    "NOTIF_PREF_ATTRS",
    "MAP_ATTRS",
    "BOARD_ATTRS",
    "INBOX_ATTRS",
    "UFILE_ATTRS",
    "STATE_ATTRS",
    "ARTIFACT_ATTRS",
    "SCHED_RUN_ATTRS",
    "A2A_ATTRS",
    "SIGNER_REV_ATTRS",
    "MISSION_ATTRS",
    "FLEET_KEY_ATTRS",
    "USER_KEY_ATTRS",
    "USER_DEVICE_ATTRS",
    "USER_WS_ATTRS",
    "WS_MEMBER_ATTRS",
    "USER_SPECIALIST_ATTRS",
    "CHAT_SESSION_ATTRS",
    "CHAT_MSG_ATTRS",
    "ALL_ATTRS",
    "ensure_domains",
    "more_factory",
]


def __getattr__(name: str):
    if name == "more_factory":
        return import_module(f"{__name__}.more").factory
    raise AttributeError(name)


MSG_ATTRS = {
    "msg:session": ("text", "one"),
    "msg:role": ("text", "one"),
    "msg:text": ("text", "one"),
    "msg:ts": ("instant", "one"),
    "msg:host": ("text", "one"),
    "msg:memory_context": ("json", "one"),
    "msg:persona": ("text", "one"),
    "msg:user": ("text", "one"),
    # display name of the human actor (room sessions): msg:user stays the
    # portable alias; user_name is what UI and prompts render.
    "msg:user_name": ("text", "one"),
    "msg:frame_id": ("text", "one"),
    "msg:deleted": ("bool", "one"),
    # room binding: a session carrying conversation is a durable room —
    # one record per channel, shared by every participant.
    "session:conversation": ("text", "one"),
    # session binding state (klanker#136) -- slow fields only; the run
    # lock itself lives in hub leases, never in the log.
    "session:host": ("text", "one"),
    "session:memory_context": ("json", "one"),
    "session:branch": ("text", "one"),
    "session:repo": ("text", "one"),
    "session:wip_unpushed": ("bool", "one"),
    # projection-maintained summary: title = earliest live user message,
    # last_active = newest live message ts (maintained by _refresh_session).
    "session:title": ("text", "one"),
    "session:last_active": ("instant", "one"),
    # origin channel (telegram/discord/web/local) — projected sessions
    # keep their platform so peers can badge and group them; local
    # records carry channel on the session file, synced-only rows do not.
    "session:channel": ("text", "one"),
    # owner of the chat, written by the relay with the first turn.
    "session:uid": ("text", "one"),
    # session tombstone (agents-relay#45): written via the same ingest
    # path by relay storeproj; without this registration replicated
    # deletion datoms die as unknown_attr refusals on every peer, so a
    # deleted session resurrected on hub/spoke copies (klanker w20b).
    "session:deleted": ("bool", "one"),
    # coverage frames (/undo /retry /compress): a frame entity marks every
    # msg in its summarized_from span deleted and retires covered frames,
    # so undone/superseded turns never resurrect on a synced peer.
    "frame:session": ("text", "one"),
    "frame:kind": ("text", "one"),
    "frame:first_ts": ("instant", "one"),
    "frame:last_ts": ("instant", "one"),
    "frame:ts": ("instant", "one"),
    "frame:host": ("text", "one"),
    "frame:retired": ("bool", "one"),
}

# migrate --to-store domain: file domains folded into datoms (klanker#143,
# frontier #19). Entities ``persona:<id>``, ``cfg:<key>``, ``mem:<slug>``.
MIGRATE_ATTRS = {
    "persona:id": ("text", "one"),
    "persona:name": ("text", "one"),
    "persona:json": ("text", "one"),
    # Chosen look and uploaded picture. The relay manifest does not
    # carry these. The record lives on the host store; a mirror in the
    # workspace store lets a peer receive the same text value.
    "persona:face": ("text", "one"),
    # First-launch progress for one user. Canonical state lives in the
    # user-plane store; the attr remains registered here so legacy host and
    # workspace mirrors can be read/adopted without ingest refusals.
    "user:id": ("text", "one"),
    "user:onboarding": ("text", "one"),
    # live persona projection (W15-03): canonical non-secret fields
    # synced between hosts; persona:archived is the restorable lifecycle
    # state, persona:deleted is the hard-delete tombstone.
    "persona:role": ("text", "one"),
    "persona:prompt": ("text", "one"),
    "persona:model": ("text", "one"),
    "persona:provider": ("text", "one"),
    "persona:archived": ("bool", "one"),
    "persona:deleted": ("bool", "one"),
    "cfg:key": ("text", "one"),
    "cfg:value": ("text", "one"),
    "cfg:key_env": ("text", "one"),
    "mem:file": ("text", "one"),
    "mem:title": ("text", "one"),
    "mem:text": ("text", "one"),
    # host that imported this entity from its on-disk memory/ tree; the
    # deleted-file retraction only touches entities it owns (klanker#155)
    "mem:host": ("text", "one"),
    # user-split resurrection guard: presence of this attr on the
    # ``migration:user-split`` entity means split-shaped memory paths are inert in
    # this workspace store forever. The value is a plain marker ("1"), not
    # a timestamp; the datom's own ord supplies ordering.
    "meta:epoch": ("text", "one"),
}

# Unified notification projection (klanker#203/#221). Entity shape is
# ``notif:<id>``; values are text-encoded because the op log is transport
# canonical. ``notif:ts`` is the UTC epoch float as a string.
NOTIF_ATTRS = {
    "notif:id": ("text", "one"),
    "notif:type": ("text", "one"),
    "notif:severity": ("text", "one"),
    "notif:title": ("text", "one"),
    "notif:body": ("text", "one"),
    "notif:url": ("text", "one"),
    "notif:workspace": ("text", "one"),
    # ``user`` rides the owner user-plane store; ``workspace`` rides the
    # workspace op log. Legacy rows without this attr mean ``workspace``.
    "notif:scope": ("text", "one"),
    "notif:persona": ("text", "one"),
    "notif:session": ("text", "one"),
    "notif:source": ("text", "one"),
    "notif:ref_id": ("text", "one"),
    "notif:dedupe_key": ("text", "one"),
    "notif:ts": ("text", "one"),
    "notif:created_at": ("text", "one"),
    "notif:read": ("bool", "one"),
    "notif:read_at": ("text", "one"),
    "notif:dismissed": ("bool", "one"),
    "notif:dismissed_at": ("text", "one"),
    "notif:resolved_at": ("text", "one"),
    "notif:origin_host": ("text", "one"),
}

# Portable notification preferences (klanker#242). Exactly one canonical
# entity, ``notif_pref:user_prefs``, carries the user-level category matrix
# and quiet hours. Host-local channel master switches, targets, bot tokens,
# webhook URLs, VAPID keys, and vault material are outside this schema.
NOTIF_PREF_ATTRS = {
    "notif_pref:key": ("text", "one"),
    "notif_pref:categories_json": ("text", "one"),
    "notif_pref:quiet_hours_json": ("text", "one"),
    "notif_pref:updated_at": ("text", "one"),
    "notif_pref:origin_host": ("text", "one"),
}

# Workshop map projection (klanker-workshop §2.2): one node = one
# ``map:<id>`` entity. Placement is a synced datom set so every share peer
# renders the same map; unplace is a restorable ``map:archived`` tombstone,
# never a physical delete. ``map:x``/``map:y`` are ``json``-typed so both
# integer grid slots and fractional canvas positions validate on the wire.
MAP_ATTRS = {
    "map:id": ("text", "one"),
    "map:kind": ("text", "one"),
    "map:ref": ("ref", "one"),
    "map:x": ("json", "one"),
    "map:y": ("json", "one"),
    "map:dock": ("text", "one"),
    "map:archived": ("bool", "one"),
}

# Board overlay pin (klanker-workshop §6): ``board:project`` asserted on
# the ``ws:<id>`` entity pins a lolaplex-board project id to the workspace
# as a synced attr — the pin travels with the datom log, the bearer never
# does (mediation mints in-process tickets instead).
BOARD_ATTRS = {
    "board:project": ("text", "one"),
}

# Inbox/handoff projection (board #275). A task is mutable and multi-field,
# so the whole task travels as ONE JSON blob per transaction — never as
# per-field inbox:status/inbox:owner/... attrs, which v_current would
# interleave across concurrent writes. Writer provenance stays in the op's
# origin actor; the only other attr is the lifecycle tombstone.
INBOX_ATTRS = {
    "inbox:task": ("json", "one"),
    "inbox:deleted": ("bool", "one"),
}

# Generalized file-collection projection (board #277). One entity is one
# domain-relative file: ``ufile:<domain>/<posix-path>``. Every live write
# carries the complete content+meta facet set in one transaction so v_current
# cannot interleave two versions of the same file; ``ufile:deleted`` is the
# tombstone facet and is asserted false on every live write. ``ufile:host``
# is the host whose source-file projection owns the current version.
UFILE_ATTRS = {
    "ufile:domain": ("text", "one"),
    "ufile:path": ("text", "one"),
    "ufile:host": ("text", "one"),
    "ufile:content": ("text", "one"),
    "ufile:encoding": ("text", "one"),
    "ufile:sha256": ("text", "one"),
    "ufile:size": ("int", "one"),
    "ufile:mtime_ms": ("int", "one"),
    "ufile:deleted": ("bool", "one"),
}

# abi/v1 ``state.*`` synced-store projection (maintainer chrome-state
# ruling): one ``state:<scope>/<key>`` entity per (scope, key) where the
# scope is ``"workspace"`` or a plugin id. ``state:value``/``state:rev``
# carry the JSON-encoded value and the optimistic-concurrency revision;
# ``state:deleted`` is the restorable tombstone reserved for a future
# state.del verb — reads treat it as absent.  Per-device keys are never
# datoms at all: the ``dev:`` key prefix is bound to the ``local-ui``
# class, so device state stays in the never-synced ``<ws>/.local/`` pile.
STATE_ATTRS = {
    "state:scope": ("text", "one"),
    "state:key": ("text", "one"),
    "state:value": ("json", "one"),
    "state:rev": ("int", "one"),
    "state:deleted": ("bool", "one"),
}

# Artifact-index projection (klanker#278).  One artifact = one mutable
# metadata blob; payload bytes never enter the datom log and are fetched
# on demand through the content-addressed blob lane.  Keeping the whole
# row in one json attr follows the inbox:task concurrency rule exactly:
# v_current must never interleave half of one host's metadata update with
# half of another host's update.
ARTIFACT_ATTRS = {
    "artifact:id": ("text", "one"),
    "artifact:row": ("json", "one"),
    # klanker#293 tombstone lane: artifact:host names the owning/producing
    # node so exactly one host may retract a vanished index row, and
    # artifact:deleted is the durable tombstone flag — same deleted-flag
    # pattern as the ufile lane (ufile:host / ufile:deleted).
    "artifact:host": ("text", "one"),
    "artifact:deleted": ("bool", "one"),
}

SCHED_RUN_ATTRS = {
    # klanker#317 hub-fires-display-everywhere: the execution owner writes
    # one result entity per firing; every synced peer renders routine run
    # history from its own replica.
    "sched_run:name": ("text", "one"),
    "sched_run:status": ("text", "one"),
    "sched_run:reply_summary": ("text", "one"),
    "sched_run:fired_at": ("instant", "one"),
    "sched_run:fired_by": ("text", "one"),
    "sched_run:one_shot": ("bool", "one"),
    "sched_run:minute": ("text", "one"),
}


# Signed inter-persona/inter-klanker lane (card #347). Envelopes are
# immutable signed JSON facts; flat attrs are query facets only.
A2A_ATTRS = {
    "a2a_msg:envelope": ("json", "one"),
    "a2a_msg:conversation_id": ("text", "one"),
    "a2a_msg:root_task_id": ("text", "one"),
    "a2a_msg:to_persona": ("text", "one"),
    "a2a_msg:from_persona": ("text", "one"),
    "a2a_msg:kind": ("text", "one"),
    "a2a_claim:envelope": ("json", "one"),
    "a2a_claim:state": ("text", "one"),
    "a2a_claim:result_msg_id": ("text", "one"),
    "a2a_claim:error": ("text", "one"),
}

SIGNER_REV_ATTRS = {
    # klanker#332 (DID-D4): owner-authored signer revocation. One entity per
    # revoked did:key; ops signed by that key with hlc > after_ord refuse
    # fleet-wide, pre-cutoff history stays valid (no history rewrite).
    "signer_rev:did": ("text", "one"),
    "signer_rev:after_ord": ("text", "one"),
    "signer_rev:revoked_by": ("text", "one"),
    "signer_rev:reason": ("text", "one"),
}

FLEET_KEY_ATTRS = {
    # klanker#339: Hub-published fleet pubkey directory so spokes can pin
    # trusted signers and verify privileged-op authority locally without
    # direct access to the hub's devices.json.
    "fleet_key:did": ("text", "one"),
    "fleet_key:device_id": ("text", "one"),
    "fleet_key:role": ("text", "one"),
    "fleet_key:host_id": ("text", "one"),
    "fleet_key:active": ("bool", "one"),
}

MISSION_ATTRS = {
    # klanker#390 (MISSION-1): durable curated project layer. One mission =
    # one ``mission:<id>`` entity. ``mission:meta``/``mission:summary`` are
    # one-blob JSON facts (same concurrency rule as inbox:task — v_current
    # must never interleave two writers' halves); participants, milestones
    # and links are cardinality-many items that carry their own ids inside
    # the value so manual correction ops (merge/split/move_link) can
    # retract exactly one item. All correction ops are non-destructive:
    # dismissed/merged missions keep every datom in the append-only log.
    "mission:meta": ("json", "one"),
    "mission:summary": ("json", "one"),
    "mission:participant": ("text", "many"),
    "mission:milestone": ("json", "many"),
    "mission:link": ("json", "many"),
    # klanker#396 (MISSION-2): per-mission outcome budgets. One json blob on
    # the mission entity: {token_budget, time_budget_s, max_parallel_children,
    # stop_condition, spent_tokens, elapsed_s, paused, paused_reason}. Writers
    # update the blob atomically so spend accounting never interleaves.
    "mission:budget": ("json", "one"),
}


NEEDS_YOU_ATTRS = {
    # klanker#396: unified "Needs You" queue. One ``needs_you:<id>`` entity
    # per item; the meta blob carries {id, type, title, recommended_action,
    # evidence_ref, blocking_mission_id, created_at, status, resolution}.
    # type in approval|secret|decision|review|blocker|budget; status in
    # open|snoozed|resolved. One json blob per entity so concurrent writers
    # never interleave halves (same rule as inbox:task / mission:meta).
    "needs_you:meta": ("json", "one"),
}

USER_KEY_ATTRS = {
    # klanker#340: User-plane signer pin (uid -> did:key). Replicates across
    # the owner's fleet so every host pins the user's signing DID.
    "user_key:uid": ("text", "one"),
    "user_key:did": ("text", "one"),
}

USER_DEVICE_ATTRS = {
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

USER_WS_ATTRS = {
    "user_ws:workspace_id": ("text", "one"),
    "user_ws:role": ("text", "one"),
    "user_ws:hub_url": ("text", "one"),
    "user_ws:grant_sig": ("text", "one"),
    "user_ws:status": ("text", "one"),
    "user_ws:joined_at": ("instant", "one"),
    "user_ws:origin_host_id": ("text", "one"),
}

WS_MEMBER_ATTRS = {
    "ws_member:uid": ("text", "one"),
    "ws_member:role": ("text", "one"),
    "ws_member:granted_by": ("text", "one"),
    "ws_member:grant_sig": ("text", "one"),
    "ws_member:status": ("text", "one"),
    "ws_member:updated_at": ("instant", "one"),
}

USER_SPECIALIST_ATTRS = {
    "user_specialist:slug": ("text", "one"),
    "user_specialist:name": ("text", "one"),
    "user_specialist:role_prompt": ("text", "one"),
    "user_specialist:avatar": ("text", "one"),
    "user_specialist:model": ("text", "one"),
    "user_specialist:enabled": ("bool", "one"),
    "user_specialist:updated_at": ("instant", "one"),
}

CHAT_SESSION_ATTRS = {
    "chat_session:uid": ("text", "one"),
    "chat_session:workspace_id": ("text", "one"),
    "chat_session:session_id": ("text", "one"),
    "chat_session:ts": ("instant", "one"),
    "chat_session:model": ("text", "one"),
    "chat_session:telemetry": ("json", "one"),
}

CHAT_MSG_ATTRS = {
    "chat_msg:uid": ("text", "one"),
    "chat_msg:workspace_id": ("text", "one"),
    "chat_msg:session_id": ("text", "one"),
    "chat_msg:role": ("text", "one"),
    "chat_msg:content": ("text", "one"),
    "chat_msg:ts": ("instant", "one"),
    "chat_msg:model": ("text", "one"),
    "chat_msg:telemetry": ("json", "one"),
}

ALL_ATTRS = {**MSG_ATTRS, **MIGRATE_ATTRS, **NOTIF_ATTRS, **NOTIF_PREF_ATTRS, **MAP_ATTRS, **BOARD_ATTRS, **STATE_ATTRS, **INBOX_ATTRS, **UFILE_ATTRS, **ARTIFACT_ATTRS, **SCHED_RUN_ATTRS, **A2A_ATTRS, **SIGNER_REV_ATTRS, **FLEET_KEY_ATTRS, **MISSION_ATTRS, **NEEDS_YOU_ATTRS, **USER_KEY_ATTRS, **USER_DEVICE_ATTRS, **USER_WS_ATTRS, **WS_MEMBER_ATTRS, **USER_SPECIALIST_ATTRS, **CHAT_SESSION_ATTRS, **CHAT_MSG_ATTRS}


def ensure_domains(conn) -> None:
    """Idempotently register every syncable domain attr on ``conn``."""
    for name, (vt, card) in ALL_ATTRS.items():
        conn.execute(
            "INSERT OR IGNORE INTO attr (name, value_type, cardinality, doc)"
            " VALUES (?, ?, ?, ?)",
            (name, vt, card, "agents-store sync domain"))
