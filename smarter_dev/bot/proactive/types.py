"""Shared message and activation types for the proactive bot.

`ChannelMessage` mirrors the eval fixture JSONL schema (the eval keeps
calling it `FixtureMessage`); the activation dataclasses are the contract
between the wake loop and any bot implementation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from smarter_dev.bot.proactive.message_privacy import MessageFacts
from smarter_dev.bot.proactive.timestamps import utc_timestamp


@dataclass(frozen=True)
class ChannelAttachment:
    """A file on a channel message: enough for the agent to name it and read
    it with ``web_read``. ``url`` is Discord's signed CDN URL, which expires."""

    filename: str
    url: str
    content_type: str = ""
    size: int = 0

    @classmethod
    def from_record(cls, record: dict) -> ChannelAttachment:
        return cls(
            filename=record["filename"],
            url=record["url"],
            content_type=record.get("content_type", ""),
            size=record.get("size", 0),
        )

    def to_record(self) -> dict:
        return {
            "filename": self.filename,
            "url": self.url,
            "content_type": self.content_type,
            "size": self.size,
        }


@dataclass(frozen=True)
class ChannelMessage:
    """One channel message — replayed fixture line, live event, or an
    injected/sent bot response."""

    id: str
    timestamp: datetime
    author_id: str
    author_name: str
    author_display: str
    is_bot: bool
    content: str
    reply_to_id: str | None
    mention_user_ids: tuple[str, ...]
    mention_everyone: bool
    attachment_count: int
    sticker_count: int
    message_type: int
    reaction_counts: dict[str, int] = field(default_factory=dict)
    injected_bot_response: bool = False
    # Guild role names of the author, when the runtime knows them (live
    # gateway messages); fixtures and injected messages leave this empty.
    roles: tuple[str, ...] = ()
    # Attachment details for live messages; fixtures predating this field
    # carry only ``attachment_count``.
    attachments: tuple[ChannelAttachment, ...] = ()
    # A message whose author is on the blocked-users list: it keeps its
    # position (and its timestamp, for ordering) and nothing else. Every
    # renderer shows it as ``[BLOCKED BY USER]`` and no tool can address it.
    blocked: bool = False
    # Author of the replied-to message, when the converter saw it; kept in
    # memory only (never rendered) so a later re-check can drop the reply
    # marker once that author is blocked.
    reply_to_author_id: str | None = None
    # This message replied to a blocked member's message: its text may
    # answer them, so previews of it (reply and reaction notifications) are
    # dropped. In memory only, never rendered.
    replies_to_blocked: bool = False
    # From Discord's metadata (privacy.addressed.addressed_to_bot): a real
    # mention of the bot's own id or a direct reply to a message it wrote.
    # A member on "replies and mentions only" is read only through these.
    addressed_to_bot: bool = False

    @classmethod
    def from_record(cls, record: dict) -> ChannelMessage:
        return cls(
            id=record["id"],
            timestamp=datetime.fromisoformat(record["timestamp"]),
            author_id=record["author_id"],
            author_name=record["author_name"],
            author_display=record["author_display"],
            is_bot=record["is_bot"],
            content=record["content"],
            reply_to_id=record["reply_to_id"],
            mention_user_ids=tuple(record["mention_user_ids"]),
            mention_everyone=record["mention_everyone"],
            attachment_count=record["attachment_count"],
            sticker_count=record["sticker_count"],
            message_type=record["message_type"],
            reaction_counts=dict(record["reaction_counts"]),
            roles=tuple(record.get("roles", ())),
            attachments=tuple(
                ChannelAttachment.from_record(attachment)
                for attachment in record.get("attachments", ())
            ),
            blocked=bool(record.get("blocked", False)),
            addressed_to_bot=bool(record.get("addressed_to_bot", False)),
        )

    def privacy_facts(self) -> tuple[MessageFacts, ...]:
        """This message's facts for a ledger; none for a placeholder."""
        if self.blocked:
            return ()
        return (
            MessageFacts(
                message_id=self.id,
                author_id=self.author_id,
                addressed=self.addressed_to_bot,
            ),
        )

    def to_record(self) -> dict:
        """Dict shaped like a fixture JSONL line (for transcript rendering)."""
        record = {
            "id": self.id,
            "timestamp": utc_timestamp(self.timestamp),
            "author_id": self.author_id,
            "author_name": self.author_name,
            "author_display": self.author_display,
            "is_bot": self.is_bot,
            "content": self.content,
            "reply_to_id": self.reply_to_id,
            "mention_user_ids": list(self.mention_user_ids),
            "mention_everyone": self.mention_everyone,
            "attachment_count": self.attachment_count,
            "sticker_count": self.sticker_count,
            "reaction_counts": dict(self.reaction_counts),
            "message_type": self.message_type,
            "roles": list(self.roles),
            "attachments": [
                attachment.to_record() for attachment in self.attachments
            ],
        }
        if self.blocked:
            record["blocked"] = True
        else:
            record["addressed_to_bot"] = self.addressed_to_bot
        return record


def blocked_channel_message(timestamp: datetime) -> ChannelMessage:
    """A blocked author's message: a placeholder with no id, author or text."""
    return ChannelMessage(
        id="",
        timestamp=timestamp,
        author_id="",
        author_name="",
        author_display="",
        is_bot=False,
        content="",
        reply_to_id=None,
        mention_user_ids=(),
        mention_everyone=False,
        attachment_count=0,
        sticker_count=0,
        message_type=0,
        blocked=True,
    )


@dataclass(frozen=True)
class ActivationContext:
    channel_name: str
    guild_name: str
    bot_user_id: str
    activated_at: datetime
    history: list[ChannelMessage]
    new_messages: list[ChannelMessage]
    channel_id: str = ""


@dataclass(frozen=True)
class ProposedResponse:
    reply_to_id: str | None
    content: str
    channel_id: str = ""


@dataclass(frozen=True)
class ProposedReaction:
    message_id: str
    emoji: str
    channel_id: str = ""


@dataclass(frozen=True)
class ActivationResult:
    responses: list[ProposedResponse]
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    model_id: str
    # Claude's cache writes (a subset of input_tokens, like reads).
    cache_write_tokens: int = 0
    # Reactions are recorded in eval run records but not scored.
    reactions: tuple[ProposedReaction, ...] = ()
    # Multi-model adapters break usage down per model id here; cost
    # accounting prices each entry at its own list price.
    usage_by_model: dict[str, dict] | None = None
    # Adapter-specific extras (watcher decision, instruction updates, …).
    # Must be JSON-serializable.
    details: dict | None = None


class ProactiveBotAdapter(Protocol):
    async def activate(self, context: ActivationContext) -> ActivationResult: ...


def injected_response_message(
    response: ProposedResponse,
    *,
    bot_user_id: str,
    activated_at: datetime,
    activation_index: int,
    response_index: int,
) -> ChannelMessage:
    return ChannelMessage(
        id=f"injected-{activation_index}-{response_index}",
        timestamp=activated_at,
        author_id=bot_user_id,
        author_name="proactive-bot",
        author_display="proactive-bot",
        is_bot=True,
        content=response.content,
        reply_to_id=response.reply_to_id,
        mention_user_ids=(),
        mention_everyone=False,
        attachment_count=0,
        sticker_count=0,
        message_type=19 if response.reply_to_id else 0,
        injected_bot_response=True,
    )


FixtureMessage = ChannelMessage
