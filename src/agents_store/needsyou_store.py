"""Unified "Needs You" queue + mission outcome budgets (klanker#396).

Two lanes, one module because the budget lane's terminal state is a
needs-you escalation item:

- ``needs_you:<id>`` entities carry one ``needs_you:meta`` json blob:
  ``{id, type, title, recommended_action, evidence_ref,
  blocking_mission_id, created_at, status, resolution}``.
  ``type`` in approval|secret|decision|review|blocker|budget;
  ``status`` in open|snoozed|resolved. One blob per entity — concurrent
  writers never interleave halves (same rule as ``inbox:task``).
- ``mission:budget`` is one json blob on the mission entity:
  ``{token_budget, time_budget_s, max_parallel_children, stop_condition,
  spent_tokens, elapsed_s, paused, paused_reason}``. Spend accounting
  rewrites the blob atomically. When a budget is exhausted the correct
  end state is pause + escalation, never silent looping or a hard crash:
  :func:`enforce_mission_budget` flips ``paused`` and mints the linked
  ``budget`` needs-you item idempotently (one open budget item per
  mission — repeat enforcement updates evidence instead of duplicating).

Resolving an item records ``resolution`` inside the blob; unblocking the
linked mission/task is the orchestrator's job downstream, keyed off the
resolution write — the store lane stays write-shape truth only.
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Any

from .domains import ensure_domains
from .mission_store import (
    MissionError,
    _canon,
    _conn,
    _decode,
    _entity,
    _iso,
    _write,
    get_mission,
)

NEEDS_YOU_PREFIX = "needs_you:"
ITEM_TYPES = {"approval", "secret", "decision", "review", "blocker", "budget"}
ITEM_STATUSES = {"open", "snoozed", "resolved"}
ACTIONS = {"approve", "reject", "snooze", "reply"}

BUDGET_KEYS = (
    "token_budget",
    "time_budget_s",
    "max_parallel_children",
    "stop_condition",
    "spent_tokens",
    "elapsed_s",
    "paused",
    "paused_reason",
)


class NeedsYouError(MissionError):
    """Base error for the needs-you lane."""


class NeedsYouNotFound(NeedsYouError):
    """The named item entity carries no live needs_you:meta blob."""


def _item_entity(item_id: str) -> str:
    item_id = str(item_id or "").strip()
    if not item_id:
        raise NeedsYouError("item_id must be non-empty")
    return item_id if item_id.startswith(NEEDS_YOU_PREFIX) else f"{NEEDS_YOU_PREFIX}{item_id}"


def _rows(conn, entity: str) -> dict[str, list[str]]:
    try:
        out: dict[str, list[str]] = {}
        for attr, value in conn.execute(
            "SELECT a, v FROM v_current WHERE e = ?", (entity,)
        ).fetchall():
            out.setdefault(str(attr), []).append(str(value))
        return out
    except Exception:  # noqa: BLE001
        return {}


def get_item(store, item_id: str) -> dict | None:
    """Read one item's current projection, or None when absent."""
    conn = _conn(store)
    rows = _rows(conn, _item_entity(item_id))
    meta = _decode((rows.get("needs_you:meta") or [""])[0])
    return meta


def list_items(store, *, status: str = "", include_resolved: bool = False) -> list[dict]:
    """Project every needs-you item, open first then snoozed; resolved only
    on request. Sorted oldest-first — the calm queue is a FIFO, not a feed."""
    conn = _conn(store)
    try:
        rows = conn.execute(
            "SELECT e, v FROM v_current WHERE a = 'needs_you:meta'"
        ).fetchall()
    except Exception:  # noqa: BLE001
        return []
    out = []
    for _entity_name, value in rows:
        meta = _decode(value)
        if meta is None:
            continue
        st = str(meta.get("status") or "open")
        if st == "resolved" and not include_resolved:
            continue
        if status and st != status:
            continue
        out.append(meta)
    rank = {"open": 0, "snoozed": 1, "resolved": 2}
    out.sort(key=lambda m: (rank.get(str(m.get("status") or "open"), 3), str(m.get("created_at") or "")))
    return out


def create_item(
    store,
    *,
    type: str,
    title: str,
    recommended_action: str = "",
    evidence_ref: str = "",
    blocking_mission_id: str = "",
    item_id: str = "",
    actor: str = "needs-you",
    now: Any = None,
) -> dict:
    """Mint one needs-you item. ``type``/``title`` are required truth."""
    type = str(type or "").strip()
    if type not in ITEM_TYPES:
        raise NeedsYouError(f"type must be one of {sorted(ITEM_TYPES)}")
    title = str(title or "").strip()
    if not title:
        raise NeedsYouError("title must be non-empty")
    item_id = str(item_id or "").strip() or uuid.uuid4().hex[:12]
    blob = {
        "id": item_id,
        "type": type,
        "title": title,
        "recommended_action": str(recommended_action or ""),
        "evidence_ref": str(evidence_ref or ""),
        "blocking_mission_id": str(blocking_mission_id or ""),
        "created_at": _iso(now),
        "status": "open",
        "resolution": {},
    }
    _write(store, [(_item_entity(item_id), "needs_you:meta", _canon(blob), True)], actor=actor)
    return blob


def _update_blob(store, item_id: str, fn, *, actor: str) -> dict:
    blob = get_item(store, item_id)
    if blob is None:
        raise NeedsYouNotFound(f"needs-you item not found: {item_id}")
    blob = fn(dict(blob))
    _write(
        store,
        [(_item_entity(item_id), "needs_you:meta", _canon(blob), True)],
        actor=actor,
    )
    return blob


def resolve_item(
    store,
    item_id: str,
    *,
    action: str,
    note: str = "",
    actor: str = "needs-you",
    now: Any = None,
) -> dict:
    """Resolve one item with approve/reject/reply. Snooze is not a
    resolution — use :func:`snooze_item`. The resolution record is what
    downstream orchestration keys off to unblock the linked mission/task."""
    action = str(action or "").strip()
    if action not in {"approve", "reject", "reply"}:
        raise NeedsYouError("resolution action must be approve|reject|reply")

    def apply(blob: dict) -> dict:
        blob["status"] = "resolved"
        blob["resolution"] = {
            "action": action,
            "note": str(note or ""),
            "actor": actor,
            "at": _iso(now),
        }
        return blob

    return _update_blob(store, item_id, apply, actor=actor)


def snooze_item(store, item_id: str, *, actor: str = "needs-you") -> dict:
    def apply(blob: dict) -> dict:
        blob["status"] = "snoozed"
        return blob

    return _update_blob(store, item_id, apply, actor=actor)


def reopen_item(store, item_id: str, *, actor: str = "needs-you") -> dict:
    def apply(blob: dict) -> dict:
        if blob.get("status") != "resolved":
            blob["status"] = "open"
        return blob

    return _update_blob(store, item_id, apply, actor=actor)


# -- mission outcome budgets ------------------------------------------------

def get_budget(store, mission_id: str) -> dict:
    """Current budget blob for one mission ({} when never set)."""
    conn = _conn(store)
    rows = _rows(conn, _entity(mission_id))
    return _decode((rows.get("mission:budget") or [""])[0]) or {}


def set_budget(
    store,
    mission_id: str,
    *,
    token_budget: Any = None,
    time_budget_s: Any = None,
    max_parallel_children: Any = None,
    stop_condition: Any = None,
    actor: str = "mission",
) -> dict:
    """Write/merge budget guardrails. Guardrail fields only — spend fields
    move exclusively through :func:`record_spend` so accounting never races
    a guardrail edit."""
    blob = get_budget(store, mission_id)
    for key, value in (
        ("token_budget", token_budget),
        ("time_budget_s", time_budget_s),
        ("max_parallel_children", max_parallel_children),
        ("stop_condition", stop_condition),
    ):
        if value is not None:
            blob[key] = value
    blob.setdefault("spent_tokens", 0)
    blob.setdefault("elapsed_s", 0)
    blob.setdefault("paused", False)
    blob.setdefault("paused_reason", "")
    _write(
        store,
        [(_entity(mission_id), "mission:budget", _canon(blob), True)],
        actor=actor,
    )
    return blob


def record_spend(
    store,
    mission_id: str,
    *,
    tokens: int = 0,
    elapsed_s: float = 0.0,
    actor: str = "mission",
) -> dict:
    """Atomically add spend. Monotonic counters never decrease here."""
    blob = get_budget(store, mission_id)
    blob["spent_tokens"] = int(blob.get("spent_tokens") or 0) + max(0, int(tokens or 0))
    blob["elapsed_s"] = float(blob.get("elapsed_s") or 0.0) + max(0.0, float(elapsed_s or 0.0))
    _write(
        store,
        [(_entity(mission_id), "mission:budget", _canon(blob), True)],
        actor=actor,
    )
    return blob


def budget_exceeded(blob: dict, *, active_children: int = 0) -> str:
    """The exceeded guardrail name, or ''. Pure projection — no writes."""
    if not blob:
        return ""
    if blob.get("paused"):
        return "paused"
    try:
        token_budget = int(blob.get("token_budget") or 0)
    except (TypeError, ValueError):
        token_budget = 0
    if token_budget > 0 and int(blob.get("spent_tokens") or 0) >= token_budget:
        return "token_budget"
    try:
        time_budget = float(blob.get("time_budget_s") or 0)
    except (TypeError, ValueError):
        time_budget = 0.0
    if time_budget > 0 and float(blob.get("elapsed_s") or 0.0) >= time_budget:
        return "time_budget_s"
    try:
        cap = int(blob.get("max_parallel_children") or 0)
    except (TypeError, ValueError):
        cap = 0
    if cap > 0 and int(active_children or 0) > cap:
        return "max_parallel_children"
    return ""


def enforce_mission_budget(
    store,
    mission_id: str,
    *,
    active_children: int = 0,
    actor: str = "mission",
    now: Any = None,
) -> dict:
    """Pause + escalate when a guardrail is exhausted.

    Idempotent: an already-paused mission keeps its pause; one open
    ``budget`` item per mission — repeat enforcement refreshes the item's
    evidence ref instead of stacking duplicates. Returns
    ``{exceeded, budget, item}``; ``exceeded`` empty means no-op."""
    exceeded = budget_exceeded(get_budget(store, mission_id), active_children=active_children)
    if exceeded in ("", "paused"):
        return {"exceeded": exceeded, "budget": get_budget(store, mission_id), "item": None}

    def apply_pause(blob: dict) -> dict:
        blob["paused"] = True
        blob["paused_reason"] = exceeded
        return blob

    blob = get_budget(store, mission_id)
    blob = apply_pause(blob)
    _write(
        store,
        [(_entity(mission_id), "mission:budget", _canon(blob), True)],
        actor=actor,
    )

    existing = [
        item
        for item in list_items(store, status="open")
        if item.get("type") == "budget"
        and str(item.get("blocking_mission_id") or "") == str(mission_id)
    ]
    if existing:
        item = existing[0]

        def refresh(meta: dict) -> dict:
            meta["evidence_ref"] = f"mission:budget/{mission_id}#{exceeded}"
            meta["title"] = f"Mission budget exhausted: {exceeded}"
            return meta

        item = _update_blob(store, str(item.get("id")), refresh, actor=actor)
    else:
        item = create_item(
            store,
            type="budget",
            title=f"Mission budget exhausted: {exceeded}",
            recommended_action="extend the budget or close the mission",
            evidence_ref=f"mission:budget/{mission_id}#{exceeded}",
            blocking_mission_id=str(mission_id),
            actor=actor,
            now=now,
        )
    return {"exceeded": exceeded, "budget": blob, "item": item}


def extend_budget(
    store,
    mission_id: str,
    *,
    token_budget: Any = None,
    time_budget_s: Any = None,
    max_parallel_children: Any = None,
    actor: str = "mission",
) -> dict:
    """Extend guardrails and clear the pause — the budget-extension resolution
    path a needs-you approval triggers downstream."""
    blob = set_budget(
        store,
        mission_id,
        token_budget=token_budget,
        time_budget_s=time_budget_s,
        max_parallel_children=max_parallel_children,
        actor=actor,
    )
    blob["paused"] = False
    blob["paused_reason"] = ""
    _write(
        store,
        [(_entity(mission_id), "mission:budget", _canon(blob), True)],
        actor=actor,
    )
    return blob
