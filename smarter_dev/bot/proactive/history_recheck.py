"""Rebuild stored history from Discord when its ledger cannot be used.

The agent's stored history keeps a ``message_privacy`` ledger beside every
text built from members' messages
(:mod:`smarter_dev.bot.proactive.message_privacy`). A text stored without
one, or with one whose line counts do not add up to its text, cannot be
checked one message at a time, so the read-side check withholds it whole
while any member's messages may be hidden
(:func:`smarter_dev.bot.privacy.gate.blank_proactive_messages`).

Before that check, :func:`rechecked_through_discord` asks Discord about the
messages such a text names and writes the text again from what Discord
holds now, with a fresh ledger:

- A channel read (``channel_history``, ``lookup_message``): every message
  its transcript lines name, in the channel its tool call named. A message
  Discord no longer has becomes the placeholder.
- A wake brief or a notification read (``read_notifications``): every
  mention or reply to the bot whose header names its channel, its message
  and its author. It is written again as the same notification only when
  Discord confirms that message, by that author, still addressed to the
  bot; otherwise it becomes the placeholder. Every other notification
  (a summary, a restart's quotes, the watch instructions) names no message
  it can be checked against and is kept as unverified text, withheld as
  soon as any member has a rule.

The stored text is used only for ids, so a continuation line made to look
like a header or another member's message, a saved quote, or a message
edited since, cannot carry old words through. A text whose messages cannot
all be asked about (Discord unreachable, or the per-read budget spent) is
left as stored, for the strict read.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from functools import reduce
from operator import add

from pydantic_ai.messages import ModelMessage
from pydantic_ai.messages import ModelRequest
from pydantic_ai.messages import ModelResponse
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.messages import UserPromptPart

from smarter_dev.bot.privacy.attribution import MEMORY_NOTE_PREFIX
from smarter_dev.bot.proactive.environment import ChannelEnvironment
from smarter_dev.bot.proactive.message_privacy import LEDGER_KEY
from smarter_dev.bot.proactive.message_privacy import LedgeredText
from smarter_dev.bot.proactive.message_privacy import ledger_from_metadata
from smarter_dev.bot.proactive.message_privacy import ledger_matches
from smarter_dev.bot.proactive.message_privacy import ledger_part_index
from smarter_dev.bot.proactive.notifications import CHANNEL_ID_HEADER_KINDS
from smarter_dev.bot.proactive.notifications import Notification
from smarter_dev.bot.proactive.notifications import mention_notification
from smarter_dev.bot.proactive.notifications import render_ledgered_notification
from smarter_dev.bot.proactive.notifications import reply_notification
from smarter_dev.bot.proactive.types import ChannelMessage
from smarter_dev.shared.privacy_purge import BLOCKED_PLACEHOLDER

__all__ = [
    "MAX_RECHECKED_MESSAGES",
    "NOTIFICATION_TOOLS",
    "TRANSCRIPT_TOOLS",
    "DiscordUnavailable",
    "FetchCurrentMessage",
    "rechecked_through_discord",
]

# The tools whose returns are transcript lines, one message each.
TRANSCRIPT_TOOLS = frozenset({"channel_history", "lookup_message"})
# The tools whose returns are rendered notifications, like a wake brief's.
NOTIFICATION_TOOLS = frozenset({"read_notifications"})
# How many messages one history read may ask Discord about. A text that
# needs more than are left stays as stored, for the strict read.
MAX_RECHECKED_MESSAGES = 100


class DiscordUnavailable(Exception):
    """Discord could not be asked about a message. Not raised when Discord
    answers that the message is gone or the bot may not read it."""


# (channel id, message id) -> the message as Discord holds it now, or None
# when Discord no longer has it or the bot may not read it. Raises
# DiscordUnavailable when Discord cannot be asked.
FetchCurrentMessage = Callable[[str, str], Awaitable[ChannelMessage | None]]

_TOOL_COMPLETED_AT = re.compile(r"^\[tool_completed_at=[^\]\n]+\]$")
# A transcript line (``proactive.transcript.render_transcript_line``) opens
# with its time and message id.
_LINE_MESSAGE_ID = re.compile(r"^\[[^\]\n]+\] \[id=([0-9]{1,22})\] ")
_SNOWFLAKE = re.compile(r"^[0-9]{1,22}$")

# A rendered notification's first line
# (``notifications.render_ledgered_notification``): its channel, the channel
# id for a mention or reply, its time and its kind.
_NOTIFICATION_HEADER = re.compile(
    r"^(?:\[#(?P<channel_name>[^\]\n]*)\] )?"
    r"(?:\[channel_id=(?P<channel_id>[0-9]{1,22})\] )?"
    r"\[[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+Z, (?P<kind>[a-z_]+)\] "
)
# The message a mention or reply was sent in, and its author: the last of
# each on the header line, as the body ends with them.
_SENT_MESSAGE = re.compile(r" (?:in|with) message id=([0-9]{1,22}) \(sent_at=")
_SENDER = re.compile(r"\(username [^,\n]*, id ([0-9]{1,22})")
_WATCH_INSTRUCTIONS_HEADING = "YOUR WATCH INSTRUCTIONS BY CHANNEL:"
# The lines a notification list opens with, written from no message.
_NOTIFICATION_LIST_LINES = (
    _TOOL_COMPLETED_AT,
    re.compile(r"^NOTIFICATIONS since your last wake \(oldest first\):$"),
    re.compile(r"^\([0-9]+ older notifications were dropped\)$"),
    re.compile(
        r"^Most recent notification: [^\s]+ "
        r"\(approximate current time; delivery may be delayed\)\.$"
    ),
    re.compile(r"^No new notifications\.$"),
)


@dataclass
class _DiscordLookups:
    """The messages one history read has asked Discord about, at most
    :data:`MAX_RECHECKED_MESSAGES`, each asked once."""

    fetch_current_message: FetchCurrentMessage
    current: dict[str, ChannelMessage | None] = field(default_factory=dict)
    reachable: bool = True

    async def messages(
        self, wanted: list[tuple[str, str]]
    ) -> dict[str, ChannelMessage | None] | None:
        """Each wanted (channel id, message id) as Discord holds it now, by
        message id; None when they cannot all be asked about."""
        unasked = [
            (channel_id, message_id)
            for channel_id, message_id in dict.fromkeys(wanted)
            if message_id not in self.current
        ]
        if unasked and (
            not self.reachable
            or len(self.current) + len(unasked) > MAX_RECHECKED_MESSAGES
        ):
            return None
        for channel_id, message_id in unasked:
            try:
                self.current[message_id] = await self.fetch_current_message(
                    channel_id, message_id
                )
            except DiscordUnavailable:
                self.reachable = False
                return None
        return {message_id: self.current[message_id] for _, message_id in wanted}


# -- channel reads ------------------------------------------------------------


def _channel_by_tool_call(messages: list[ModelMessage]) -> dict[str, str]:
    """The channel each stored channel-tool call named, by its call id."""
    channels: dict[str, str] = {}
    for message in messages:
        if not isinstance(message, ModelResponse):
            continue
        for part in message.parts:
            if isinstance(part, ToolCallPart) and part.tool_name in TRANSCRIPT_TOOLS:
                channel_id = str(part.args_as_dict().get("channel_id", ""))
                if _SNOWFLAKE.match(channel_id):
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


async def _rebuilt_channel_read(
    text: str, channel_id: str, lookups: _DiscordLookups, bot_user_id: str
) -> LedgeredText | None:
    """A stored channel read written again from the messages Discord holds
    now; None when it names none or they cannot all be asked about."""
    message_ids = _named_message_ids(text)
    if not message_ids:
        return None
    current = await lookups.messages(
        [(channel_id, message_id) for message_id in message_ids]
    )
    if current is None:
        return None
    environment = ChannelEnvironment(
        visible=[message for message in current.values() if message is not None],
        bot_user_id=bot_user_id,
    )
    first_line = text.split("\n", 1)[0]
    pieces = (
        [LedgeredText.plain(first_line)] if _TOOL_COMPLETED_AT.match(first_line) else []
    )
    for message_id in message_ids:
        message = current[message_id]
        pieces.append(
            environment.render_ledgered([message])
            if message is not None
            else LedgeredText.plain(BLOCKED_PLACEHOLDER)
        )
    return reduce(add, pieces)


# -- wake briefs and notification reads ---------------------------------------


@dataclass(frozen=True)
class _SavedNotification:
    """One stored notification (or the watch instructions after them): its
    lines, and what its header line claims."""

    lines: tuple[str, ...]
    kind: str = ""
    channel_name: str = ""
    channel_id: str = ""
    message_id: str = ""
    author_id: str = ""

    @property
    def askable(self) -> bool:
        """A mention or reply whose header names its channel, message and
        author, so Discord can confirm it."""
        return (
            self.kind in CHANNEL_ID_HEADER_KINDS
            and bool(self.channel_id)
            and bool(self.message_id)
            and bool(self.author_id)
        )


def _saved_notification(header: re.Match, lines: tuple[str, ...]) -> _SavedNotification:
    """What a notification's header line claims: the last sent message on
    it, and the last author before that."""
    first_line = lines[0]
    sent_matches = list(_SENT_MESSAGE.finditer(first_line))
    sent = sent_matches[-1] if sent_matches else None
    senders = _SENDER.findall(first_line[: sent.start()]) if sent else []
    return _SavedNotification(
        lines=lines,
        kind=header["kind"],
        channel_name=header["channel_name"] or "",
        channel_id=header["channel_id"] or "",
        message_id=sent[1] if sent else "",
        author_id=senders[-1] if senders else "",
    )


def _saved_notifications(
    text: str,
) -> tuple[tuple[str, ...], tuple[_SavedNotification, ...]]:
    """The lines before the first notification, and each notification after
    them. A header line starts a notification; the watch instructions
    heading starts a block of its own."""
    leading: list[str] = []
    blocks: list[tuple[re.Match | None, list[str]]] = []
    for line in text.split("\n"):
        header = _NOTIFICATION_HEADER.match(line)
        if header is not None or line == _WATCH_INSTRUCTIONS_HEADING:
            blocks.append((header, [line]))
        elif blocks:
            blocks[-1][1].append(line)
        else:
            leading.append(line)
    return tuple(leading), tuple(
        _saved_notification(header, tuple(lines))
        if header is not None
        else _SavedNotification(lines=tuple(lines))
        for header, lines in blocks
    )


def _leading_text(lines: tuple[str, ...]) -> list[LedgeredText]:
    """The lines before the first notification: a notification list's own
    opening lines are plain; anything else (a memory block) is unverified."""
    pieces: list[LedgeredText] = []
    unverified: list[str] = []
    for line in lines:
        if any(pattern.match(line) for pattern in _NOTIFICATION_LIST_LINES):
            if unverified:
                pieces.append(LedgeredText.unverified("\n".join(unverified)))
                unverified = []
            pieces.append(LedgeredText.plain(line))
        else:
            unverified.append(line)
    if unverified:
        pieces.append(LedgeredText.unverified("\n".join(unverified)))
    return pieces


def _confirmed(
    saved: _SavedNotification, message: ChannelMessage | None, bot_user_id: str
) -> bool:
    """Whether Discord confirms the saved mention or reply: that message, by
    that author, still addressed to the bot the way its kind says."""
    if message is None or message.blocked:
        return False
    if message.id != saved.message_id or message.author_id != saved.author_id:
        return False
    if not message.addressed_to_bot:
        return False
    if saved.kind == "mention":
        return bot_user_id in message.mention_user_ids
    return message.reply_to_id is not None


def _current_notification(
    saved: _SavedNotification, message: ChannelMessage
) -> Notification:
    """The saved mention or reply as the bot would write it from ``message``
    now. A reply names the bot's message without quoting it."""
    if saved.kind == "mention":
        return mention_notification(message, saved.channel_id, saved.channel_name)
    return reply_notification(message, None, saved.channel_id, saved.channel_name)


def _rebuilt_notification(
    saved: _SavedNotification,
    current: dict[str, ChannelMessage | None],
    bot_user_id: str,
) -> LedgeredText:
    if not saved.askable:
        return LedgeredText.unverified("\n".join(saved.lines))
    message = current[saved.message_id]
    if not _confirmed(saved, message, bot_user_id):
        return LedgeredText.plain(BLOCKED_PLACEHOLDER)
    return render_ledgered_notification(_current_notification(saved, message))


async def _rebuilt_notification_list(
    text: str, lookups: _DiscordLookups, bot_user_id: str
) -> LedgeredText | None:
    """A stored brief or notification read written again, its mentions and
    replies from Discord; None when it holds no mention or reply Discord
    could confirm, or they cannot all be asked about."""
    leading, notifications = _saved_notifications(text)
    askable = [saved for saved in notifications if saved.askable]
    if not askable:
        return None
    current = await lookups.messages(
        [(saved.channel_id, saved.message_id) for saved in askable]
    )
    if current is None:
        return None
    return reduce(
        add,
        [
            *_leading_text(leading),
            *(
                _rebuilt_notification(saved, current, bot_user_id)
                for saved in notifications
            ),
        ],
    )


# -- the history --------------------------------------------------------------


def _without_ledger(metadata: object) -> dict:
    if not isinstance(metadata, dict):
        return {}
    return {key: value for key, value in metadata.items() if key != LEDGER_KEY}


def _tool_return_unledgered(part: ToolReturnPart) -> bool:
    if not isinstance(part.content, str):
        return False
    segments = ledger_from_metadata(part.metadata)
    return segments is None or not ledger_matches(part.content, segments)


def _unledgered_brief_index(message: ModelRequest) -> int | None:
    """Which part of ``message`` is a brief its request's ledger does not
    describe; None when there is none, or when the request's ledger belongs
    to another part."""
    brief_index = next(
        (
            index
            for index, part in enumerate(message.parts)
            if isinstance(part, UserPromptPart)
            and isinstance(part.content, str)
            and not part.content.startswith(MEMORY_NOTE_PREFIX)
        ),
        None,
    )
    if brief_index is None:
        return None
    ledgered_index = ledger_part_index(message.metadata)
    if ledgered_index is None:
        return brief_index
    if ledgered_index != brief_index:
        return None
    segments = ledger_from_metadata(message.metadata)
    brief = message.parts[brief_index].content
    return None if ledger_matches(brief, segments) else brief_index


async def _rechecked_request(
    message: ModelRequest,
    channel_by_call: dict[str, str],
    lookups: _DiscordLookups,
    bot_user_id: str,
) -> ModelRequest:
    brief_index = _unledgered_brief_index(message)
    parts = list(message.parts)
    metadata = message.metadata
    rebuilt_any = False
    for index, part in enumerate(message.parts):
        if index == brief_index:
            rebuilt = await _rebuilt_notification_list(
                part.content, lookups, bot_user_id
            )
            if rebuilt is not None:
                parts[index] = replace(part, content=rebuilt.text)
                metadata = {
                    **_without_ledger(metadata),
                    **rebuilt.request_metadata(index),
                }
                rebuilt_any = True
            continue
        if not isinstance(part, ToolReturnPart) or not _tool_return_unledgered(part):
            continue
        rebuilt = None
        if part.tool_name in TRANSCRIPT_TOOLS and part.tool_call_id in channel_by_call:
            rebuilt = await _rebuilt_channel_read(
                part.content, channel_by_call[part.tool_call_id], lookups, bot_user_id
            )
        elif part.tool_name in NOTIFICATION_TOOLS:
            rebuilt = await _rebuilt_notification_list(
                part.content, lookups, bot_user_id
            )
        if rebuilt is not None:
            parts[index] = replace(
                part,
                content=rebuilt.text,
                metadata={**_without_ledger(part.metadata), **rebuilt.metadata()},
            )
            rebuilt_any = True
    if not rebuilt_any:
        return message
    return replace(message, parts=parts, metadata=metadata)


async def rechecked_through_discord(
    messages: list[ModelMessage],
    fetch_current_message: FetchCurrentMessage,
    *,
    bot_user_id: str,
) -> list[ModelMessage]:
    """A copy of ``messages`` with every channel read, wake brief and
    notification read whose ledger cannot be used written again from
    Discord, each message asked about at most once and at most
    :data:`MAX_RECHECKED_MESSAGES` in all. A text whose messages cannot all
    be asked about is left as stored, for the strict read."""
    channel_by_call = _channel_by_tool_call(messages)
    lookups = _DiscordLookups(fetch_current_message)
    checked: list[ModelMessage] = []
    for message in messages:
        if isinstance(message, ModelRequest):
            message = await _rechecked_request(
                message, channel_by_call, lookups, bot_user_id
            )
        checked.append(message)
    return checked
