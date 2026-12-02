"""Typed memory system with validation."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional


class MemoryType(Enum):
    """Supported memory types for structured storage."""

    INSTRUCTION = "instruction"
    FACT = "fact"
    DECISION = "decision"
    GOAL = "goal"
    COMMITMENT = "commitment"
    PREFERENCE = "preference"
    RELATIONSHIP = "relationship"
    CONTEXT = "context"
    EVENT = "event"
    LEARNING = "learning"
    OBSERVATION = "observation"
    ARTIFACT = "artifact"
    ERROR = "error"

    @classmethod
    def from_string(cls, value: str) -> MemoryType:
        try:
            return cls(value.lower())
        except ValueError:
            valid = ", ".join(t.value for t in cls)
            raise ValueError(f"Invalid memory type '{value}'. Choose from: {valid}")

    @classmethod
    def all_values(cls) -> list[str]:
        return [t.value for t in cls]


@dataclass
class TypedMemory:
    """Memory entry with type, validation, and versioning."""

    content: str
    memory_type: MemoryType
    confidence: float = 0.8
    source: str = "user"  # "user" | "ai" | "miner" | "conversation"
    tags: list[str] = field(default_factory=list)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    version: int = 1
    previous_version_id: Optional[str] = None

    def validate(self) -> tuple[bool, str]:
        """Return (is_valid, reason).  Empty reason means valid."""
        if not self.content or len(self.content.strip()) < 3:
            return False, "Content too short (minimum 3 characters)."

        if not 0.0 <= self.confidence <= 1.0:
            return False, f"Confidence {self.confidence} out of range [0, 1]."

        validators = {
            MemoryType.INSTRUCTION: self._validate_instruction,
            MemoryType.DECISION: self._validate_decision,
            MemoryType.PREFERENCE: self._validate_preference,
        }
        fn = validators.get(self.memory_type)
        if fn and not fn():
            return False, f"Type-specific validation failed for '{self.memory_type.value}'."

        return True, ""

    # Whole words only: "like" must not match "unlikely". These are cues that the text is
    # phrased as the type says, not proof of meaning.
    _INSTRUCTION = re.compile(r"\b(?:must|should|always|never|need to|required|do not|don't|do)\b", re.I)
    _DECISION = re.compile(r"\b(?:because|since|due to|based on|therefore|chosen|chose|decided)\b", re.I)
    _UNDECIDED = re.compile(r"\b(?:not|never|yet to)\s+(?:yet\s+)?(?:been\s+)?(?:decided|chosen|decide|choose)\b"
                            r"|\b(?:haven't|hasn't|didn't|undecided)\b", re.I)
    _PREFERENCE = re.compile(r"\b(?:prefers?|preferred|likes?|dislikes?|preference|favou?rs?|favou?rite|"
                             r"rather|instead)\b", re.I)

    def _validate_instruction(self) -> bool:
        return bool(self._INSTRUCTION.search(self.content))

    def _validate_decision(self) -> bool:
        return bool(self._DECISION.search(self.content)) and not self._UNDECIDED.search(self.content)

    def _validate_preference(self) -> bool:
        return bool(self._PREFERENCE.search(self.content))

    def to_tagged_text(self) -> str:
        """Original text with a type prefix and confidence stars (stored in drawers)."""
        from engram.shorthand import annotate_confidence

        return annotate_confidence(f"[{self.memory_type.value}] {self.content}", self._star_weight())

    def _star_weight(self) -> int:
        """Map confidence 0.0–1.0 to a 1–5 star scale."""
        return max(1, min(5, int(self.confidence * 4) + 1))

    def to_es_format(self) -> str:
        """Return ES-compressed representation with type prefix."""
        from engram.shorthand import compress

        compressed = compress(self.content, confidence=self._star_weight())
        return f"[{self.memory_type.value}] {compressed}"

    @staticmethod
    def auto_tag(content: str) -> list[str]:
        """Extract up to 5 key entities from content without any API call."""
        tags: set[str] = set()
        tags.update(re.findall(r"`([^`]+)`", content))
        tags.update(re.findall(r"\b[A-Z][a-z]+(?:[A-Z][a-z]+)+\b", content))  # CamelCase
        tags.update(re.findall(
            r"\b(?:auth|db|api|ui|cli|sdk|http|json|sql|ml|ai|cfg|env)\b",
            content.lower(),
        ))
        return list(tags)[:5]

    def to_drawer_metadata(self) -> dict[str, Any]:
        """Extra metadata to attach when storing as a Drawer."""
        return {
            "mem_type": self.memory_type.value,
            "confidence": self.confidence,
            "source": self.source,
            "tags": self.tags,
            "version": self.version,
            "previous_version_id": self.previous_version_id or "",
        }


def drawer_source(typed_source: str) -> str:
    """The provenance source (engram.relations.SOURCE_KINDS) for a typed memory's source.

    ``ai`` is an AI's conclusion, so ``inference``; the shared kinds pass
    through. Others (``miner``, ``conversation``, ``file``) say how it was
    collected, not how reliable it is, so they stay unrecorded rather than guessed.
    """
    from engram.relations import SOURCE_KINDS
    value = (typed_source or "").strip().lower()
    if value == "ai":
        return "inference"
    return value if value in SOURCE_KINDS else ""


class TypedMemoryStore:
    """Add and retrieve typed memories backed by the Engram château."""

    # Map MemoryType → closest Engram hall name
    _TYPE_TO_HALL: dict[MemoryType, str] = {
        MemoryType.INSTRUCTION: "advice",
        MemoryType.FACT: "facts",
        MemoryType.DECISION: "discoveries",
        MemoryType.GOAL: "advice",
        MemoryType.COMMITMENT: "advice",
        MemoryType.PREFERENCE: "preferences",
        MemoryType.RELATIONSHIP: "facts",
        MemoryType.CONTEXT: "facts",
        MemoryType.EVENT: "events",
        MemoryType.LEARNING: "discoveries",
        MemoryType.OBSERVATION: "discoveries",
        MemoryType.ARTIFACT: "facts",
        MemoryType.ERROR: "events",
    }

    def __init__(self, palace, backend) -> None:
        self.palace = palace
        self.backend = backend

    def add(self, memory: TypedMemory, wing: str, room: Optional[str] = None) -> str:
        """Validate and store a typed memory.  Returns the new drawer ID."""
        valid, reason = memory.validate()
        if not valid:
            raise ValueError(reason)

        from engram.chateau import Drawer

        hall = self._TYPE_TO_HALL.get(memory.memory_type, "facts")
        room_name = room or memory.memory_type.value

        auto_tags = TypedMemory.auto_tag(memory.content) if not memory.tags else []
        tags = list(memory.tags or auto_tags) + [f"type:{memory.memory_type.value}", f"src:{memory.source}"]
        if memory.version > 1:
            tags.append(f"v{memory.version}")

        drawer = Drawer(
            content=memory.to_tagged_text(),
            wing=wing,
            room=room_name,
            hall=hall,
            timestamp=memory.created_at.isoformat(),
            tags=tags,
            source=drawer_source(memory.source),
        )
        self.palace.save_drawer(drawer)

        meta = {
            "wing": wing,
            "room": room_name,
            "hall": hall,
            "timestamp": drawer.timestamp,
            "source": memory.source,
            **memory.to_drawer_metadata(),
        }
        from engram.indexing import index_drawer
        text = memory.content
        if getattr(self.palace, "redact", False):
            from engram.redact import redact_secrets
            text = redact_secrets(text)
        index_drawer(self.backend, drawer.id, text, meta)

        return drawer.id

    def search_by_type(
        self, query: str, memory_type: MemoryType, n: int = 10
    ) -> list[dict]:
        """Search within a specific memory type."""
        from engram.searcher import Searcher

        hall = self._TYPE_TO_HALL.get(memory_type, "facts")
        searcher = Searcher(self.backend, self.palace)
        return searcher.search(query, n=n, hall=hall)
