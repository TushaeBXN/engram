"""A memory's truth status, resolved one way for every read.

Rule: no memory content leaves Engram without its truth status. Search,
recall, fetch by ID, room context, wake-up and replay all ask
:class:`TrustResolver`, so a fix here reaches every one of them, and a new
read path has one call to make.

The resolver reads what the agent recorded; it never decides truth itself:

* lineage (``lineage.py``): replaced by a correction, or in an open dispute;
* evidence (``relations.py``): what a memory rests on, followed all the way
  down, so a conclusion built only on unsupported guesses is an inference
  too, and a decision two links above a corrected measurement needs review;
* source (``Drawer.source``): ``inference`` means concluded by an AI.

A memory with no recorded source is not flagged: most memories saved before
sources existed have none, and warning on all of them would teach agents to
ignore warnings.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from engram.lineage import EVENTS_FILE, LINEAGE_FILE, Lineage, short_id
from engram.relations import RELATIONS_FILE, Relations


def ledger_mtime(chateau_path: Path) -> float:
    """When the château's truth status last changed (0.0 if never).

    Anything built from memories ahead of time (the wake-up note, room
    closets) is stale when older than this.
    """
    stamp = 0.0
    for name in (LINEAGE_FILE, RELATIONS_FILE, EVENTS_FILE):
        try:
            stamp = max(stamp, (Path(chateau_path) / name).stat().st_mtime)
        except FileNotFoundError:
            pass
    return stamp


class TrustResolver:
    """Resolve the truth status of memories in one château.

    Cheap to create; make one per read so it sees the ledgers as they are
    now, and reuse it across the memories of that read (it caches lookups).
    """

    def __init__(self, chateau) -> None:
        self.chateau = chateau
        self.lineage = Lineage(chateau.path)
        self.relations = Relations(chateau.path)
        self._drawers: dict = {}
        self._paths: Optional[dict[str, Path]] = None
        self._basis: dict[str, dict] = {}

    def _drawer(self, memory_id: str):
        if memory_id not in self._drawers:
            # One walk of the château per read: find_drawer walks it again for every ID.
            if self._paths is None:
                self._paths = {p.stem: p for p in Path(self.chateau.path).glob("*/*/*/*.json")}
            drawer = None
            path = self._paths.get(memory_id)
            if path is not None:
                from engram.chateau import Drawer
                try:
                    drawer = Drawer.from_dict(json.loads(path.read_text()))
                except (OSError, ValueError, TypeError, KeyError):
                    drawer = None
            self._drawers[memory_id] = drawer
        return self._drawers[memory_id]

    def _deletion_time(self, memory_id: str) -> str:
        """ISO timestamp when *memory_id* was intentionally deleted, or "" if unknown.

        Uses the ``forgotten`` event written by ``Lineage.forget()``, which is
        always present for deliberate deletions. Absent means corruption or an
        incomplete restore — the caller should stay conservative and flag.
        """
        if not hasattr(self, "_forgotten_at"):
            from engram.lineage import events
            self._forgotten_at: dict[str, str] = {
                e["ids"][0]: e.get("at", "")
                for e in events(self.chateau.path)
                if e.get("kind") == "forgotten" and e.get("ids")}
        return self._forgotten_at.get(memory_id, "")

    def basis(self, memory_id: str, _path: tuple = ()) -> dict:
        """What *memory_id* rests on: ``claim``, ``unsupported`` and ``stale`` (problems below it).

        ``claim`` is ``direct`` (recorded as given), ``supported`` (rests on
        evidence that is not itself an unsupported inference) or
        ``inference`` (concluded by an AI, inferred from other memories, or
        resting only on unsupported inferences). ``unsupported`` is True for
        an inference with nothing sound under it.
        """
        if memory_id in self._basis:
            return self._basis[memory_id]
        drawer = self._drawer(memory_id)
        source = (drawer.source if drawer is not None else "") or ""
        links = self.relations.evidence(memory_id)
        stale: list[str] = []
        grounded = False
        for lk in links:
            target = lk["to"]
            sid = short_id(target)
            if self._drawer(target) is None:
                # Orphan link: the evidence was deleted. Use the forgotten event to tell
                # intentional deletion from corruption, and suppress the warning only when
                # newer sound evidence was deliberately added after the deletion.
                deletion_time = self._deletion_time(target)
                if deletion_time:
                    newer_sound = any(
                        lk2.get("at", "") > deletion_time and lk2["to"] != target
                        and self._drawer(lk2["to"]) is not None
                        for lk2 in links)
                    if not newer_sound:
                        stale.append(f"evidence {sid} was deleted")
                else:
                    stale.append(f"evidence {sid} no longer exists")  # unknown: conservative
                continue
            info = self.lineage.status(target)
            if info["status"] == "superseded":
                stale.append(f"evidence {sid} was corrected (current version: {short_id(info['current_id'])})")
            elif info["status"] == "disputed":
                stale.append(f"evidence {sid} is disputed")
            if target in _path:  # evidence cannot loop (relations.validate_relations); belt and braces
                continue
            below = self.basis(target, _path + (memory_id,))
            stale += [f"{sid} → {problem}" for problem in below["stale"]]
            grounded = grounded or not below["unsupported"]
        inferred = source == "inference" or any(lk["kind"] == "derived_from" for lk in links)
        if inferred:
            claim, unsupported = "inference", not grounded
        elif links:
            claim, unsupported = ("supported", False) if grounded else ("inference", True)
        else:
            claim, unsupported = "direct", False
        out = {"claim": claim, "unsupported": unsupported, "stale": stale, "source": source or None,
               "laundered": bool(links) and not inferred and unsupported}
        self._basis[memory_id] = out
        return out

    def resolve(self, memory_id: str) -> dict:
        """The truth status to deliver with *memory_id*::

            {"status": "current" | "superseded" | "disputed",
             "usable_as_current_fact": bool,
             "claim": "direct" | "supported" | "inference",
             "source": str | None,
             "current_id": id,          # only when superseded
             "disputed_with": [ids],    # only when disputed
             "warnings": [str]}         # empty when nothing is wrong
        """
        info = self.lineage.status(memory_id)
        basis = self.basis(memory_id)
        warnings = []
        if info["status"] == "superseded":
            warnings.append(f"Outdated: replaced by {short_id(info['current_id'])}. "
                            "It is history, not the current fact.")
        if info["disputed_with"] and info["status"] != "superseded":
            others = ", ".join(short_id(m) for m in info["disputed_with"])
            warnings.append(f"Disputed: conflicts with {others}, not yet resolved. Do not state it as fact.")
        if basis["laundered"]:
            warnings.append("Rests only on AI inferences with no evidence of their own.")
        elif basis["unsupported"]:
            warnings.append("AI inference with no supporting evidence.")
        warnings += [f"Needs review: {problem}." for problem in basis["stale"]]
        out = {
            "status": info["status"],
            "usable_as_current_fact": info["status"] == "current" and not basis["unsupported"] and not basis["stale"],
            "claim": basis["claim"],
            "source": basis["source"],
            "warnings": warnings,
        }
        if info["status"] == "superseded":
            out["current_id"] = info["current_id"]
        if info["disputed_with"] and info["status"] != "superseded":
            out["disputed_with"] = info["disputed_with"]
        return out

    def label(self, memory_id: str, trust: Optional[dict] = None) -> str:
        """Short capitalised label for text surfaces ('' when nothing is wrong)."""
        t = trust or self.resolve(memory_id)
        parts = []
        if t["status"] == "superseded":
            parts.append(f"OUTDATED (replaced by {short_id(t['current_id'])})")
        if t.get("disputed_with"):
            parts.append(f"DISPUTED (conflicts with {', '.join(short_id(m) for m in t['disputed_with'])})")
        if self.basis(memory_id)["unsupported"]:
            parts.append("INFERENCE, NO EVIDENCE")
        if self.basis(memory_id)["stale"] and t["status"] != "superseded":
            parts.append("NEEDS REVIEW (evidence changed)")
        return " ".join(parts)

    def annotate(self, results: list[dict], key: str = "id") -> list[dict]:
        """Add ``trust`` to every result dict (in place) and return them."""
        for r in results:
            if r.get(key):
                r["trust"] = self.resolve(r[key])
        return results
