"""Remove a memory completely, and everything that pointed at it.

``engram forget <id>`` is how you take back something that should never have
been saved (a test, a mistake, something private). Unlike a *correction*, which
keeps the old memory as history, forgetting deletes it:

* the memory itself, and its search entries (meaning and exact-word indexes);
* every correction link it is part of, keeping the chain whole: if it sat
  in the middle (A -> it -> C), A is now replaced by C and stays outdated.
  Only if it was the newest version does the memory it replaced become
  current again; if it was the oldest, the memory that replaced it simply
  stops saying it replaced something. The deletion is logged;
* every conflict mark and every evidence link in either direction. Memories
  that rested on it are not deleted: they lose that link, the deletion is
  logged (``evidence_deleted``), and they are reported as NEEDS REVIEW, and
  listed by ``engram check``, until they are given evidence again. An inference
  with nothing left behind it is also flagged as unsupported;
* its provenance record.

It does not touch backups you exported earlier, and a forgotten memory is not
recoverable. :func:`plan` says exactly what would happen, without doing it.
"""

from __future__ import annotations

from engram.lineage import Lineage, LineageError, _resolve, _summary
from engram.relations import Relations


def plan(chateau, memory_id: str) -> dict:
    """What forgetting *memory_id* (an ID or unique prefix) would remove and change."""
    drawer = _resolve(chateau, memory_id)
    lineage, relations = Lineage(chateau.path), Relations(chateau.path)

    def brief(mid: str) -> dict:
        other = chateau.find_drawer(mid)
        return _summary(other) if other is not None else {"id": mid, "text": "(missing)"}

    replaced = [lk["old"] for lk in lineage.links() if lk["kind"] == "supersedes" and lk["new"] == drawer.id]
    replaced_by = [lk["new"] for lk in lineage.links() if lk["kind"] == "supersedes" and lk["old"] == drawer.id]
    disputed = [lk["new"] if lk["old"] == drawer.id else lk["old"] for lk in lineage.links()
                if lk["kind"] == "disputes" and drawer.id in (lk["old"], lk["new"])]
    return {
        "memory": _summary(drawer),
        "becomes_current_again": [] if replaced_by else [brief(m) for m in replaced],
        "now_replaced_by": ({"replaced": [brief(m) for m in replaced], "by": brief(replaced_by[0])}
                            if replaced and replaced_by else None),
        "loses_its_replaced_label": [] if replaced else [brief(m) for m in replaced_by],
        "conflict_marks_removed": [brief(m) for m in disputed],
        "evidence_it_rested_on": [brief(lk["to"]) for lk in relations.evidence(drawer.id)],
        "memories_that_lose_it_as_evidence": [brief(lk["from"]) for lk in relations.dependents(drawer.id)],
    }


def forget(chateau, backend, memory_id: str, by: str = "", reason: str = "") -> dict:
    """Delete the memory and clean every link to it. Returns what :func:`plan` described.

    The deletion is logged (who, why, where it was filed, what lost it as
    evidence) in the château's event log; its text is not, so a memory
    forgotten because it was private stays gone.
    """
    from engram.indexing import unindex_drawer
    from engram.lineage import record_event

    what = plan(chateau, memory_id)
    drawer = _resolve(chateau, memory_id)
    unindex_drawer(backend, drawer.id)
    if not chateau.delete_drawer(drawer.wing, drawer.room, drawer.hall, drawer.id):
        raise LineageError(f"could not delete memory {drawer.id}")
    chateau.delete_drawer_by_id(drawer.id)               # a stray copy filed elsewhere, if any
    dependents = [m["id"] for m in what["memories_that_lose_it_as_evidence"]]
    Lineage(chateau.path).forget(drawer.id, by=by, reason=reason, wing=drawer.wing, room=drawer.room,
                                 hall=drawer.hall, was_evidence_for=dependents)
    Relations(chateau.path).forget(drawer.id)
    if dependents:
        record_event(chateau.path, "evidence_deleted", dependents,
                     deleted=drawer.id, **({"by": by} if by else {}))
    prov = chateau.path / "provenance" / f"{drawer.id}.json"
    try:
        prov.unlink()
    except FileNotFoundError:
        pass
    return what
