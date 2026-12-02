"""Write-time contradiction review: does a new memory compete with one already stored?

When a memory is saved, :func:`review_new_memory` takes the current memories
in the same wing that are close in meaning (the same search that gives
``possible_updates``) and keeps only those whose wording has the shape of a
competing claim about the same subject:

* **different value**: the same subject and predicate with a different value
  ("sessions are stored in Redis" / "... in Memcached"), or a stated change
  ("we migrated from SQLite to PostgreSQL", "replaced X with Y",
  "Y instead of X");
* **opposite polarity**: the same statement, once affirmed and once denied
  ("uses Stripe webhooks" / "does not use Stripe webhooks");
* **newer date**: the same fact with a different value, each dated
  ("as of March ... 5 engineers" / "as of June ... 8 engineers").

Similarity only picks the candidates. A candidate is reported only when one of
these shapes is found, and the checks are deterministic word rules: no model,
no network. Each finding carries a suggested action (``correct``: the new one
replaces it; ``dispute``: both stand, unresolved; ``unrelated``: both can be
true) and the call that carries it out. Nothing is linked here: deciding what
is true is the job of the agent or the user.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Optional

#: How many similar memories are checked, and how close they must be.
CANDIDATES = 10
MIN_SIMILARITY = 0.3

ACTIONS = ("correct", "dispute", "unrelated")

_ARTICLES = {"the", "a", "an"}
_AUX = {"do", "does", "did", "currently", "still", "also", "actually", "really", "just"}
_NEGATIONS = {"not", "no", "never", "none", "nobody", "nothing", "neither", "nor", "without",
              "nolonger", "anymore", "stopped", "quit", "dropped", "ceased"}
_CHANGE = {"now", "nolonger", "anymore", "stopped", "quit", "dropped", "ceased", "moved", "switched",
           "migrated", "changed", "replaced", "instead", "became", "become", "renamed", "updated",
           "rescheduled", "postponed", "upgraded", "downgraded", "ported", "converted",
           "transitioned", "shifted", "went"}
_STOP = {"is", "are", "was", "were", "be", "been", "being", "to", "of", "in", "on", "at", "for", "with",
         "and", "or", "but", "it", "its", "this", "that", "these", "those", "we", "our", "us", "they",
         "their", "i", "my", "me", "you", "your", "he", "she", "his", "her", "has", "have", "had",
         "will", "would", "should", "can", "could", "may", "might", "must", "by", "as", "from", "into",
         "about", "so", "there", "here", "which", "who", "what", "all", "every", "any", "some", "because",
         "than", "then", "if", "when", "decision", "note"}
# Predicates that usually hold several values at once: a different value is
# more likely an addition than a contradiction.
_MULTI = {"us", "lik", "lov", "enjoy", "ha", "hav", "support", "includ", "speak", "know", "contain",
          "play", "read", "visit", "attend", "integrat", "work"}

_MONTHS = {m: i for i, names in enumerate([
    ("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"), ("may",),
    ("jun", "june"), ("jul", "july"), ("aug", "august"), ("sep", "sept", "september"),
    ("oct", "october"), ("nov", "november"), ("dec", "december")], start=1) for m in names}
_MONTH_RE = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DATE_RES = [
    (re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b"), lambda g: (int(g[0]), int(g[1]), int(g[2]))),
    (re.compile(rf"\b({_MONTH_RE})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b", re.I),
     lambda g: (int(g[2]), _MONTHS[g[0].lower()], int(g[1]))),
    (re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_RE})\.?,?\s+(\d{{4}})\b", re.I),
     lambda g: (int(g[2]), _MONTHS[g[1].lower()], int(g[0]))),
    (re.compile(rf"\b({_MONTH_RE})\.?\s+(\d{{4}})\b", re.I), lambda g: (int(g[1]), _MONTHS[g[0].lower()], 0)),
    (re.compile(rf"\b({_MONTH_RE})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", re.I),
     lambda g: (0, _MONTHS[g[0].lower()], int(g[1]))),
    (re.compile(r"\bQ([1-4])\s+(\d{4})\b", re.I), lambda g: (int(g[1]), int(g[0]) * 3 - 2, 0)),
    (re.compile(r"\b((?:19|20)\d{2})\b"), lambda g: (int(g[0]), 0, 0)),
]
_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+#_/'’-]*")
_SENTENCE_RE = re.compile(r"(?<=[.!?;])\s+|\n+")
_VALUE = r"([A-Za-z0-9][\w.+#/-]*)"
_CHANGE_PATTERNS = [  # (pattern, group of the old value, group of the new value)
    (re.compile(rf"\bfrom\s+{_VALUE}\s+to\s+{_VALUE}", re.I), 1, 2),
    (re.compile(rf"\breplaced\s+{_VALUE}\s+with\s+{_VALUE}", re.I), 1, 2),
    (re.compile(rf"\b{_VALUE}\s+instead\s+of\s+{_VALUE}", re.I), 2, 1),
]


# ---------------------------------------------------------------------------
# Reading one sentence
# ---------------------------------------------------------------------------

def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 2:
            word = word[:-len(suffix)]
            break
    return word.rstrip("e") if len(word) > 2 else word


class _Sentence:
    """The words of one sentence, with its polarity, dates and change markers."""

    def __init__(self, text: str) -> None:
        self.text = text.strip()
        self.dates: list[tuple[str, tuple[int, int, int]]] = []
        rest = self.text
        for pattern, parse in _DATE_RES:
            for m in pattern.finditer(rest):
                self.dates.append((m.group(0), parse(m.groups())))
            rest = pattern.sub(" ", rest)
        rest = re.sub(r"\bno\s+longer\b", "nolonger", rest, flags=re.I)
        rest = re.sub(r"n[’']t\b", " not", re.sub(r"\b(won|can)[’']t\b", r"\1 not", rest, flags=re.I),
                      flags=re.I)
        raw = [w.rstrip(".,;:'’-") for w in _WORD_RE.findall(rest)]
        raw = [re.sub(r"[’']s$", "", w) for w in raw if w]
        lowered = [w.lower() for w in raw]
        self.negated = any(w in _NEGATIONS for w in lowered)
        self.changed = any(w in _CHANGE for w in lowered)
        # (stem, original word, is a stopword) for every word that carries the claim.
        self.words = [(_stem(lw), w, lw in _STOP) for w, lw in zip(raw, lowered)
                      if lw not in _ARTICLES | _AUX | _NEGATIONS | _CHANGE]
        self.stems = [s for s, _, _ in self.words]
        self.content = {s for s, _, stop in self.words if not stop}


def _sentences(text: str, limit: int = 40) -> list[_Sentence]:
    parts = [p for p in _SENTENCE_RE.split(text or "") if p and p.strip()]
    return [_Sentence(p) for p in parts[:limit]]


def _date_order(new: _Sentence, old: _Sentence) -> Optional[int]:
    """1 if *new* is dated later than *old*, -1 if earlier, 0 if the same, None if not comparable."""
    if not new.dates or not old.dates:
        return None
    a, b = new.dates[0][1], old.dates[0][1]
    if (a[0] == 0) != (b[0] == 0):
        return None
    if a == b:
        return 0
    return 1 if a > b else -1


# ---------------------------------------------------------------------------
# Comparing two sentences
# ---------------------------------------------------------------------------

def _finding(kind: str, new: _Sentence, old: _Sentence, action: str, why: str,
             values: Optional[dict] = None) -> dict:
    out = {"kind": kind, "existing_claim": old.text[:300], "new_claim": new.text[:300],
           "suggested_action": action, "why": why}
    if values:
        out["values"] = values
    return out


def _stated_change(new: _Sentence, old: _Sentence) -> Optional[dict]:
    """The new sentence says the value changed from one the old sentence states."""
    if old.negated:
        return None
    for pattern, old_group, new_group in _CHANGE_PATTERNS:
        m = pattern.search(new.text)
        if not m:
            continue
        before, after = m.group(old_group).rstrip(".,;:"), m.group(new_group).rstrip(".,;:")
        was, now = _stem(before.lower()), _stem(after.lower())
        if pattern is _CHANGE_PATTERNS[0][0] and not new.changed:
            continue  # "open from 9am to 5pm" is a range, not a change
        if was in old.stems and now not in old.stems and (old.content & new.content) - {was}:
            return _finding("different_value", new, old, "correct",
                            f"The new memory says this changed from {before} to {after}.",
                            {"existing": before, "new": after})
    return None


def _opposite_polarity(new: _Sentence, old: _Sentence) -> Optional[dict]:
    if new.negated == old.negated:
        return None
    shared = new.content & old.content
    if len(shared) < 2 or len(new.content ^ old.content) > 1:
        return None
    action = "correct" if new.changed else "dispute"
    which = "denies" if new.negated else "affirms"
    why = f"The new memory {which} what the existing one states."
    if action == "correct":
        why += " It also says this changed, so it may replace it."
    return _finding("opposite_polarity", new, old, action, why)


def _span_words(sentence: _Sentence, lo: int, hi: int) -> list[str]:
    return [orig for _, orig, stop in sentence.words[lo:hi] if not stop]


def _different_value(new: _Sentence, old: _Sentence) -> Optional[dict]:
    if new.negated or old.negated:
        return None  # two denials never compete; mixed polarity is handled above
    ops = SequenceMatcher(None, old.stems, new.stems, autojunk=False).get_opcodes()
    diffs = [op for op in ops if op[0] != "equal"]
    order = _date_order(new, old)
    if not diffs:  # same words: only a date can differ
        if order in (1, -1):
            values = {"existing": old.dates[0][0], "new": new.dates[0][0]}
            action = "correct" if new.changed else "dispute"
            return _finding("different_value", new, old, action,
                            "Same statement with a different date.", values)
        return None
    if len(diffs) != 1 or diffs[0][0] != "replace":
        return None  # added detail, or more than one difference: not one competing value
    _, i1, i2, j1, j2 = diffs[0]
    equal = sum(b - a for tag, a, b, _, _ in ops if tag == "equal")
    if i1 == 0 or equal < 2 or i2 - i1 > 4 or j2 - j1 > 4:
        return None  # the subject itself differs, or too little is shared
    was, now = _span_words(old, i1, i2), _span_words(new, j1, j2)
    if not was or not now:
        return None
    values = {"existing": " ".join(was), "new": " ".join(now)}
    if order in (1, -1):
        if order == 1:
            return _finding("newer_date", new, old, "correct",
                            "Same fact with a newer date in the new memory.", values)
        return _finding("newer_date", new, old, "unrelated",
                        "Same fact with an older date in the new memory: probably earlier history.", values)
    if new.changed:
        return _finding("different_value", new, old, "correct",
                        f"Same subject, value changed from {values['existing']} to {values['new']}.", values)
    if set(old.stems[:i1]) & _MULTI:
        return _finding("different_value", new, old, "unrelated",
                        "Same subject with a different value, but this kind of statement often "
                        "holds several values at once.", values)
    return _finding("different_value", new, old, "dispute",
                    f"Same subject with a different value: {values['existing']} vs {values['new']}.", values)


def compare(new_text: str, existing_text: str) -> Optional[dict]:
    """How *new_text* competes with *existing_text*, or None if it does not.

    Returns ``kind`` (``different_value``, ``opposite_polarity`` or
    ``newer_date``), the two sentences, ``values`` where there are two,
    ``why`` and ``suggested_action``. Word rules only; similarity is not
    looked at here.
    """
    olds = _sentences(existing_text)
    for new in _sentences(new_text):
        for old in olds:
            if not new.content & old.content:
                continue  # nothing in common: not about the same subject
            for check in (_stated_change, _opposite_polarity, _different_value):
                found = check(new, old)
                if found:
                    return found
    return None


# ---------------------------------------------------------------------------
# Reviewing a saved memory
# ---------------------------------------------------------------------------

def _actions(existing_id: str, new_id: str) -> dict:
    return {
        "correct": f"engram_supersede(old_id={existing_id!r}, new_id={new_id!r})",
        "dispute": f"engram_dispute(id_a={existing_id!r}, id_b={new_id!r})",
        "unrelated": "nothing to do; both stay current",
    }


def possible_conflicts(drawer, candidates: list[dict]) -> list[dict]:
    """Which *candidates* (similar current memories) make a claim competing with *drawer*."""
    out = []
    for cand in candidates:
        found = compare(drawer.content, cand["text"])
        if found:
            out.append({"id": cand["id"], "text": cand["text"][:300], "room": cand.get("room"),
                        "timestamp": cand.get("timestamp"), "similarity": cand.get("similarity"),
                        **found, "actions": _actions(cand["id"], drawer.id)})
    return out


def review_new_memory(backend, chateau, drawer, updates: int = 3) -> dict:
    """``possible_updates`` and ``possible_conflicts`` for a just-saved *drawer*, from one search.

    Nothing is linked: both lists are for the agent (or the user) to decide on.
    """
    from engram.lineage import UPDATE_MIN_SCORE, similar_current

    candidates = similar_current(backend, chateau, drawer, n=CANDIDATES, min_score=MIN_SIMILARITY)
    return {
        "possible_updates": [{**c, "text": c["text"][:300]} for c in candidates
                             if c["similarity"] >= UPDATE_MIN_SCORE][:updates],
        "possible_conflicts": possible_conflicts(drawer, candidates),
    }
