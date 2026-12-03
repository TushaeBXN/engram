"""Evidence links between memories, and explaining why a memory says what it says.

Lineage (``lineage.py``) records how a memory changed over time. This module
records what a memory rests on:

* ``based_on``: memory *A* is a conclusion or position supported by memory
  *B* (a constitutional passage, a decision, a measurement).
* ``derived_from``: memory *A* was inferred from *B*. An inference is not
  evidence of anything by itself; it is only as good as what it came from.

Together with the lineage kinds this gives the full set of relationships an
agent can record with :func:`link_memories`::

    A based_on B       B is evidence for A
    A derived_from B   A was inferred from B
    A contradicts B    the two conflict, undecided (lineage ``disputes``)
    A supersedes B     A replaces B (lineage ``supersedes``; ``updates`` is a synonym)

Each memory can also say where it came from (``Drawer.source``):
``user`` (the person said it), ``primary`` (an original document, law, ruling,
dataset), ``secondary`` (reporting or analysis about a primary source),
``tool`` (a search or program result) or ``inference`` (concluded by an AI).
Memories saved before this existed have no source and are treated as
"not recorded", never guessed.

Like lineage, Engram never creates these links itself. The agent decides;
Engram keeps them sound (no missing memories, no circular evidence), never
rewrites them when evidence is corrected, and points out what needs review.

Links live in ``<chateau>/relations.json``, separate from ``lineage.json`` so
older Engram versions keep reading the lineage ledger unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from engram.lineage import (
    Lineage,
    LineageError,
    _locked_dir,
    _now,
    _resolve,
    _summary,
    _write_atomic,
)

RELATIONS_FILE = "relations.json"
FORMAT_VERSION = 1
EVIDENCE_KINDS = ("based_on", "derived_from")
LINK_KINDS = EVIDENCE_KINDS + ("contradicts", "supersedes", "updates")
SOURCE_KINDS = ("user", "primary", "secondary", "tool", "inference")
SOURCE_LABELS = {
    "user": "told by the user",
    "primary": "primary source",
    "secondary": "secondary source",
    "tool": "tool result",
    "inference": "AI inference",
}


def validate_relations(links: list[dict], known_ids: Optional[set] = None,
                       allow_orphan_targets: bool = False) -> None:
    """Raise :class:`LineageError` unless *links* are well formed and evidence never loops.

    When *allow_orphan_targets* is True, links whose ``to`` is not in *known_ids* are accepted:
    they are intentionally-deleted evidence that TrustResolver reads as a missing drawer.
    Only pass this flag in the backup-import path; normal writes never need it.
    """
    edges: dict[str, set] = {}
    for link in links:
        kind, frm, to = link.get("kind"), link.get("from"), link.get("to")
        if kind not in EVIDENCE_KINDS or not frm or not to:
            raise LineageError(f"malformed relation: {link!r}")
        if frm == to:
            raise LineageError(f"memory {frm} cannot rest on itself")
        if known_ids is not None:
            if frm not in known_ids:
                raise LineageError(f"relation refers to unknown memory {frm}")
            if not allow_orphan_targets and to not in known_ids:
                raise LineageError(f"relation refers to unknown memory {to}")
        edges.setdefault(frm, set()).add(to)
    for start in edges:  # circular evidence: A rests on B rests on ... A
        stack, seen = list(edges[start]), set()
        while stack:
            node = stack.pop()
            if node == start:
                raise LineageError(f"evidence for {start} leads back to itself")
            if node not in seen:
                seen.add(node)
                stack.extend(edges.get(node, ()))


class Relations:
    """The evidence ledger of one château."""

    def __init__(self, chateau_path: Path) -> None:
        self.dir = Path(chateau_path).expanduser()
        self.path = self.dir / RELATIONS_FILE
        self._cache: Optional[tuple[float, list[dict]]] = None

    def links(self) -> list[dict]:
        """All evidence links, oldest first."""
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            return []
        if self._cache and self._cache[0] == mtime:
            return self._cache[1]
        links = list(json.loads(self.path.read_text()).get("links", []))
        self._cache = (mtime, links)
        return links

    def evidence(self, memory_id: str) -> list[dict]:
        """Links from *memory_id* to what it rests on."""
        return [lk for lk in self.links() if lk["from"] == memory_id]

    def dependents(self, memory_id: str) -> list[dict]:
        """Links from memories that rest on *memory_id*."""
        return [lk for lk in self.links() if lk["to"] == memory_id]

    def _write(self, links: list[dict]) -> None:
        _write_atomic(self.path, {"format": "engram-relations", "version": FORMAT_VERSION, "links": links})
        self._cache = None

    def add(self, kind: str, frm: str, to: str, reason: str = "", by: str = "") -> tuple[dict, bool]:
        """Record that *frm* rests on *to*. Returns ``(link, created)``; repeating it is a no-op."""
        with _locked_dir(self.dir, RELATIONS_FILE):
            links = list(self.links())
            for lk in links:
                if (lk["kind"], lk["from"], lk["to"]) == (kind, frm, to):
                    return lk, False
            link = {"kind": kind, "from": frm, "to": to, "at": _now(), "reason": reason, "by": by}
            links.append(link)
            validate_relations(links)
            self._write(links)
            return link, True

    def remove(self, kind: str, frm: str, to: str) -> bool:
        with _locked_dir(self.dir, RELATIONS_FILE):
            links = self.links()
            kept = [lk for lk in links if (lk["kind"], lk["from"], lk["to"]) != (kind, frm, to)]
            if len(kept) == len(links):
                return False
            self._write(kept)
            return True

    def forget(self, memory_id: str) -> int:
        """Drop evidence links where *memory_id* is the conclusion (from), not where it is the
        evidence (to). Keeping orphan to-links lets TrustResolver detect missing evidence directly
        from the drawer index rather than relying on the event log. Returns how many dropped."""
        with _locked_dir(self.dir, RELATIONS_FILE):
            links = self.links()
            kept = [lk for lk in links if lk["from"] != memory_id]
            if len(kept) != len(links):
                self._write(kept)
            return len(links) - len(kept)

    def replace_all(self, links: list[dict]) -> None:
        """Write *links* as the whole ledger (used by import, after validation)."""
        validate_relations(links)
        with _locked_dir(self.dir, RELATIONS_FILE):
            self._write(links)


# ---------------------------------------------------------------------------
# Operations on stored memories (used by the CLI and the MCP server)
# ---------------------------------------------------------------------------

def link_memories(chateau, memory_id: str, kind: str, target_id: str, reason: str = "", by: str = "",
                  undo: bool = False) -> dict:
    """Record "*memory_id* <kind> *target_id*" (IDs or unique prefixes), or remove it with *undo*."""
    if kind not in LINK_KINDS:
        raise LineageError(f"unknown relationship {kind!r}; use one of: {', '.join(LINK_KINDS)}")
    a, b = _resolve(chateau, memory_id), _resolve(chateau, target_id)
    if a.id == b.id:
        raise LineageError("a memory cannot be linked to itself")
    out = {"memory": _summary(a), "relation": kind, "target": _summary(b)}
    lineage = Lineage(chateau.path)
    if kind in EVIDENCE_KINDS:
        rel = Relations(chateau.path)
        if undo:
            from engram.lineage import record_event
            link = next((lk for lk in rel.links() if (lk["kind"], lk["from"], lk["to"]) == (kind, a.id, b.id)), None)
            removed = rel.remove(kind, a.id, b.id)
            if removed:
                record_event(chateau.path, "unlinked", [a.id, b.id], relation=kind, reason=reason, by=by,
                             linked={k: link.get(k) for k in ("at", "reason", "by")} if link else None)
            return {**out, "removed": removed}
        link, created = rel.add(kind, a.id, b.id, reason=reason, by=by)
    elif kind == "contradicts":
        if undo:
            return {**out, "removed": lineage.undispute(a.id, b.id, reason=reason, by=by)}
        link, created = lineage.dispute(a.id, b.id, reason=reason, by=by)
    else:  # supersedes / updates: a replaces b
        if undo:
            current = lineage.status(b.id)["superseded_by"] == a.id
            return {**out, "removed": current and lineage.restore(b.id, reason=reason, by=by)}
        link, created = lineage.supersede(b.id, a.id, reason=reason, by=by)
    return {**out, "link": link, "created": created}


def check_source(kind: str) -> str:
    if kind and kind not in SOURCE_KINDS:
        raise LineageError(f"unknown source {kind!r}; use one of: {', '.join(SOURCE_KINDS)}")
    return kind or ""


def resolve_evidence(chateau, based_on=None, derived_from=None) -> list[tuple[str, str]]:
    """Check evidence IDs (or prefixes) before saving anything: ``[(kind, full_id), ...]``."""
    out = []
    for kind, ids in (("based_on", based_on), ("derived_from", derived_from)):
        if isinstance(ids, str):
            ids = [ids]
        for mid in ids or []:
            out.append((kind, _resolve(chateau, mid).id))
    return out


def attach_evidence(chateau, memory_id: str, evidence: list[tuple[str, str]], reason: str = "",
                    by: str = "") -> list[dict]:
    """Link a newly saved memory to evidence checked with :func:`resolve_evidence`."""
    rel = Relations(chateau.path)
    return [rel.add(kind, memory_id, target, reason=reason, by=by)[0] for kind, target in evidence]


def set_source(chateau, memory_id: str, kind: str, ref: str = "", by: str = "") -> dict:
    """Record where a stored memory came from (see :data:`SOURCE_KINDS`).

    A change of source is logged (from, to, reference, who), so relabelling
    an inference as a primary source is always visible to ``engram why``.
    """
    from engram.lineage import record_event

    if not kind:
        raise LineageError(f"say where it came from: one of {', '.join(SOURCE_KINDS)}")
    check_source(kind)
    drawer = _resolve(chateau, memory_id)
    before, before_ref = drawer.source or "", drawer.source_ref or ""
    changed = (drawer.source, drawer.source_ref) != (kind, ref or drawer.source_ref)
    drawer.source, drawer.source_ref = kind, ref or drawer.source_ref
    if changed:
        chateau.save_drawer(drawer)
        record_event(chateau.path, "source_changed", [drawer.id], **{
            "from": before or None, "to": kind, "ref": ref,
            "from_ref": before_ref if ref and before_ref != ref else None, "by": by})
    return {"memory": _summary(drawer), "source": kind, "source_ref": drawer.source_ref, "changed": changed}


def claim_type(chateau, memory_id: str) -> str:
    """'inference', 'supported' (a conclusion resting on sound evidence) or 'direct' (recorded as given).

    Follows evidence all the way down (:class:`engram.trust.TrustResolver`):
    a conclusion resting only on unsupported inferences is an inference too.
    """
    from engram.trust import TrustResolver
    return TrustResolver(chateau).basis(memory_id)["claim"]


def _brief(chateau, lineage: Lineage, memory_id: str, chars: int = 300) -> dict:
    drawer = chateau.find_drawer(memory_id)
    if drawer is None:
        return {"id": memory_id, "missing": True}
    info = lineage.status(memory_id)
    out = {"id": drawer.id, "text": drawer.text().strip()[:chars], "wing": drawer.wing, "room": drawer.room,
           "timestamp": drawer.timestamp, "source": drawer.source or None, "status": info["status"]}
    if drawer.source_ref:
        out["source_ref"] = drawer.source_ref
    if info["current_id"] != drawer.id:
        out["current_id"] = info["current_id"]
    if info["disputed_with"]:
        out["disputed_with"] = info["disputed_with"]
    return out


def _evidence_tree(chateau, lineage, rel, memory_id, depth, seen) -> list[dict]:
    out = []
    for lk in rel.evidence(memory_id):
        if lk["to"] in seen:
            continue
        seen.add(lk["to"])
        item = {"relation": lk["kind"], "reason": lk.get("reason") or None, "linked_at": lk["at"],
                **_brief(chateau, lineage, lk["to"])}
        if depth > 1 and not item.get("missing"):
            deeper = _evidence_tree(chateau, lineage, rel, lk["to"], depth - 1, seen)
            if deeper:
                item["evidence"] = deeper
        out.append(item)
    return out


def _concerns(memory: dict, evidence: list[dict], claim: str, prefix: str = "") -> list[str]:
    notes = []
    for ev in evidence:
        sid = ev["id"][:8]
        if ev.get("missing"):
            notes.append(f"{prefix}evidence {sid} no longer exists")
        elif ev["status"] == "superseded":
            notes.append(f"{prefix}evidence {sid} was corrected (current version: {ev['current_id'][:8]}); "
                         "check whether this still holds")
        elif ev["status"] == "disputed":
            notes.append(f"{prefix}evidence {sid} is disputed")
        if ev.get("evidence"):
            notes += _concerns(ev, ev["evidence"], "", prefix=f"{prefix}{sid} → ")
    if not prefix:
        if claim == "inference" and not evidence:
            notes.append("this is an inference with no recorded evidence")
        if memory["status"] == "superseded":
            notes.append(f"this memory is outdated; the current version is {memory['current_id'][:8]}")
        for other in memory.get("disputed_with", []):
            notes.append(f"conflicts with {other[:8]}, undecided")
    return notes


def explain(chateau, memory_id: str, query: Optional[str] = None, searcher=None, depth: int = 3) -> dict:
    """Everything that explains a memory: source, date, evidence, history, conflicts, relevance.

    The answer separates what was recorded directly from what was inferred,
    shows the evidence behind earlier versions as well as the current one,
    and lists ``concerns``: corrected or disputed evidence, unsupported
    inferences, unresolved conflicts. Nothing is rewritten.
    """
    from engram.lineage import events
    from engram.trust import TrustResolver

    drawer = _resolve(chateau, memory_id)
    lineage, rel = Lineage(chateau.path), Relations(chateau.path)
    resolver = TrustResolver(chateau)
    memory = _brief(chateau, lineage, drawer.id, chars=1000)
    evidence = _evidence_tree(chateau, lineage, rel, drawer.id, depth, {drawer.id})
    basis = resolver.basis(drawer.id)
    claim = basis["claim"]
    info = lineage.status(drawer.id)
    source_changes = [e for e in events(chateau.path, drawer.id) if e["kind"] == "source_changed"]
    history = []
    for link in lineage.earlier_versions(drawer.id):
        prior = link["old"]
        history.append({**_brief(chateau, lineage, prior), "replaced_by": link["new"],
                        "replaced_at": link["at"], "reason": link.get("reason") or None,
                        "evidence": _evidence_tree(chateau, lineage, rel, prior, 1, {prior})})
    result = {
        "memory": memory,
        "source": drawer.source or "not recorded",
        "claim": claim,
        "evidence": evidence,
        "supports": [{"relation": lk["kind"], **_brief(chateau, lineage, lk["from"])}
                     for lk in rel.dependents(drawer.id)],
        "conflicts": [_brief(chateau, lineage, other) for other in info["disputed_with"]],
        "history": history,
        "source_changes": source_changes,
        "trust": resolver.resolve(drawer.id),
        "concerns": _concerns(memory, evidence, claim),
    }
    if basis["laundered"]:
        result["concerns"].append("this rests only on inferences that have no evidence of their own")
    elif basis["unsupported"] and evidence:
        result["concerns"].append("this is an inference whose evidence is itself unsupported")
    for change in source_changes if not drawer.source_ref else []:
        if change.get("from") == "inference" and change.get("to") != "inference":
            result["concerns"].append(
                f"its source was changed from 'inference' to '{change['to']}' on {change['at'][:10]} "
                "with no reference; check what it rests on")
    if query and searcher is not None:
        result["relevance"] = relevance(searcher, drawer.id, query)
    return result


def relevance(searcher, memory_id: str, query: str, n: int = 50) -> dict:
    """How *memory_id* scores for *query*: rank and the parts of its score."""
    results = searcher.search(query, n=n)
    for rank, r in enumerate(results, 1):
        if memory_id in (r.get("id"), (r.get("metadata") or {}).get("drawer_id")):
            out = {"query": query, "rank": rank, "of": len(results)}
            for key in ("final_score", "semantic_score", "keyword_overlap", "recency_boost",
                        "temporal_closeness", "rerank_score"):
                if isinstance(r.get(key), (int, float)):
                    out[key] = round(r[key], 3)
            if r.get("via"):
                out["note"] = f"shown because it is the current version of {r['via'][:8]}"
            return out
    return {"query": query, "rank": None, "note": f"not among the top {n} results for this query"}


def check(chateau, kg=None) -> dict:
    """Maintenance report: what needs a person's (or agent's) attention. Changes nothing.

    * ``stale_support``: current memories resting, at any depth, on evidence
      that has since been corrected, disputed or deleted.
    * ``unsupported_inferences``: current inferences with no sound evidence,
      including conclusions that rest only on such inferences (``laundered``).
    * ``unresolved_conflicts``: pairs marked as contradicting where both are
      still current.
    * ``broken_links``: links to memories that no longer exist.
    * ``kg_conflicts``: knowledge-graph facts with several current values
      (only when *kg* is given).
    * ``unreferenced_source_changes``: memories once recorded as an AI
      inference, since relabelled as a stronger source with no reference.
    """
    from engram.trust import TrustResolver

    lineage, rel = Lineage(chateau.path), Relations(chateau.path)
    resolver = TrustResolver(chateau)

    def present(mid: str) -> bool:
        return resolver._drawer(mid) is not None

    report: dict[str, list] = {"stale_support": [], "unsupported_inferences": [],
                               "unresolved_conflicts": [], "broken_links": [], "kg_conflicts": [],
                               "unreferenced_source_changes": []}
    for lk in rel.links():
        from_missing = not present(lk["from"])
        to_missing = not present(lk["to"])
        if from_missing or (to_missing and lk["kind"] not in EVIDENCE_KINDS):
            # Genuinely broken: the conclusion is gone, or a non-evidence target is gone.
            report["broken_links"].append({**lk, "missing": [m for m in (lk["from"], lk["to"]) if not present(m)]})
            continue
        if to_missing:
            # Orphan evidence link: the evidence was deliberately deleted. Report as stale.
            if lineage.status(lk["from"])["status"] != "superseded":
                report["stale_support"].append({"memory": _brief(chateau, lineage, lk["from"]),
                                                "relation": lk["kind"],
                                                "evidence": {"id": lk["to"], "missing": True},
                                                "problem": "deleted"})
            continue
        if lineage.status(lk["from"])["status"] == "superseded":
            continue  # history: the old position keeps the evidence it had
        ev = lineage.status(lk["to"])
        entry = {"memory": _brief(chateau, lineage, lk["from"]), "relation": lk["kind"],
                 "evidence": _brief(chateau, lineage, lk["to"])}
        if ev["status"] in ("superseded", "disputed"):
            report["stale_support"].append({**entry, "problem": ev["status"]})
        elif resolver.basis(lk["to"])["stale"]:
            below = resolver.basis(lk["to"])["stale"]
            report["stale_support"].append({**entry, "problem": "evidence_changed_below",
                                             "path": f"{lk['to'][:8]} → {below[0]}"})
    for lk in lineage.links():
        if any(not present(m) for m in (lk["old"], lk["new"])):
            report["broken_links"].append({**lk, "missing": [m for m in (lk["old"], lk["new"]) if not present(m)]})
        elif lk["kind"] == "disputes" and all(lineage.status(m)["status"] != "superseded"
                                              for m in (lk["old"], lk["new"])):
            report["unresolved_conflicts"].append({
                "a": _brief(chateau, lineage, lk["old"]), "b": _brief(chateau, lineage, lk["new"]),
                "reason": lk.get("reason") or None, "since": lk["at"]})
    with_evidence = {lk["from"] for lk in rel.links()}
    for drawer in chateau.iter_drawers():
        # Orphan evidence links (deleted targets) are reported in the relation loop above.
        if drawer.source != "inference" and drawer.id not in with_evidence:
            continue  # recorded as given: nothing to follow
        if lineage.status(drawer.id)["status"] == "superseded":
            continue
        basis = resolver.basis(drawer.id)
        if basis["unsupported"]:
            report["unsupported_inferences"].append({**_brief(chateau, lineage, drawer.id),
                                                     **({"laundered": True} if basis["laundered"] else {})})
    from engram.lineage import events
    relabelled = {e["ids"][0]: e for e in events(chateau.path)
                  if e["kind"] == "source_changed" and e.get("from") == "inference" and e.get("to") != "inference"}
    for mid, change in relabelled.items():
        drawer = chateau.find_drawer(mid)
        if drawer is not None and drawer.source not in ("", "inference") and not drawer.source_ref \
                and lineage.status(mid)["status"] != "superseded":
            report["unreferenced_source_changes"].append({**_brief(chateau, lineage, mid), "from": "inference",
                                                          "changed_at": change["at"], "by": change.get("by")})
    if kg is not None:
        report["kg_conflicts"] = kg.detect_tenure_conflicts()
    report["ok"] = not any(report[k] for k in ("stale_support", "unsupported_inferences", "unresolved_conflicts",
                                               "broken_links", "kg_conflicts", "unreferenced_source_changes"))
    return report
