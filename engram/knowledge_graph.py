"""Temporal knowledge graph — SQLite-backed entity/relationship store.

Every fact is a triple: (subject, predicate, object) with temporal bounds
valid_from / valid_until, so we can answer "who owned the auth migration
on 2026-01-20?" without discarding the old record.

Usage::

    kg = KnowledgeGraph()
    kg.add("Kai", "works_on", "Orion", valid_from="2025-06-01")
    kg.invalidate("Kai", "works_on", "Orion", ended="2026-03-01")
    for triple in kg.query("Kai"):
        print(triple)
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from engram.config import ENGRAM_DIR

DB_PATH = ENGRAM_DIR / "kg.db"


def _instant(value: Optional[str]) -> Optional[datetime]:
    """An ISO 8601 date or time as a UTC instant; None if it can't be read.

    A date alone means its start (00:00 UTC); a time without an offset is UTC.
    """
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def check_time(name: str, value: Optional[str]) -> Optional[str]:
    """Refuse a date or time Engram could not compare, instead of storing it and getting it wrong."""
    if value and _instant(value) is None:
        raise ValueError(f"{name}: cannot read {value!r} as a date; use YYYY-MM-DD or an ISO 8601 time "
                         "such as 2026-03-01T09:00:00+00:00")
    return value


@dataclass
class Triple:
    """A temporal knowledge graph triple."""

    subject: str
    predicate: str
    object: str
    valid_from: Optional[str] = None
    valid_until: Optional[str] = None
    confidence: float = 1.0
    source: str = ""           # e.g. "miner", "manual", "conflict_resolver"
    id: Optional[int] = None   # set by DB on insert

    def is_active(self, at: Optional[str] = None) -> bool:
        """Return True if the triple is active at *at* (ISO date or time; default now).

        Times are compared as instants, so offsets count. A bound stored
        before dates were checked and that can't be read is compared as text,
        as before.
        """
        now_text = at or datetime.now(timezone.utc).isoformat()
        now = _instant(now_text)
        start, end = _instant(self.valid_from), _instant(self.valid_until)
        if self.valid_from:
            if (now < start) if (now and start) else (now_text < self.valid_from):
                return False
        if self.valid_until:
            if (now > end) if (now and end) else (now_text > self.valid_until):
                return False
        return True

    def to_dict(self) -> dict:
        return asdict(self)


class KnowledgeGraph:
    """Manages the temporal KG stored in ~/.engram/kg.db.

    Args:
        db_path: Path to the SQLite database (default: ~/.engram/kg.db).
    """

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self._path = (db_path or DB_PATH).expanduser()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)  # engram serve calls it from worker threads, one at a time
        self._conn.row_factory = sqlite3.Row
        self._create_schema()

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    def _create_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS triples (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                subject    TEXT NOT NULL,
                predicate  TEXT NOT NULL,
                object     TEXT NOT NULL,
                valid_from TEXT,
                valid_until TEXT,
                confidence REAL DEFAULT 1.0,
                source     TEXT DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_subject    ON triples(subject);
            CREATE INDEX IF NOT EXISTS idx_predicate  ON triples(predicate);
            CREATE INDEX IF NOT EXISTS idx_object     ON triples(object);
            """
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    def add(
        self,
        subject: str,
        predicate: str,
        obj: str,
        valid_from: Optional[str] = None,
        valid_until: Optional[str] = None,
        confidence: float = 1.0,
        source: str = "manual",
    ) -> Triple:
        """Insert a new triple.  Does NOT deduplicate — call :meth:`find`
        first if you want to avoid exact duplicates. Dates must be ISO 8601
        (raises ValueError otherwise)."""
        check_time("valid_from", valid_from)
        check_time("valid_until", valid_until)
        cur = self._conn.execute(
            """
            INSERT INTO triples (subject, predicate, object, valid_from, valid_until, confidence, source)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (subject, predicate, obj, valid_from, valid_until, confidence, source),
        )
        self._conn.commit()
        return Triple(
            subject=subject,
            predicate=predicate,
            object=obj,
            valid_from=valid_from,
            valid_until=valid_until,
            confidence=confidence,
            source=source,
            id=cur.lastrowid,
        )

    def invalidate(
        self,
        subject: str,
        predicate: str,
        obj: str,
        ended: Optional[str] = None,
    ) -> int:
        """Set valid_until on all matching active triples.

        Returns the number of rows updated.
        """
        ts = check_time("ended", ended) or datetime.now(timezone.utc).isoformat()
        ids = [t["id"] for t in self.would_invalidate(subject, predicate, obj, ended=ts)]
        self._conn.executemany("UPDATE triples SET valid_until = ? WHERE id = ?", [(ts, i) for i in ids])
        self._conn.commit()
        return len(ids)

    def would_invalidate(self, subject: str, predicate: str, obj: str, ended: Optional[str] = None) -> list[dict]:
        """The triples :meth:`invalidate` would end (as dicts, ``valid_until`` as it is now). Changes nothing."""
        ts = check_time("ended", ended) or datetime.now(timezone.utc).isoformat()
        end = _instant(ts)
        rows = self._conn.execute(
            "SELECT * FROM triples WHERE subject = ? AND predicate = ? AND object = ?",
            (subject, predicate, obj),
        ).fetchall()
        return [dict(r) for r in rows if not r["valid_until"]
                or ((_instant(r["valid_until"]) > end) if _instant(r["valid_until"]) else r["valid_until"] > ts)]

    def delete_by_id(self, triple_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM triples WHERE id = ?", (triple_id,))
        self._conn.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Read operations
    # ------------------------------------------------------------------

    def query(
        self,
        entity: str,
        predicate: Optional[str] = None,
        active_at: Optional[str] = None,
    ) -> list[Triple]:
        """Return all triples where entity is subject OR object.

        Args:
            entity:    Entity name to look up.
            predicate: Optionally filter by predicate.
            active_at: ISO datetime; if given, filter to active triples.
        """
        sql = "SELECT * FROM triples WHERE (subject=? OR object=?)"
        params: list = [entity, entity]
        if predicate:
            sql += " AND predicate=?"
            params.append(predicate)
        sql += " ORDER BY valid_from DESC"
        rows = self._conn.execute(sql, params).fetchall()
        triples = [self._row_to_triple(r) for r in rows]
        if active_at:
            triples = [t for t in triples if t.is_active(active_at)]
        return triples

    def find(
        self,
        subject: Optional[str] = None,
        predicate: Optional[str] = None,
        obj: Optional[str] = None,
    ) -> list[Triple]:
        """Exact lookup by any combination of SPO fields."""
        clauses, params = [], []
        if subject:
            clauses.append("subject=?")
            params.append(subject)
        if predicate:
            clauses.append("predicate=?")
            params.append(predicate)
        if obj:
            clauses.append("object=?")
            params.append(obj)
        sql = "SELECT * FROM triples"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC"
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_triple(r) for r in rows]

    def timeline(self, entity: str) -> list[Triple]:
        """Return all triples for *entity*, sorted chronologically."""
        triples = self.query(entity)
        triples.sort(key=lambda t: t.valid_from or "")
        return triples

    def all_triples(self) -> Iterator[Triple]:
        for row in self._conn.execute("SELECT * FROM triples ORDER BY id"):
            yield self._row_to_triple(row)

    def count(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM triples").fetchone()[0]

    def triples_missing_valid_from(self) -> list[Triple]:
        rows = self._conn.execute(
            "SELECT * FROM triples WHERE valid_from IS NULL"
        ).fetchall()
        return [self._row_to_triple(r) for r in rows]

    # ------------------------------------------------------------------
    # Conflict detection
    # ------------------------------------------------------------------

    def with_conflicts(self, triples: list[Triple]) -> list[dict]:
        """*triples* as dicts; a triple active now gains ``conflicts_with`` (the other
        values its subject and predicate also have now) when there are any."""
        current: dict[tuple, set] = {}
        for key in {(t.subject, t.predicate) for t in triples}:
            current[key] = {t.object for t in self.find(subject=key[0], predicate=key[1]) if t.is_active()}
        out = []
        for t in triples:
            d = t.to_dict()
            others = sorted(current[(t.subject, t.predicate)] - {t.object})
            if others and t.is_active():
                d["conflicts_with"] = others
            out.append(d)
        return out

    def detect_tenure_conflicts(self) -> list[dict]:
        """Find triples where the same (subject, predicate) has overlapping
        active periods with different objects."""
        conflicts = []
        # Group by subject + predicate
        rows = self._conn.execute(
            "SELECT DISTINCT subject, predicate FROM triples"
        ).fetchall()
        for row in rows:
            s, p = row[0], row[1]
            variants = self.find(subject=s, predicate=p)
            active = [t for t in variants if t.is_active()]
            if len(active) > 1 and len({t.object for t in active}) > 1:
                conflicts.append(
                    {
                        "type": "tenure_conflict",
                        "subject": s,
                        "predicate": p,
                        "active_triples": [t.to_dict() for t in active],
                    }
                )
        return conflicts

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_triple(row: sqlite3.Row) -> Triple:
        return Triple(
            id=row["id"],
            subject=row["subject"],
            predicate=row["predicate"],
            object=row["object"],
            valid_from=row["valid_from"],
            valid_until=row["valid_until"],
            confidence=row["confidence"],
            source=row["source"],
        )

    def close(self) -> None:
        self._conn.close()


if __name__ == "__main__":
    kg = KnowledgeGraph()
    t = kg.add("Kai", "works_on", "Orion", valid_from="2025-06-01")
    print("Added:", t)
    for triple in kg.query("Kai"):
        print(" ", triple)
    print("Total triples:", kg.count())
