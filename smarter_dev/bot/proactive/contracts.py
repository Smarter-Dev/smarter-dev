"""Versioned wire contracts shared with the extracted proactive agent.

The canonical JSON Schemas live under ``contracts/proactive/v1``.  These
Pydantic models are the bot-side generated representation and deliberately
contain no queue or agent implementation details.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from typing import Any
from typing import Literal
from uuid import UUID
from uuid import uuid4

from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field
from pydantic import SerializerFunctionWrapHandler
from pydantic import StringConstraints
from pydantic import field_validator
from pydantic import model_serializer

from smarter_dev.bot.proactive.notifications import Notification
from smarter_dev.bot.proactive.timestamps import as_utc

NotificationKind = Literal[
    "mention",
    "reply_to_bot",
    "watcher_summary",
    "new_messages",
    "mode_change",
    "instruction_expired",
    "recovery",
    "reaction",
    "channel_enabled",
]

# A summary the watcher (or a forum opener sent straight to the agent) wrote
# from members' messages: the kinds that carry ``source_message_ids``.
SUMMARY_KINDS = frozenset({"watcher_summary", "new_messages"})
MAX_SOURCE_MESSAGE_IDS = 1000
# What the agent reads instead of a summary whose sources cannot all be sent;
# the agent worker withholds an unverifiable summary with the same words.
WITHHELD_SUMMARY = (
    "A summary of channel activity was withheld: the messages it was written "
    "from could not all be checked against members' privacy choices."
)
SnowflakeId = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,20}$")]


def wire_summary(notification: Notification) -> tuple[str, tuple[str, ...]]:
    """The body to send and every message it was written from, in order.

    Only a summary carries sources, and only one whose ledger describes its
    body. One written from more messages than the wire holds is withheld:
    the worker could not check it.
    """
    if notification.kind not in SUMMARY_KINDS:
        return notification.body, ()
    source_ids = tuple(
        dict.fromkeys(
            facts.message_id
            for segment in notification.ledgered_body().segments
            for facts in segment.messages
        )
    )
    if len(source_ids) > MAX_SOURCE_MESSAGE_IDS:
        return WITHHELD_SUMMARY, ()
    return notification.body, source_ids


class RequestTokenUsage(BaseModel):
    """One provider request's tokens; cache reads and writes are a subset of
    input."""

    model_config = ConfigDict(extra="forbid")

    input_tokens: int = Field(0, ge=0)
    output_tokens: int = Field(0, ge=0)
    cache_read_tokens: int = Field(0, ge=0)
    cache_write_tokens: int = Field(0, ge=0)


class TokenUsage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_tokens: int = Field(0, ge=0)
    output_tokens: int = Field(0, ge=0)
    cache_read_tokens: int = Field(0, ge=0)
    # Optional, as ``requests``: the totals must match the requests' sums
    # for the ledger to price the requests one by one.
    cache_write_tokens: int = Field(0, ge=0)
    # Each provider request's own counts, which the ledger prices one by one
    # (a long-context tier is decided per request). Optional: bots from
    # before #211 never send it.
    requests: list[RequestTokenUsage] | None = Field(None, max_length=1000)


class NotificationEnvelope(BaseModel):
    """One notification crossing from the bot to an agent worker."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    notification_id: UUID = Field(default_factory=uuid4)
    guild_id: str = Field(pattern=r"^[0-9]{1,20}$")
    channel_id: str = Field(pattern=r"^[0-9]{1,20}$")
    channel_name: str = Field(max_length=100)
    kind: NotificationKind
    created_at: datetime
    body: str
    message_ids: tuple[str, ...] = ()
    # Every message a summary was written from (``message_ids`` is only the
    # relevant subset), so the worker can check each against members'
    # privacy choices. Left off the wire when empty: a worker that predates
    # the field rejects an envelope carrying it.
    source_message_ids: tuple[SnowflakeId, ...] = Field(
        (), max_length=MAX_SOURCE_MESSAGE_IDS
    )
    wakes: bool
    passive: bool = False
    watcher_usage: dict[str, TokenUsage] = Field(default_factory=dict)
    trace_id: UUID = Field(default_factory=uuid4)

    @field_validator("created_at")
    @classmethod
    def normalize_created_at(cls, value: datetime) -> datetime:
        return as_utc(value)

    @field_validator("source_message_ids")
    @classmethod
    def sources_are_unique(cls, sources: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(sources)) != len(sources):
            raise ValueError("source_message_ids must not repeat an id")
        return sources

    @model_serializer(mode="wrap")
    def omit_empty_sources(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        serialized = handler(self)
        if not self.source_message_ids:
            return {
                key: value
                for key, value in serialized.items()
                if key != "source_message_ids"
            }
        return serialized

    @classmethod
    def from_notification(
        cls,
        notification: Notification,
        *,
        guild_id: str,
        passive: bool = False,
        watcher_usage: dict[str, dict] | None = None,
        notification_id: UUID | None = None,
        trace_id: UUID | None = None,
        send_source_message_ids: bool = False,
    ) -> NotificationEnvelope:
        """``send_source_message_ids`` puts a summary's sources on the wire
        (``PROACTIVE_SEND_SOURCE_MESSAGE_IDS``); off, the envelope is the
        one a worker that predates them accepts."""
        body, source_message_ids = (
            wire_summary(notification)
            if send_source_message_ids
            else (notification.body, ())
        )
        return cls(
            notification_id=notification_id or uuid4(),
            guild_id=guild_id,
            channel_id=notification.channel_id,
            channel_name=notification.channel_name,
            kind=notification.kind,
            created_at=notification.created_at,
            body=body,
            message_ids=notification.message_ids,
            source_message_ids=source_message_ids,
            wakes=notification.wakes,
            passive=passive,
            watcher_usage=watcher_usage or {},
            trace_id=trace_id or uuid4(),
        )

    def to_notification(self) -> Notification:
        return Notification(
            kind=self.kind,
            created_at=self.created_at,
            body=self.body,
            channel_id=self.channel_id,
            channel_name=self.channel_name,
            message_ids=self.message_ids,
            wakes=self.wakes,
        )


class ControlCommand(BaseModel):
    """A guild agent's request for the bot-owned watcher runtime."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    command_id: UUID = Field(default_factory=uuid4)
    guild_id: str = Field(pattern=r"^[0-9]{1,20}$")
    channel_id: str = Field(pattern=r"^[0-9]{1,20}$")
    mode: Literal["active", "passive"]
    minutes: int = Field(ge=0, le=1440)
    created_at: datetime
    trace_id: UUID = Field(default_factory=uuid4)
