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
Engram keeps them sound (no circular evidence), never rewrites them when
evidence is corrected, and points out what needs review.

When evidence is deleted with ``engram forget``, the link from a surviving
memory is kept as a marker (``forgotten``: the ID and when, never the text), so
the memory does not silently turn into an unsupported claim; ``engram check``
and ``engram why`` say its evidence was deleted until the marker is dismissed
with ``engram link <id> based_on <forgotten id> --undo``.

Links live in ``<chateau>/relations.json``, separate from ``lineage.json`` so
older Engram versions keep reading the lineage ledger unchanged.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

from engram.chateau import Drawer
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
RECHECK_DAYS = 180  # `check` lists claims last checked longer ago than this
SOURCE_KINDS = ("user", "primary", "secondary", "tool", "inference")
SOURCE_LABELS = {
    "user": "told by the user",
    "primary": "primary source",
    "secondary": "secondary source",
    "tool": "tool result",
    "inference": "AI inference",
}


def validate_relations(links: list[dict], known_ids: Optional[set] = None) -> None:
    """Raise :class:`LineageError` unless *links* are well formed and evidence never loops."""
    edges: dict[str, set] = {}
    for link in links:
        kind, frm, to = link.get("kind"), link.get("from"), link.get("to")
        if kind not in EVIDENCE_KINDS or not frm or not to:
            raise LineageError(f"malformed relation: {link!r}")
        if frm == to:
            raise LineageError(f"memory {frm} cannot rest on itself")
        if known_ids is not None:
            for mid in (frm, to):
                if link.get("forgotten") and mid == to:
                    continue  # the evidence was deleted on purpose; the marker stays
                if mid not in known_ids:
                    raise LineageError(f"relation refers to unknown memory {mid}")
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
        self._cache: Optional[tuple[tuple, list[dict]]] = None
        self._index_cache: Optional[tuple[list[dict], tuple[dict, dict]]] = None

    def links(self) -> list[dict]:
        """All evidence links, oldest first."""
        try:
            st = self.path.stat()
        except FileNotFoundError:
            return []
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)  # a rewrite by another process changes at least one
        if self._cache and self._cache[0] == stamp:
            return self._cache[1]
        links = list(json.loads(self.path.read_text()).get("links", []))
        self._cache = (stamp, links)
        return links

    def _index(self) -> tuple[dict, dict]:
        links = self.links()
        if self._index_cache and self._index_cache[0] is links:
            return self._index_cache[1]
        by_from: dict[str, list] = {}
        by_to: dict[str, list] = {}
        for lk in links:
            by_from.setdefault(lk["from"], []).append(lk)
            by_to.setdefault(lk["to"], []).append(lk)
        self._index_cache = (links, (by_from, by_to))
        return by_from, by_to

    def evidence(self, memory_id: str) -> list[dict]:
        """Links from *memory_id* to what it rests on."""
        return list(self._index()[0].get(memory_id, ()))

    def dependents(self, memory_id: str) -> list[dict]:
        """Links from memories that rest on *memory_id*."""
        return list(self._index()[1].get(memory_id, ()))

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
        """Handle the deletion of *memory_id*. Returns how many links changed.

        Links *from* it go (it no longer rests on anything). Links *to* it stay
        as markers on the memories that rested on it: ``forgotten`` plus the
        time, with the reason cleared so nothing of the deleted memory is kept.
        """
        with _locked_dir(self.dir, RELATIONS_FILE):
            links = self.links()
            kept, changed = [], 0
            for lk in links:
                if lk["from"] == memory_id:
                    changed += 1
                elif lk["to"] == memory_id:
                    kept.append({**lk, "forgotten": True, "forgotten_at": _now(), "reason": ""})
                    changed += 1
                else:
                    kept.append(lk)
            if changed:
                self._write(kept)
            return changed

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
    a = _resolve(chateau, memory_id)
    if undo and kind in EVIDENCE_KINDS and len(target_id) >= 8:  # dismiss a marker for deleted evidence
        rel = Relations(chateau.path)
        gone = [lk for lk in rel.evidence(a.id) if lk["kind"] == kind and lk.get("forgotten")
                and lk["to"].startswith(target_id) and chateau.find_drawer(lk["to"]) is None]
        if len(gone) == 1:
            return {"memory": _summary(a), "relation": kind,
                    "target": {"id": gone[0]["to"], "text": "(forgotten)"},
                    "removed": rel.remove(kind, a.id, gone[0]["to"])}
    b = _resolve(chateau, target_id)
    if a.id == b.id:
        raise LineageError("a memory cannot be linked to itself")
    out = {"memory": _summary(a), "relation": kind, "target": _summary(b)}
    lineage = Lineage(chateau.path)
    if kind in EVIDENCE_KINDS:
        rel = Relations(chateau.path)
        if undo:
            return {**out, "removed": rel.remove(kind, a.id, b.id)}
        link, created = rel.add(kind, a.id, b.id, reason=reason, by=by)
    elif kind == "contradicts":
        if undo:
            return {**out, "removed": lineage.undispute(a.id, b.id)}
        link, created = lineage.dispute(a.id, b.id, reason=reason, by=by)
    else:  # supersedes / updates: a replaces b
        if undo:
            current = lineage.status(b.id)["superseded_by"] == a.id
            return {**out, "removed": current and lineage.restore(b.id)}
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


def set_source(chateau, memory_id: str, kind: str, ref: str = "") -> dict:
    """Record where a stored memory came from (see :data:`SOURCE_KINDS`)."""
    if not kind:
        raise LineageError(f"say where it came from: one of {', '.join(SOURCE_KINDS)}")
    check_source(kind)
    drawer = _resolve(chateau, memory_id)
    changed = (drawer.source, drawer.source_ref) != (kind, ref or drawer.source_ref)
    drawer.source, drawer.source_ref = kind, ref or drawer.source_ref
    if changed:
        chateau.save_drawer(drawer)
    return {"memory": _summary(drawer), "source": kind, "source_ref": drawer.source_ref, "changed": changed}


def parse_checked(value: str) -> str:
    """A check date as ``YYYY-MM-DD``: ``today``, or a date that is not in the future."""
    value = (value or "").strip()
    if not value:
        return ""
    if value.lower() == "today":
        return datetime.now(timezone.utc).date().isoformat()
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise LineageError(f"{value!r} is not a date; use YYYY-MM-DD or 'today'") from None
    if day > datetime.now(timezone.utc).date():
        raise LineageError(f"{value} is in the future; a claim cannot have been checked yet")
    return day.isoformat()


def days_since(day: str) -> Optional[int]:
    """Whole days since a ``YYYY-MM-DD`` date, or None if it is not one."""
    try:
        return (datetime.now(timezone.utc).date() - date.fromisoformat(day)).days
    except (TypeError, ValueError):
        return None


def mark_checked(chateau, memory_id: str, on: str = "today", revisit_when: Optional[str] = None) -> dict:
    """Record that a memory was checked against its source on *on*, and optionally what should reopen it.

    *revisit_when* ``None`` keeps what was there; text replaces it; ``""`` clears it.
    """
    drawer = _resolve(chateau, memory_id)
    checked = parse_checked(on or "today")
    revisit = drawer.revisit_when if revisit_when is None else revisit_when.strip()
    changed = (drawer.checked, drawer.revisit_when) != (checked, revisit)
    drawer.checked, drawer.revisit_when = checked, revisit
    if changed:
        chateau.save_drawer(drawer)
    return {"memory": _summary(drawer), "checked": checked, "revisit_when": revisit or None, "changed": changed}


def claim_type(drawer, evidence_links: list[dict]) -> str:
    """'inference', 'supported' (a conclusion resting on evidence) or 'direct' (recorded as given)."""
    if drawer.source == "inference" or any(lk["kind"] == "derived_from" for lk in evidence_links):
        return "inference"
    return "supported" if evidence_links else "direct"


def _brief(chateau, lineage: Lineage, memory_id: str, chars: int = 300, find=None) -> dict:
    drawer = (find or chateau.find_drawer)(memory_id)
    if drawer is None:
        return {"id": memory_id, "missing": True}
    info = lineage.status(memory_id)
    out = {"id": drawer.id, "text": drawer.text().strip()[:chars], "wing": drawer.wing, "room": drawer.room,
           "timestamp": drawer.timestamp, "source": drawer.source or None, "status": info["status"]}
    if drawer.source_ref:
        out["source_ref"] = drawer.source_ref
    if drawer.checked:
        out["checked"] = drawer.checked
    if drawer.revisit_when:
        out["revisit_when"] = drawer.revisit_when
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
        if item.get("missing") and lk.get("forgotten"):
            item["forgotten"], item["forgotten_at"] = True, lk.get("forgotten_at")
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
        if ev.get("forgotten"):
            notes.append(f"{prefix}evidence {sid} was deleted; check whether this still holds without it")
        elif ev.get("missing"):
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
        age = days_since(memory.get("checked"))
        if age is not None and age > RECHECK_DAYS and memory["status"] != "superseded":
            notes.append(f"last checked against its source {age} days ago ({memory['checked']})")
    return notes


def explain(chateau, memory_id: str, query: Optional[str] = None, searcher=None, depth: int = 3) -> dict:
    """Everything that explains a memory: source, date, evidence, history, conflicts, relevance.

    The answer separates what was recorded directly from what was inferred,
    shows the evidence behind earlier versions as well as the current one,
    and lists ``concerns``: corrected or disputed evidence, unsupported
    inferences, unresolved conflicts. Nothing is rewritten.
    """
    drawer = _resolve(chateau, memory_id)
    lineage, rel = Lineage(chateau.path), Relations(chateau.path)
    memory = _brief(chateau, lineage, drawer.id, chars=1000)
    evidence = _evidence_tree(chateau, lineage, rel, drawer.id, depth, {drawer.id})
    claim = claim_type(drawer, rel.evidence(drawer.id))
    info = lineage.status(drawer.id)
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
        "concerns": _concerns(memory, evidence, claim),
    }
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


def check(chateau, recheck_days: int = RECHECK_DAYS) -> dict:
    """Maintenance report: what needs a person's (or agent's) attention. Changes nothing.

    * ``stale_support``: current memories resting on evidence that has since
      been corrected or disputed.
    * ``unsupported_inferences``: current inferences with no recorded evidence.
    * ``unresolved_conflicts``: pairs marked as contradicting where both are
      still current.
    * ``broken_links``: links to memories that no longer exist.
    * ``needs_recheck``: current memories last checked against their source
      more than *recheck_days* ago. Memories with no check date are not listed:
      Engram never guesses one.
    """
    lineage, rel = Lineage(chateau.path), Relations(chateau.path)
    # One directory listing instead of a search of the whole château per memory.
    files = {p.stem: p for p in chateau.path.glob("*/*/*/*.json")}
    loaded: dict[str, object] = {}

    def find(mid: str):
        if mid not in loaded:
            try:
                loaded[mid] = Drawer.from_dict(json.loads(files[mid].read_text())) if mid in files else None
            except (OSError, ValueError, TypeError, KeyError):
                loaded[mid] = None
        return loaded[mid]

    def present(mid: str) -> bool:
        return find(mid) is not None

    def brief(mid: str) -> dict:
        return _brief(chateau, lineage, mid, find=find)

    report: dict[str, list] = {"stale_support": [], "unsupported_inferences": [],
                               "unresolved_conflicts": [], "broken_links": [], "needs_recheck": []}
    for lk in rel.links():
        missing = [m for m in (lk["from"], lk["to"]) if not present(m)]
        if missing:
            report["broken_links"].append({**lk, "missing": missing, "forgotten": bool(lk.get("forgotten"))})
            continue
        if lineage.status(lk["from"])["status"] == "superseded":
            continue  # history: the old position keeps the evidence it had
        ev = lineage.status(lk["to"])
        if ev["status"] in ("superseded", "disputed"):
            report["stale_support"].append({
                "memory": brief(lk["from"]), "relation": lk["kind"],
                "evidence": brief(lk["to"]), "problem": ev["status"]})
    # A conclusion resting on a conclusion whose own evidence went stale is stale too.
    flagged = {item["memory"]["id"] for item in report["stale_support"]}
    reasons = {mid: [mid] for mid in flagged}
    queue = list(flagged)
    while queue:
        mid = queue.pop(0)
        for lk in rel.dependents(mid):
            up = lk["from"]
            if up in reasons or not present(up) or lineage.status(up)["status"] == "superseded":
                continue
            reasons[up] = [up] + reasons[mid]
            queue.append(up)
            report["stale_support"].append({
                "memory": brief(up), "relation": lk["kind"],
                "evidence": brief(mid), "problem": "upstream",
                "through": reasons[mid]})
    for lk in lineage.links():
        if any(not present(m) for m in (lk["old"], lk["new"])):
            report["broken_links"].append({**lk, "missing": [m for m in (lk["old"], lk["new"]) if not present(m)]})
        elif lk["kind"] == "disputes" and all(lineage.status(m)["status"] != "superseded"
                                              for m in (lk["old"], lk["new"])):
            report["unresolved_conflicts"].append({
                "a": brief(lk["old"]), "b": brief(lk["new"]),
                "reason": lk.get("reason") or None, "since": lk["at"]})
    with_evidence = {lk["from"] for lk in rel.links()}
    for drawer in chateau.iter_drawers():
        if lineage.status(drawer.id)["status"] == "superseded":
            continue
        if drawer.source == "inference" and drawer.id not in with_evidence:
            report["unsupported_inferences"].append(brief(drawer.id))
        age = days_since(drawer.checked)
        if age is not None and age > recheck_days:
            report["needs_recheck"].append({"memory": brief(drawer.id), "checked": drawer.checked, "days": age})
    report["needs_recheck"].sort(key=lambda item: -item["days"])
    report["ok"] = not any(report[k] for k in ("stale_support", "unsupported_inferences", "unresolved_conflicts",
                                               "broken_links", "needs_recheck"))
    return report
