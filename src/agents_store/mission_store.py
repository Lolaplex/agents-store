"""Mission project-layer datom lane (klanker#390, MISSION-1).

Missions are the durable curated project layer: one ``mission:<id>``
entity per mission, unifying goal, decisions, outcomes, open questions,
milestones, typed links (task/artifact/evidence) and participants.

Write-shape rules (same concurrency rule as ``inbox:task``):

- ``mission:meta`` and ``mission:summary`` are ONE json blob each, so
  ``v_current`` never interleaves two writers' halves.
- participants/milestones/links are cardinality-many items; every item
  carries its own ``id`` inside the value so merge/split/move_link can
  retract exactly one item without touching the rest.
- Every correction op is non-destructive: merge/dismiss flip lifecycle
  fields inside the meta blob; the append-only log keeps all evidence.

Lock rule: ``title_locked``/``status_locked`` inside the meta blob gate
AUTOMATIC (distiller) writes only. A manual write passes
``automatic=False`` (the default) and always applies; an automatic write
that touches a locked field raises :class:`MissionLockedError` and
writes nothing.
"""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

from agents_wire.hlc import fresh_ord, next_seq

from .a2a_store import actor as _actor
from .a2a_store import local_node_id as _default_node_id
from .domains import ensure_domains
from .ingest import ingest

MISSION_PREFIX = "mission:"

MISSION_STATUSES = {"active", "waiting", "blocked", "done", "archived"}
LINK_KINDS = {"task", "artifact", "evidence", "thread", "repo", "pr", "issue"}
MILESTONE_KINDS = {"decision", "outcome", "note", "start", "close", "correction"}

SUMMARY_KEYS = ("decisions", "outcomes", "open_questions", "next_action")


class MissionError(Exception):
    """Base error for the mission lane."""


class MissionNotFound(MissionError):
    """The named mission entity carries no live mission:meta blob."""


class MissionLockedError(MissionError):
    """An automatic (distiller) write touched a user-locked field."""


def _conn(store):
    if hasattr(store, "execute"):
        return store
    inner = getattr(store, "conn", None)
    if inner is not None and hasattr(inner, "execute"):
        return inner
    raise TypeError("store must be a sqlite connection or expose .conn")


def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _decode(text: Any) -> dict | None:
    if isinstance(text, dict):
        return dict(text)
    try:
        out = json.loads(str(text or ""))
    except (TypeError, json.JSONDecodeError):
        return None
    return out if isinstance(out, dict) else None


def _entity(mission_id: str) -> str:
    mission_id = str(mission_id or "").strip()
    if not mission_id:
        raise MissionError("mission_id must be non-empty")
    return mission_id if mission_id.startswith(MISSION_PREFIX) else f"{MISSION_PREFIX}{mission_id}"


def _iso(now: Any = None) -> str:
    if now is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(float(now), timezone.utc).isoformat()
    return str(now)


def _origin(store, conn, actor_name: str) -> tuple[str, str, int]:
    node = str(getattr(store, "local_node_id", "") or getattr(store, "node_id", "") or _default_node_id())
    origin = _actor("proj", node, f"mission:{actor_name or 'mission'}")
    return origin, fresh_ord(conn, node), next_seq(conn, origin)


def _write(store, datoms: list[tuple[str, str, str, bool]], *, actor: str):
    conn = _conn(store)
    ensure_domains(conn)
    origin, hlc, seq = _origin(store, conn, actor)
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        res = ingest(conn, origin, seq, hlc, datoms)
        if res.refused:
            raise MissionError(f"mission datoms refused by store ingest: {res.refused}")
        if own_tx:
            conn.execute("COMMIT")
        return res
    except BaseException:
        if own_tx and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _rows(conn, entity: str) -> dict[str, list[str]]:
    try:
        rows = conn.execute(
            "SELECT a, v FROM v_current WHERE e = ?", (entity,)).fetchall()
    except Exception:  # noqa: BLE001 - missing schema/projection means absent
        return {}
    out: dict[str, list[str]] = {}
    for a, v in rows:
        out.setdefault(str(a), []).append(str(v or ""))
    return out


def get_mission(store, mission_id: str) -> dict | None:
    """Read one mission's current projection, or None when absent/dismissed-
    never-created. Archived/dismissed missions still read — lifecycle is data."""
    conn = _conn(store)
    entity = _entity(mission_id)
    rows = _rows(conn, entity)
    meta = _decode((rows.get("mission:meta") or [""])[0])
    if meta is None:
        return None
    summary = _decode((rows.get("mission:summary") or [""])[0]) or {}
    milestones = sorted(
        (m for m in (_decode(v) for v in rows.get("mission:milestone", [])) if m),
        key=lambda m: str(m.get("ts") or ""))
    links = [l for l in (_decode(v) for v in rows.get("mission:link", [])) if l]
    return {
        "mission_id": entity[len(MISSION_PREFIX):],
        "entity": entity,
        "meta": meta,
        "summary": summary,
        "participants": sorted(rows.get("mission:participant", [])),
        "milestones": milestones,
        "links": links,
    }


def _require(store, mission_id: str) -> dict:
    mission = get_mission(store, mission_id)
    if mission is None:
        raise MissionNotFound(f"mission not found: {mission_id}")
    return mission


def list_missions(store, *, include_archived: bool = False) -> list[dict]:
    """Project every live mission entity, archived ones only on request."""
    conn = _conn(store)
    try:
        rows = conn.execute(
            "SELECT e, v FROM v_current WHERE a = 'mission:meta'").fetchall()
    except Exception:  # noqa: BLE001
        return []
    out = []
    for entity, value in rows:
        meta = _decode(value)
        if meta is None:
            continue
        if not include_archived and str(meta.get("status")) == "archived":
            continue
        mission = get_mission(conn, entity)
        if mission is not None:
            out.append(mission)
    return sorted(out, key=lambda m: str(m["meta"].get("created_at") or ""))


def _check_status(status: str) -> str:
    status = str(status or "").strip()
    if status not in MISSION_STATUSES:
        raise MissionError(f"bad_status: {status!r} not in {sorted(MISSION_STATUSES)}")
    return status


def create_mission(store, *, title: str, goal: str = "", status: str = "active",
                   workspace_id: str = "", auto_managed: bool = False,
                   mission_id: str | None = None, now: Any = None,
                   actor: str = "mission") -> dict:
    """Mint one mission entity. Ids are minted, never positional."""
    conn = _conn(store)
    mission_id = str(mission_id or uuid.uuid4().hex)
    entity = _entity(mission_id)
    if get_mission(conn, entity) is not None:
        raise MissionError(f"write_once_conflict: mission {mission_id} already exists")
    stamp = _iso(now)
    meta = {
        "title": str(title or "").strip(),
        "goal": str(goal or ""),
        "status": _check_status(status),
        "workspace_id": str(workspace_id or ""),
        "auto_managed": bool(auto_managed),
        "title_locked": False,
        "status_locked": False,
        "created_at": stamp,
        "updated_at": stamp,
        "closed_at": None,
    }
    if not meta["title"]:
        raise MissionError("title must be non-empty")
    datoms = [
        (entity, "mission:meta", _canon(meta), True),
        (entity, "mission:summary", _canon({
            "decisions": [], "outcomes": [], "open_questions": [], "next_action": "",
        }), True),
    ]
    res = _write(store, datoms, actor=actor)
    return {"created": True, "mission_id": mission_id, "entity": entity,
            "tx": res.tx, "meta": meta}


def update_mission(store, mission_id: str, *, title: Any = None, goal: Any = None,
                   status: Any = None, auto_managed: Any = None,
                   automatic: bool = False, now: Any = None,
                   actor: str = "mission") -> dict:
    """Update meta fields. ``automatic=True`` marks a distiller write: it is
    rejected wholesale when it touches a user-locked field."""
    mission = _require(store, mission_id)
    meta = dict(mission["meta"])
    touches_title = title is not None and str(title) != str(meta.get("title"))
    touches_status = status is not None and str(status) != str(meta.get("status"))
    if automatic and touches_title and meta.get("title_locked"):
        raise MissionLockedError(f"title_locked: automatic overwrite refused for {mission_id}")
    if automatic and touches_status and meta.get("status_locked"):
        raise MissionLockedError(f"status_locked: automatic overwrite refused for {mission_id}")
    changed = False
    if title is not None:
        title = str(title).strip()
        if not title:
            raise MissionError("title must be non-empty")
        changed |= title != meta.get("title")
        meta["title"] = title
    if goal is not None:
        changed |= str(goal) != str(meta.get("goal"))
        meta["goal"] = str(goal)
    if status is not None:
        status = _check_status(status)
        changed |= status != meta.get("status")
        meta["status"] = status
        if status in {"done", "archived"} and not meta.get("closed_at"):
            meta["closed_at"] = _iso(now)
        if status not in {"done", "archived"}:
            meta["closed_at"] = None
    if auto_managed is not None:
        changed |= bool(auto_managed) != bool(meta.get("auto_managed"))
        meta["auto_managed"] = bool(auto_managed)
    if not changed:
        return {"updated": False, "mission_id": mission["mission_id"], "meta": meta}
    meta["updated_at"] = _iso(now)
    res = _write(store, [(mission["entity"], "mission:meta", _canon(meta), True)], actor=actor)
    return {"updated": True, "mission_id": mission["mission_id"], "tx": res.tx, "meta": meta}


def set_summary(store, mission_id: str, *, decisions=None, outcomes=None,
                open_questions=None, next_action=None, automatic: bool = False,
                now: Any = None, actor: str = "mission") -> dict:
    """Replace the summary blob (one json fact). Unpassed keys keep their
    current values; pass a list/str explicitly to overwrite."""
    del automatic  # summary is never lock-gated; locks cover title/status only
    mission = _require(store, mission_id)
    summary = dict(mission["summary"])
    for key, value in (("decisions", decisions), ("outcomes", outcomes),
                       ("open_questions", open_questions), ("next_action", next_action)):
        if value is None:
            continue
        if key == "next_action":
            summary[key] = str(value)
        else:
            if not isinstance(value, (list, tuple)):
                raise MissionError(f"summary.{key} must be a list")
            summary[key] = [str(v) for v in value]
    for key in SUMMARY_KEYS:
        summary.setdefault(key, "" if key == "next_action" else [])
    res = _write(store, [(mission["entity"], "mission:summary", _canon(summary), True)], actor=actor)
    return {"updated": True, "mission_id": mission["mission_id"], "tx": res.tx, "summary": summary}


def add_participant(store, mission_id: str, specialist_id: str, *,
                    actor: str = "mission") -> dict:
    mission = _require(store, mission_id)
    specialist_id = str(specialist_id or "").strip()
    if not specialist_id:
        raise MissionError("specialist_id must be non-empty")
    if specialist_id in mission["participants"]:
        return {"updated": False, "mission_id": mission["mission_id"]}
    res = _write(store, [(mission["entity"], "mission:participant", specialist_id, True)], actor=actor)
    return {"updated": True, "mission_id": mission["mission_id"], "tx": res.tx}


def remove_participant(store, mission_id: str, specialist_id: str, *,
                       actor: str = "mission") -> dict:
    mission = _require(store, mission_id)
    specialist_id = str(specialist_id or "").strip()
    if specialist_id not in mission["participants"]:
        raise MissionError(f"participant not on mission: {specialist_id}")
    res = _write(store, [(mission["entity"], "mission:participant", specialist_id, False)], actor=actor)
    return {"updated": True, "mission_id": mission["mission_id"], "tx": res.tx}


def add_milestone(store, mission_id: str, *, kind: str, text: str,
                  evidence_ref: str | None = None, ts: Any = None,
                  milestone_id: str | None = None, actor: str = "mission") -> dict:
    mission = _require(store, mission_id)
    milestone = {
        "id": str(milestone_id or uuid.uuid4().hex),
        "ts": _iso(ts),
        "kind": str(kind or "note"),
        "text": str(text or ""),
        "evidence_ref": str(evidence_ref) if evidence_ref else None,
    }
    if any(m["id"] == milestone["id"] for m in mission["milestones"]):
        raise MissionError(f"write_once_conflict: milestone {milestone['id']} already exists")
    res = _write(store, [(mission["entity"], "mission:milestone", _canon(milestone), True)], actor=actor)
    return {"updated": True, "mission_id": mission["mission_id"], "tx": res.tx,
            "milestone": milestone}


def add_link(store, mission_id: str, *, kind: str, ref: str,
             link_id: str | None = None, actor: str = "mission") -> dict:
    mission = _require(store, mission_id)
    kind = str(kind or "").strip()
    if kind not in LINK_KINDS:
        raise MissionError(f"bad_link_kind: {kind!r} not in {sorted(LINK_KINDS)}")
    ref = str(ref or "").strip()
    if not ref:
        raise MissionError("link ref must be non-empty")
    link = {"id": str(link_id or uuid.uuid4().hex), "kind": kind, "ref": ref}
    if any(l["id"] == link["id"] for l in mission["links"]):
        raise MissionError(f"write_once_conflict: link {link['id']} already exists")
    res = _write(store, [(mission["entity"], "mission:link", _canon(link), True)], actor=actor)
    return {"updated": True, "mission_id": mission["mission_id"], "tx": res.tx, "link": link}


def remove_link(store, mission_id: str, link_id: str, *, actor: str = "mission") -> dict:
    mission = _require(store, mission_id)
    link = next((l for l in mission["links"] if str(l.get("id")) == str(link_id)), None)
    if link is None:
        raise MissionError(f"link not on mission: {link_id}")
    res = _write(store, [(mission["entity"], "mission:link", _canon(link), False)], actor=actor)
    return {"updated": True, "mission_id": mission["mission_id"], "tx": res.tx}


def move_link(store, link_id: str, from_mission_id: str, to_mission_id: str, *,
              actor: str = "mission") -> dict:
    """Reassign one misgrouped link; the link value moves verbatim, so the
    evidence ref it points at is never touched."""
    source = _require(store, from_mission_id)
    target = _require(store, to_mission_id)
    if source["entity"] == target["entity"]:
        raise MissionError("from_mission_id and to_mission_id are the same mission")
    link = next((l for l in source["links"] if str(l.get("id")) == str(link_id)), None)
    if link is None:
        raise MissionError(f"link {link_id} not on mission {from_mission_id}")
    if any(l["id"] == link["id"] for l in target["links"]):
        raise MissionError(f"write_once_conflict: link {link['id']} already on target mission")
    value = _canon(link)
    res = _write(store, [
        (source["entity"], "mission:link", value, False),
        (target["entity"], "mission:link", value, True),
    ], actor=actor)
    return {"updated": True, "link": link, "from": source["mission_id"],
            "to": target["mission_id"], "tx": res.tx}


def merge_missions(store, source_id: str, target_id: str, *, now: Any = None,
                   actor: str = "mission") -> dict:
    """Move every link, milestone and participant from source into target
    (deduped by id/value), then mark source archived with ``merged_into``.
    Nothing is deleted — the source entity keeps its full datom history."""
    source = _require(store, source_id)
    target = _require(store, target_id)
    if source["entity"] == target["entity"]:
        raise MissionError("cannot merge a mission into itself")
    if str(source["meta"].get("status")) == "archived" and source["meta"].get("merged_into"):
        raise MissionError(f"mission already merged: {source_id}")
    datoms: list[tuple[str, str, str, bool]] = []
    target_links = {l["id"] for l in target["links"]}
    target_ms = {m["id"] for m in target["milestones"]}
    target_parts = set(target["participants"])
    moved = {"links": 0, "milestones": 0, "participants": 0}
    for link in source["links"]:
        value = _canon(link)
        datoms.append((source["entity"], "mission:link", value, False))
        if link["id"] not in target_links:
            datoms.append((target["entity"], "mission:link", value, True))
            moved["links"] += 1
    for ms in source["milestones"]:
        value = _canon(ms)
        datoms.append((source["entity"], "mission:milestone", value, False))
        if ms["id"] not in target_ms:
            datoms.append((target["entity"], "mission:milestone", value, True))
            moved["milestones"] += 1
    for part in source["participants"]:
        datoms.append((source["entity"], "mission:participant", part, False))
        if part not in target_parts:
            datoms.append((target["entity"], "mission:participant", part, True))
            moved["participants"] += 1
    meta = dict(source["meta"])
    meta["status"] = "archived"
    meta["merged_into"] = target["mission_id"]
    meta["updated_at"] = _iso(now)
    if not meta.get("closed_at"):
        meta["closed_at"] = _iso(now)
    datoms.append((source["entity"], "mission:meta", _canon(meta), True))
    res = _write(store, datoms, actor=actor)
    return {"merged": True, "source": source["mission_id"], "target": target["mission_id"],
            "moved": moved, "tx": res.tx}


def split_mission(store, mission_id: str, link_ids: Iterable[str], new_title: str, *,
                  now: Any = None, actor: str = "mission") -> dict:
    """Extract selected links (and milestones whose ids are listed) into a
    freshly minted mission. Ids not present on the source are a loud error —
    a silent partial split is how evidence gets lost."""
    source = _require(store, mission_id)
    wanted = {str(i) for i in link_ids}
    if not wanted:
        raise MissionError("link_ids must be non-empty")
    links = {str(l["id"]): l for l in source["links"]}
    milestones = {str(m["id"]): m for m in source["milestones"]}
    missing = wanted - set(links) - set(milestones)
    if missing:
        raise MissionError(f"ids not on mission {mission_id}: {sorted(missing)}")
    created = create_mission(
        store, title=new_title, goal=str(source["meta"].get("goal") or ""),
        workspace_id=str(source["meta"].get("workspace_id") or ""),
        auto_managed=bool(source["meta"].get("auto_managed")),
        now=now, actor=actor)
    target = _require(store, created["mission_id"])
    datoms: list[tuple[str, str, str, bool]] = []
    for item_id in sorted(wanted):
        item = links.get(item_id)
        attr = "mission:link"
        if item is None:
            item = milestones[item_id]
            attr = "mission:milestone"
        value = _canon(item)
        datoms.append((source["entity"], attr, value, False))
        datoms.append((target["entity"], attr, value, True))
    meta = dict(target["meta"])
    meta["split_from"] = source["mission_id"]
    meta["updated_at"] = _iso(now)
    datoms.append((target["entity"], "mission:meta", _canon(meta), True))
    res = _write(store, datoms, actor=actor)
    return {"split": True, "source": source["mission_id"],
            "mission_id": created["mission_id"], "moved": sorted(wanted), "tx": res.tx}


def lock_mission(store, mission_id: str, *, title_locked: Any = None,
                 status_locked: Any = None, now: Any = None,
                 actor: str = "mission") -> dict:
    """Set/clear the manual-edit locks. Lock writes are always manual —
    there is deliberately no automatic path that can clear a lock."""
    mission = _require(store, mission_id)
    if title_locked is None and status_locked is None:
        raise MissionError("lock_mission needs title_locked and/or status_locked")
    meta = dict(mission["meta"])
    if title_locked is not None:
        meta["title_locked"] = bool(title_locked)
    if status_locked is not None:
        meta["status_locked"] = bool(status_locked)
    meta["updated_at"] = _iso(now)
    res = _write(store, [(mission["entity"], "mission:meta", _canon(meta), True)], actor=actor)
    return {"updated": True, "mission_id": mission["mission_id"], "tx": res.tx, "meta": meta}


def dismiss_mission(store, mission_id: str, *, now: Any = None,
                    actor: str = "mission") -> dict:
    """Dissolve an erroneously created mission. Non-destructive by contract:
    the entity, its links/milestones and every underlying chat turn/trace
    the links point at stay in the log; only the lifecycle flips."""
    mission = _require(store, mission_id)
    meta = dict(mission["meta"])
    if meta.get("dismissed"):
        return {"dismissed": False, "mission_id": mission["mission_id"], "meta": meta}
    meta["status"] = "archived"
    meta["dismissed"] = True
    meta["updated_at"] = _iso(now)
    if not meta.get("closed_at"):
        meta["closed_at"] = _iso(now)
    res = _write(store, [(mission["entity"], "mission:meta", _canon(meta), True)], actor=actor)
    return {"dismissed": True, "mission_id": mission["mission_id"], "tx": res.tx, "meta": meta}
