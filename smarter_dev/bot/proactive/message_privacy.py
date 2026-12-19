"""Per-message privacy facts and the ledger that carries them across storage.

A member can allow only messages addressed to the bot ("replies and mentions
only"). Deciding needs three facts per message: its id, its author and
whether it is addressed to the bot. They come from Discord's metadata when
the message is read (:mod:`smarter_dev.bot.privacy.addressed`), never from
its text.

A model-visible text built from messages (a tool's transcript, a wake brief)
is ledgered: one segment per message, holding the number of lines it takes
and the facts of the messages it came from. The ledger is stored beside the
text as ``message_privacy`` metadata: on a tool return's own metadata, and on
a model request's metadata for its brief (with the index of the part it
describes). Each later read checks every segment against the current list,
so a message that becomes hidden is replaced by one ``[BLOCKED BY USER]``
line and an addressed message stays readable. The stored shape matches the
proactive-agent worker's, so either side reads the other's history.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

LEDGER_KEY = "message_privacy"

__all__ = [
    "LEDGER_KEY",
    "LedgeredText",
    "MessageFacts",
    "TextSegment",
    "ledger_from_metadata",
    "ledger_matches",
    "ledger_part_index",
    "message_hidden",
    "segment_hidden",
]


@dataclass(frozen=True)
class MessageFacts:
    """What the privacy decision needs to know about one Discord message."""

    message_id: str
    author_id: str
    addressed: bool

    def to_record(self) -> dict:
        return {
            "id": self.message_id,
            "author_id": self.author_id,
            "addressed": self.addressed,
        }

    @classmethod
    def from_record(cls, record: object) -> MessageFacts:
        if not isinstance(record, dict):
            raise ValueError("message facts must be an object")
        message_id = record.get("id")
        author_id = record.get("author_id")
        addressed = record.get("addressed")
        if not isinstance(message_id, str) or not isinstance(author_id, str):
            raise ValueError("message facts need string id and author_id")
        if not isinstance(addressed, bool):
            raise ValueError("message facts need a boolean addressed")
        return cls(message_id=message_id, author_id=author_id, addressed=addressed)


def message_hidden(blocked: Any, facts: MessageFacts) -> bool:
    """The current list's decision for one message."""
    return blocked.is_blocked(
        facts.author_id, facts.message_id, directed=facts.addressed
    )


def segment_hidden(blocked: Any, segment: TextSegment) -> bool:
    """Whether the current list withholds this segment: an unverified one
    whenever any member's messages may be hidden, otherwise when any of its
    messages is hidden."""
    if segment.unverified and blocked.has_restrictions:
        return True
    return any(message_hidden(blocked, facts) for facts in segment.messages)


@dataclass(frozen=True)
class TextSegment:
    """``lines`` consecutive lines of a text, written from ``messages``.

    ``unverified``: written from members' messages whose sources were not
    recorded; withheld as soon as any rule applies.
    """

    lines: int
    messages: tuple[MessageFacts, ...]
    unverified: bool = False

    def to_record(self) -> dict:
        record: dict = {
            "lines": self.lines,
            "messages": [facts.to_record() for facts in self.messages],
        }
        if self.unverified:
            record["unverified"] = True
        return record

    @classmethod
    def from_record(cls, record: object) -> TextSegment:
        if not isinstance(record, dict):
            raise ValueError("a segment must be an object")
        lines = record.get("lines")
        messages = record.get("messages")
        unverified = record.get("unverified", False)
        if not isinstance(lines, int) or isinstance(lines, bool) or lines < 1:
            raise ValueError("a segment needs a positive line count")
        if not isinstance(messages, list):
            raise ValueError("a segment needs a message list")
        if not isinstance(unverified, bool):
            raise ValueError("a segment's unverified mark must be a boolean")
        return cls(
            lines=lines,
            messages=tuple(MessageFacts.from_record(item) for item in messages),
            unverified=unverified,
        )


def _line_count(text: str) -> int:
    return text.count("\n") + 1


@dataclass(frozen=True)
class LedgeredText:
    """A model-visible text and the segment ledger that describes it."""

    text: str
    segments: tuple[TextSegment, ...]

    @classmethod
    def from_parts(cls, parts: list[tuple[str, tuple[MessageFacts, ...]]]) -> LedgeredText:
        """Join ``(text, facts)`` parts with newlines, one segment each."""
        return cls(
            text="\n".join(text for text, _ in parts),
            segments=tuple(
                TextSegment(lines=_line_count(text), messages=facts) for text, facts in parts
            ),
        )

    @classmethod
    def unverified(cls, text: str) -> LedgeredText:
        """A text written from members' messages nobody recorded."""
        return cls(
            text=text,
            segments=(TextSegment(lines=_line_count(text), messages=(), unverified=True),),
        )

    @classmethod
    def plain(cls, text: str) -> LedgeredText:
        """A text written from no Discord message (headers, notices)."""
        return cls.from_parts([(text, ())])

    def metadata(self) -> dict:
        return {LEDGER_KEY: {"segments": [segment.to_record() for segment in self.segments]}}

    def request_metadata(self, part_index: int) -> dict:
        """The ledger as a model request's metadata, naming which of its
        parts (the brief) it describes: a user-prompt part has no metadata
        of its own."""
        ledger = self.metadata()[LEDGER_KEY]
        return {LEDGER_KEY: {"part": part_index, **ledger}}

    def message_ids(self) -> set[str]:
        return {facts.message_id for segment in self.segments for facts in segment.messages}

    def message_facts(self) -> tuple[MessageFacts, ...]:
        """Every message the text was written from, in order."""
        return tuple(facts for segment in self.segments for facts in segment.messages)

    def __add__(self, other: LedgeredText) -> LedgeredText:
        """The two texts on consecutive lines."""
        return LedgeredText(
            text=f"{self.text}\n{other.text}",
            segments=(*self.segments, *other.segments),
        )


def ledger_from_metadata(metadata: object) -> tuple[TextSegment, ...] | None:
    """The segments stored in a part's metadata; None when absent or invalid."""
    if not isinstance(metadata, dict):
        return None
    ledger = metadata.get(LEDGER_KEY)
    if not isinstance(ledger, dict) or not isinstance(ledger.get("segments"), list):
        return None
    try:
        return tuple(TextSegment.from_record(item) for item in ledger["segments"])
    except ValueError:
        return None


def ledger_part_index(metadata: object) -> int | None:
    """Which part of a model request its ledger describes; None when the
    request carries no valid ledger."""
    if ledger_from_metadata(metadata) is None:
        return None
    part_index = metadata[LEDGER_KEY].get("part")
    if not isinstance(part_index, int) or isinstance(part_index, bool):
        return None
    return part_index if part_index >= 0 else None


def ledger_matches(text: str, segments: tuple[TextSegment, ...]) -> bool:
    """Whether the segments' line counts add up to the text's."""
    return sum(segment.lines for segment in segments) == _line_count(text)
