"""Rebuild stored channel reads from Discord when their ledger cannot be used.

The agent's stored history keeps a ``message_privacy`` ledger beside every
channel read (:mod:`smarter_dev.bot.proactive.message_privacy`). A read
stored without one, or with one whose line counts do not add up to its text,
cannot be checked one message at a time, so the read-side check withholds it
whole while any member's messages may be hidden
(:func:`smarter_dev.bot.privacy.gate.blank_proactive_messages`).

Before that check, :func:`rechecked_through_discord` asks Discord for each
message such a read names (its channel comes from the tool call that made
it) and writes the read again from what Discord holds now: the current
author, content and addressedness, with a fresh ledger. The stored text is
used only for the message ids, so a continuation line made to look like
someone else's message, or a message edited since, cannot carry old words
through. A message Discord no longer has, or cannot be asked about, becomes
the placeholder. Summaries and quotes name no message and are not rebuilt.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable
from collections.abc import Callable
from dataclasses import replace
from functools import reduce
from operator import add

from pydantic_ai.messages import ModelMessage
from pydantic_ai.messages import ModelRequest
from pydantic_ai.messages import ModelResponse
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.messages import ToolReturnPart

from smarter_dev.bot.proactive.environment import ChannelEnvironment
from smarter_dev.bot.proactive.message_privacy import LEDGER_KEY
from smarter_dev.bot.proactive.message_privacy import LedgeredText
from smarter_dev.bot.proactive.message_privacy import ledger_from_metadata
from smarter_dev.bot.proactive.message_privacy import ledger_matches
from smarter_dev.bot.proactive.types import ChannelMessage
from smarter_dev.shared.privacy_purge import BLOCKED_PLACEHOLDER

__all__ = [
    "MAX_RECHECKED_MESSAGES",
    "TRANSCRIPT_TOOLS",
    "FetchCurrentMessage",
    "rechecked_through_discord",
]

# The tools whose returns are transcript lines, one message each.
TRANSCRIPT_TOOLS = frozenset({"channel_history", "lookup_message"})
# How many messages one history read may ask Discord about; the rest stay
# withheld.
MAX_RECHECKED_MESSAGES = 100
_TOOL_COMPLETED_AT = re.compile(r"^\[tool_completed_at=[^\]\n]+\]$")
# A transcript line (``proactive.transcript.render_transcript_line``) opens
# with its time and message id.
_LINE_MESSAGE_ID = re.compile(r"^\[[^\]\n]+\] \[id=([0-9]{1,22})\] ")
_CHANNEL_ID = re.compile(r"^[0-9]{1,22}$")

# (channel id, message id) -> the message as Discord holds it now, or None
# when Discord does not have it or cannot be asked.
FetchCurrentMessage = Callable[[str, str], Awaitable[ChannelMessage | None]]


def _needs_recheck(part: object) -> bool:
    if not isinstance(part, ToolReturnPart) or part.tool_name not in TRANSCRIPT_TOOLS:
        return False
    if not isinstance(part.content, str):
        return False
    segments = ledger_from_metadata(part.metadata)
    return segments is None or not ledger_matches(part.content, segments)


def _channel_by_tool_call(messages: list[ModelMessage]) -> dict[str, str]:
    """The channel each stored channel-tool call named, by its call id."""
    channels: dict[str, str] = {}
    for message in messages:
        if not isinstance(message, ModelResponse):
            continue
        for part in message.parts:
            if isinstance(part, ToolCallPart) and part.tool_name in TRANSCRIPT_TOOLS:
                channel_id = str(part.args_as_dict().get("channel_id", ""))
                if _CHANNEL_ID.match(channel_id):
                    channels[part.tool_call_id] = channel_id
    return channels


def _named_message_ids(text: str) -> list[str]:
    """The ids of the messages a stored transcript's lines name, in order."""
    return list(
        dict.fromkeys(
            match[1]
            for line in text.split("\n")
            if (match := _LINE_MESSAGE_ID.match(line))
        )
    )


def _without_ledger(metadata: object) -> dict:
    if not isinstance(metadata, dict):
        return {}
    return {key: value for key, value in metadata.items() if key != LEDGER_KEY}


def _rebuilt_read(
    part: ToolReturnPart,
    message_ids: list[str],
    current: dict[str, ChannelMessage | None],
    bot_user_id: str,
) -> ToolReturnPart:
    """``part`` written again from the messages Discord holds now."""
    verified = [
        current[message_id] for message_id in message_ids if current.get(message_id)
    ]
    environment = ChannelEnvironment(visible=verified, bot_user_id=bot_user_id)
    first_line = part.content.split("\n", 1)[0]
    pieces = (
        [LedgeredText.plain(first_line)] if _TOOL_COMPLETED_AT.match(first_line) else []
    )
    for message_id in message_ids:
        message = current.get(message_id)
        pieces.append(
            environment.render_ledgered([message])
            if message is not None
            else LedgeredText.plain(BLOCKED_PLACEHOLDER)
        )
    rebuilt = reduce(add, pieces)
    return replace(
        part,
        content=rebuilt.text,
        metadata={**_without_ledger(part.metadata), **rebuilt.metadata()},
    )


async def rechecked_through_discord(
    messages: list[ModelMessage],
    fetch_current_message: FetchCurrentMessage,
    *,
    bot_user_id: str,
) -> list[ModelMessage]:
    """A copy of ``messages`` with every channel read whose ledger cannot be
    used written again from Discord, each message fetched at most once and
    at most :data:`MAX_RECHECKED_MESSAGES` in all. A read whose channel or
    messages cannot be told is left for the strict read."""
    channel_by_call = _channel_by_tool_call(messages)
    current: dict[str, ChannelMessage | None] = {}
    checked: list[ModelMessage] = []
    for message in messages:
        if not isinstance(message, ModelRequest):
            checked.append(message)
            continue
        parts = []
        for part in message.parts:
            channel_id = (
                channel_by_call.get(part.tool_call_id) if _needs_recheck(part) else None
            )
            message_ids = _named_message_ids(part.content) if channel_id else []
            if not message_ids:
                parts.append(part)
                continue
            for message_id in message_ids:
                if message_id in current:
                    continue
                current[message_id] = (
                    await fetch_current_message(channel_id, message_id)
                    if len(current) < MAX_RECHECKED_MESSAGES
                    else None
                )
            parts.append(_rebuilt_read(part, message_ids, current, bot_user_id))
        checked.append(replace(message, parts=parts))
    return checked
