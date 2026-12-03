"""Destructive tools ask before they act, and say why when they do.

An agent should not be able to delete a memory, undo a correction, drop a
link or end a knowledge-graph fact in one silent call. The MCP tools that do
those things (``engram_delete_drawer``, ``engram_supersede`` and
``engram_link`` with ``undo``, ``engram_kg_invalidate``) therefore:

1. return a **preview** of exactly what would change, and change nothing,
   unless called with ``confirm=true``;
2. refuse ``confirm=true`` without a ``reason``;
3. log every change they make to ``lineage_events.jsonl``
   (:func:`engram.lineage.record_event`), which backups carry.

``"confirm_destructive": false`` in ``~/.engram/config.json`` restores the
one-call behaviour for agents written before 1.12 (``confirm`` and ``reason``
become optional); changes are still logged, and ``confirm=false`` still
previews.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from engram.lineage import Lineage, _resolve, _summary, record_event
from engram.validate import ArgumentError

TO_APPLY = ("Nothing was changed. If this matters to the user, show them what would change; "
            "then call again with the same arguments plus confirm=true and a reason.")


def should_preview(cfg: dict, confirm: Optional[bool]) -> bool:
    """True when the call must only preview: not confirmed (an explicit ``confirm=false`` always previews)."""
    if confirm is None:
        return bool(cfg.get("confirm_destructive", True))
    return not confirm


def check_reason(cfg: dict, confirm: Optional[bool], reason: str) -> str:  # confirm kept for call symmetry
    """The reason, stripped; refused when empty unless ``confirm_destructive`` is off."""
    reason = (reason or "").strip()
    if not reason and cfg.get("confirm_destructive", True):
        raise ArgumentError("a reason is required to confirm this change: say why, in a few words "
                            "(it is kept in the memory's history)")
    return reason


def preview(action: str, would: dict) -> dict:
    return {"preview": True, "changed": False, "action": action, "would": would, "to_apply": TO_APPLY}


# ---------------------------------------------------------------------------
# What each change would do
# ---------------------------------------------------------------------------

def preview_restore(chateau, old_id: str) -> dict:
    """What undoing the correction of *old_id* would do (see :meth:`Lineage.restore`)."""
    old = _resolve(chateau, old_id)
    link = next((lk for lk in Lineage(chateau.path).links()
                 if lk["kind"] == "supersedes" and lk["old"] == old.id), None)
    if link is None:
        return {"memory": _summary(old), "no_longer_replaced_by": None,
                "note": "it is not replaced by anything; nothing would change"}
    new = chateau.find_drawer(link["new"])
    return {"memory": _summary(old),
            "no_longer_replaced_by": _summary(new) if new else {"id": link["new"], "text": "(missing)"},
            "undone_link": {k: link.get(k) for k in ("at", "reason", "by")},
            "then": "both become current and are marked as disputed until someone decides"}


def preview_unlink(chateau, memory_id: str, kind: str, target_id: str) -> dict:
    """What ``engram_link ... undo=true`` would remove (see :func:`engram.relations.link_memories`)."""
    from engram.relations import EVIDENCE_KINDS, Relations

    a, b = _resolve(chateau, memory_id), _resolve(chateau, target_id)
    out = {"memory": _summary(a), "relation": kind, "target": _summary(b)}
    if kind in EVIDENCE_KINDS:
        link = next((lk for lk in Relations(chateau.path).links()
                     if (lk["kind"], lk["from"], lk["to"]) == (kind, a.id, b.id)), None)
    elif kind == "contradicts":
        link = next((lk for lk in Lineage(chateau.path).links()
                     if lk["kind"] == "disputes" and {lk["old"], lk["new"]} == {a.id, b.id}), None)
    else:  # a supersedes b: undoing it restores b
        restore = preview_restore(chateau, b.id)
        replaced_by_a = (restore["no_longer_replaced_by"] or {}).get("id") == a.id
        return {**out, **({k: v for k, v in restore.items() if k != "memory"} if replaced_by_a else {}),
                "link": ({"kind": "supersedes", "old": b.id, "new": a.id, **restore["undone_link"]}
                         if replaced_by_a else None)}
    return {**out, "link": link}


def preview_kg_invalidate(kg, subject: str, predicate: str, obj: str, ended: Optional[str] = None) -> dict:
    return {"triples": kg.would_invalidate(subject, predicate, obj, ended=ended),
            "ended": ended or datetime.now(timezone.utc).isoformat()}


# ---------------------------------------------------------------------------
# Logged changes
# ---------------------------------------------------------------------------

def invalidate_logged(kg, chateau_path, subject: str, predicate: str, obj: str, ended: Optional[str] = None,
                      reason: str = "", by: str = "") -> int:
    """End the matching triples and log which ones, with their previous end, in the château's event log."""
    ts = ended or datetime.now(timezone.utc).isoformat()
    ending = kg.would_invalidate(subject, predicate, obj, ended=ts)
    count = kg.invalidate(subject, predicate, obj, ended=ts)
    if ending:
        record_event(chateau_path, "kg_invalidated", [], ended=ts, reason=reason, by=by,
                     triples=[{"id": t["id"], "subject": t["subject"], "predicate": t["predicate"],
                               "object": t["object"], "valid_until_before": t["valid_until"]} for t in ending])
    return count
