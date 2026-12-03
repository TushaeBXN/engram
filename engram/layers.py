"""L0–L3 memory stack — context layers loaded into AI sessions.

Layer  Content                            Size      When Loaded
───────────────────────────────────────────────────────────────
L0     Identity — who is this AI?         ~50 tok   Always
L1     Critical facts in ES               ~120 tok  Always
L2     Room recall — current project      On demand  When topic arises
L3     Deep semantic search               On demand  Explicit query

Total cold-start context: ~170 tokens (L0 + L1 only).

Usage::

    stack = LayerStack(palace, searcher)
    context = stack.wake_up(wing="myapp")   # → L0 + L1 text
    room_ctx = stack.load_room("myapp", "auth-migration")  # → L2
    deep = stack.deep_search("auth migration", wing="myapp")  # → L3
"""

from __future__ import annotations

from typing import Optional

from engram.chateau import HALL_TYPES, Chateau
from engram.config import ENGRAM_DIR, get_identity, load_config
from engram.fsio import atomic_write_text
from engram.searcher import Searcher
from engram.shorthand import compress

_L1_PATH = ENGRAM_DIR / "l1_facts.es"
CLOSET_DRAWERS = 20


def _l1_meta_path():
    return _L1_PATH.with_name(_L1_PATH.stem + ".meta.json")


def _closet_line(drawer, resolver) -> str:
    """One memory as it goes into a closet: compressed, with its truth label if something is wrong."""
    label = resolver.label(drawer.id)
    line = compress(drawer.text().strip())
    return f"[{label.lower()}] {line}" if label else line


def build_closets(palace: Chateau, wing: str, room: str, limit: int = CLOSET_DRAWERS) -> int:
    """Rebuild the ES closets of one room from its memories. Returns how many halls were written.

    Memories replaced by a correction are left out (they are history, and a
    closet has no room to say so). Disputed memories, unsupported inferences
    and memories whose evidence changed keep their label. Newest first, at
    most *limit* per hall. A hall whose memories are all outdated, or all
    deleted, gets an empty closet, so an older closet can't linger.
    """
    from engram.chateau import Closet
    from engram.trust import TrustResolver

    resolver = TrustResolver(palace)
    written = 0
    for hall in HALL_TYPES:
        drawers = list(palace.iter_drawers(wing=wing, room=room, hall=hall))
        if not drawers:
            # Every memory in this hall is gone: empty a closet that is still there, so it
            # cannot outlive the memories it summarised.
            if palace.closet_path(wing, room, hall).exists():
                palace.save_closet(Closet(content="", wing=wing, room=room, hall=hall))
                written += 1
            continue
        drawers.sort(key=lambda d: d.timestamp, reverse=True)
        lines = [_closet_line(d, resolver) for d in drawers
                 if resolver.lineage.status(d.id)["status"] != "superseded"][:limit]
        palace.save_closet(Closet(content="\n".join(lines), wing=wing, room=room, hall=hall))
        written += 1
    return written


def _trust_label(trust) -> str:
    """A compact label for a search result's ``trust`` field ('' when nothing is wrong)."""
    if not trust:
        return ""
    if trust["status"] == "superseded":
        return "OUTDATED"
    if trust["status"] == "disputed":
        return "DISPUTED"
    return "" if trust["usable_as_current_fact"] else "NEEDS REVIEW"


class LayerStack:
    """Manages the four memory layers for AI context injection.

    Args:
        palace:   The active Palace.
        searcher: Initialised Searcher.
        config:   Config dict.
    """

    def __init__(
        self, palace: Chateau, searcher: Searcher, config: Optional[dict] = None
    ) -> None:
        self.palace = palace
        self.searcher = searcher
        self.config = config or load_config()

    # ------------------------------------------------------------------
    # L0 — identity
    # ------------------------------------------------------------------

    def l0(self) -> str:
        """Return the L0 identity block (~50 tokens)."""
        identity = get_identity()
        if not identity:
            return "[L0] No identity set. Run `engram init` to configure."
        return f"[L0:identity]\n{identity}"

    def set_identity(self, text: str) -> None:
        """Write the L0 identity file."""
        from engram.config import IDENTITY_PATH, ensure_engram_dir
        ensure_engram_dir()
        atomic_write_text(IDENTITY_PATH, text.strip())

    # ------------------------------------------------------------------
    # L1 — critical facts
    # ------------------------------------------------------------------

    def l1(self) -> str:
        """Return the L1 critical facts block (~120 tokens in ES).

        Rebuilt first (for the same wing as last time) when a correction,
        dispute, evidence link or source change happened after it was built,
        so the wake-up note never carries a fact that has since been replaced.
        """
        if _L1_PATH.exists():
            from engram.trust import ledger_mtime
            if ledger_mtime(self.palace.path) > _L1_PATH.stat().st_mtime:
                import json
                try:
                    wing = json.loads(_l1_meta_path().read_text()).get("wing")
                except (OSError, ValueError):
                    wing = None
                self.rebuild_l1(wing=wing)
            return f"[L1:facts]\n{_L1_PATH.read_text().strip()}"
        return "[L1] No critical facts set. Run `engram wake-up` to generate."

    def rebuild_l1(self, wing: Optional[str] = None, n: int = 20, budget_tokens: Optional[int] = None) -> str:
        """Regenerate L1 from the most important recent facts, within a size budget.

        Candidates are ``facts`` memories that are pinned or under 30 days old.
        Pinned ones come first, then the newest. Facts are added until the
        compressed block reaches *budget_tokens* (default: the ``l1_budget_tokens``
        setting, 120; a token is estimated as 4 characters), so the wake-up note
        stays small however many facts qualify. A single fact longer than the
        whole budget is cut at a word boundary. Memories that have been
        replaced by a correction are skipped, and so is anything that is not
        safe to state as a current fact: disputed memories, unsupported
        inferences and memories whose evidence changed (engram.trust).
        """
        import json

        from engram.trust import TrustResolver

        if budget_tokens is None:
            budget_tokens = int(load_config().get("l1_budget_tokens", 120))
        budget_chars = max(40, budget_tokens * 4)
        resolver = TrustResolver(self.palace)
        candidates = [d for d in self.palace.iter_drawers(wing=wing, hall="facts")
                      if (d.pinned or d.age_days() < 30) and resolver.resolve(d.id)["usable_as_current_fact"]]
        pinned = [d for d in candidates if d.pinned]
        recent = sorted((d for d in candidates if not d.pinned), key=lambda d: d.timestamp, reverse=True)
        lines, used = [], 0
        for drawer in (pinned + recent)[:n]:
            line = compress(drawer.text().strip())
            if used + len(line) + 1 > budget_chars:
                if lines:
                    break
                line = line[:budget_chars].rsplit(" ", 1)[0]
            lines.append(line)
            used += len(line) + 1
        content = "\n".join(lines) if lines else "No critical facts available."
        _L1_PATH.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(_l1_meta_path(), json.dumps({"wing": wing}))
        atomic_write_text(_L1_PATH, content)
        return content

    # ------------------------------------------------------------------
    # L2 — room recall
    # ------------------------------------------------------------------

    def load_room(self, wing: str, room: str) -> str:
        """Load the L2 context for a specific room (closets for all halls).

        Closets built before the room's truth status last changed are
        rebuilt first, so a corrected fact never comes back from a closet.
        """
        from engram.trust import ledger_mtime

        built = [self.palace.closet_path(wing, room, hall) for hall in HALL_TYPES]
        built = [p.stat().st_mtime for p in built if p.exists()]
        if built and min(built) < ledger_mtime(self.palace.path):
            build_closets(self.palace, wing, room)
        parts = [f"[L2:room={wing}/{room}]"]
        for hall in HALL_TYPES:
            closet = self.palace.get_closet(wing, room, hall)
            if closet and closet.content.strip():
                parts.append(f"  [{hall}] {closet.content.strip()}")
        if len(parts) == 1:
            parts.append("  (no closet content — run `engram compress` to build)")
        return "\n".join(parts)

    def load_room_drawers(self, wing: str, room: str, n: int = 10) -> str:
        """Load raw drawer content for a room (more verbose than closets)."""
        parts = [f"[L2:room={wing}/{room}:raw]"]
        drawers = list(self.palace.iter_drawers(wing=wing, room=room))
        drawers.sort(key=lambda d: d.timestamp, reverse=True)
        for drawer in drawers[:n]:
            parts.append(f"  [{drawer.hall}] {drawer.text()[:300]}")
        return "\n".join(parts)

    # ------------------------------------------------------------------
    # L3 — deep search
    # ------------------------------------------------------------------

    def deep_search(
        self,
        query: str,
        wing: Optional[str] = None,
        n: int = 5,
    ) -> str:
        """Run semantic search and return formatted L3 context block."""
        results = self.searcher.search(query, n=n, wing=wing)
        if not results:
            return f"[L3:search='{query}']\n  No results found."
        parts = [f"[L3:search='{query}']"]
        for i, r in enumerate(results, 1):
            meta = r.get("metadata", {})
            loc = f"{meta.get('wing', '?')}/{meta.get('room', '?')}/{meta.get('hall', '?')}"
            score = r.get("final_score", 0.0)
            text = r.get("text", "")[:200]
            label = _trust_label(r.get("trust"))
            parts.append(f"  [{i}|{loc}|score={score:.3f}]{' ' + label if label else ''} {text}")
        return "\n".join(parts)

    # ------------------------------------------------------------------
    # Wake-up (L0 + L1)
    # ------------------------------------------------------------------

    def wake_up(self, wing: Optional[str] = None, rebuild_l1: bool = False) -> str:
        """Return the cold-start context block (L0 + L1, ~170 tokens)."""
        if rebuild_l1:
            self.rebuild_l1(wing=wing)
        return f"{self.l0()}\n\n{self.l1()}"


if __name__ == "__main__":
    from engram.backends import get_backend
    from engram.chateau import Chateau
    cfg = load_config()
    palace = Chateau()
    backend = get_backend(cfg["vector_backend"])
    searcher = Searcher(backend, palace, cfg)
    stack = LayerStack(palace, searcher, cfg)
    print(stack.wake_up())
