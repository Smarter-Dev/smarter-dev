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
  mention or reply to the bot whose header names its message and its
  author. Its channel is the header's ``[channel_id=…]``, else a label that
  is a channel id, else the one channel of the guild with the label's name
  (headers written before the channel id was added). It is written again
  as the same notification only when Discord confirms that message, in a
  channel of this guild, by that author, still addressed to the bot (a
  reply: to the message the header names); otherwise, or when the channel
  is not one channel of the guild, it becomes the placeholder. Every other
  notification (a summary, a restart's quotes, the watch instructions)
  names no message it can be checked against and is kept as unverified
  text, withheld as soon as any member has a rule.

The stored text is used only for ids, so a continuation line made to look
like a header or another member's message, a saved quote, a thread title
or a message edited since, cannot carry old words through: a rebuilt
notification names its channel by id. A text whose messages cannot all be
asked about (Discord unreachable, or the per-read budget spent) is left as
stored, for the strict read.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from functools import reduce
from operator import add
from typing import Protocol

from pydantic_ai.messages import ModelMessage
from pydantic_ai.messages import ModelRequest
from pydantic_ai.messages import ModelResponse
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.messages import UserPromptPart

from smarter_dev.bot.privacy.addressed import identities_for
from smarter_dev.bot.privacy.attribution import MEMORY_NOTE_PREFIX
from smarter_dev.bot.proactive.channel_labels import WATCH_INSTRUCTIONS_TITLE
from smarter_dev.bot.proactive.environment import ChannelEnvironment
from smarter_dev.bot.proactive.message_privacy import LEDGER_KEY
from smarter_dev.bot.proactive.message_privacy import LedgeredText
from smarter_dev.bot.proactive.message_privacy import ledger_from_metadata
from smarter_dev.bot.proactive.message_privacy import ledger_matches
from smarter_dev.bot.proactive.message_privacy import ledger_part_index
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
    "CurrentGuild",
    "DiscordUnavailable",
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


class CurrentGuild(Protocol):
    """The guild whose history is read, as Discord holds it now. Each
    method raises :class:`DiscordUnavailable` when Discord cannot be asked."""

    async def message(self, channel_id: str, message_id: str) -> ChannelMessage | None:
        """The message; None when Discord no longer has it, the bot may not
        read it, or its channel is not one of this guild's."""

    async def channel_ids_by_name(self) -> dict[str, tuple[str, ...]]:
        """The ids of the guild's channels, by name."""


_TOOL_COMPLETED_AT = re.compile(r"^\[tool_completed_at=[^\]\n]+\]$")
# A transcript line (``proactive.transcript.render_transcript_line``) opens
# with its time and message id.
_LINE_MESSAGE_ID = re.compile(r"^\[[^\]\n]+\] \[id=([0-9]{1,22})\] ")
_SNOWFLAKE = re.compile(r"^[0-9]{1,22}$")
# A header label that is a channel id: the bot writes one for a channel it
# has no name for.
_CHANNEL_ID_LABEL = re.compile(r"^[0-9]{15,22}$")

# A rendered notification's first line
# (``notifications.render_ledgered_notification``): its channel label (a
# name, a thread title, which may hold brackets, or an id), the channel id
# for a mention or reply since that was added, its time and its kind.
_NOTIFICATION_HEADER = re.compile(
    r"(?:\[#(?P<channel_label>[^\n]*?)\] )?"
    r"(?:\[channel_id=(?P<channel_id>[0-9]{1,22})\] )?"
    r"\[[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+Z, (?P<kind>[a-z_]+)\] "
)
# What a mention's or reply's body says before the member's words
# (``notifications.mention_notification``, ``reply_notification``). A
# mention's is its header line, ending with the message it was sent in. A
# reply's quotes up to 120 characters of the bot's message, which may run
# over several lines, before the reply's own message id. The sender is the
# last ``(username …, id …)`` on the header line before that.
_MENTION_METADATA = re.compile(
    r"(?P<sender>[^\n]*) in message id=(?P<message_id>[0-9]{1,22}) "
    r"\(sent_at=[^)\n]+\):(?=\n|$)"
)
_REPLY_METADATA = re.compile(
    r"(?P<sender>[^\n]*) replied to "
    r"(?:one of your messages|your message id=(?P<target_id>[0-9]{1,22}) "
    r"\(sent_at=[^,)\n]+(?:, \"[\s\S]{0,120}?\")?\)) "
    r"with message id=(?P<message_id>[0-9]{1,22}) \(sent_at=[^)\n]+\):(?=\n|$)"
)
_METADATA_BY_KIND = {"mention": _MENTION_METADATA, "reply_to_bot": _REPLY_METADATA}
_SENDER = re.compile(r"\(username [^,\n]*, id ([0-9]{1,22})")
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
    """What one history read has asked Discord: each message at most once,
    by its channel and id, and the guild's channels at most once; at most
    :data:`MAX_RECHECKED_MESSAGES` questions in all."""

    guild: CurrentGuild
    current: dict[tuple[str, str], ChannelMessage | None] = field(default_factory=dict)
    channel_ids_by_name: dict[str, tuple[str, ...]] | None = None
    reachable: bool = True

    @property
    def asked(self) -> int:
        return len(self.current) + (self.channel_ids_by_name is not None)

    async def messages(
        self, wanted: list[tuple[str, str]]
    ) -> dict[tuple[str, str], ChannelMessage | None] | None:
        """Each wanted (channel id, message id) as Discord holds it now;
        None when they cannot all be asked about."""
        unasked = [key for key in dict.fromkeys(wanted) if key not in self.current]
        if unasked and (
            not self.reachable or self.asked + len(unasked) > MAX_RECHECKED_MESSAGES
        ):
            return None
        for channel_id, message_id in unasked:
            try:
                self.current[(channel_id, message_id)] = await self.guild.message(
                    channel_id, message_id
                )
            except DiscordUnavailable:
                self.reachable = False
                return None
        return {key: self.current[key] for key in wanted}

    async def guild_channel_ids_by_name(self) -> dict[str, tuple[str, ...]] | None:
        """The guild's channel ids by name; None when they cannot be asked
        about."""
        if self.channel_ids_by_name is None:
            if not self.reachable or self.asked + 1 > MAX_RECHECKED_MESSAGES:
                return None
            try:
                self.channel_ids_by_name = await self.guild.channel_ids_by_name()
            except DiscordUnavailable:
                self.reachable = False
                return None
        return self.channel_ids_by_name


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
        message = current[(channel_id, message_id)]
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
    lines, and what its header claims about the message it was written
    from. ``kind`` is set only for a mention or reply whose header names
    its message and author."""

    lines: tuple[str, ...]
    kind: str = ""
    channel_label: str = ""
    channel_id: str = ""
    message_id: str = ""
    author_id: str = ""
    # The bot's message a reply names; "" when it names none.
    target_id: str = ""

    @property
    def names_a_message(self) -> bool:
        return bool(self.kind)

    @property
    def needs_channel_names(self) -> bool:
        """Whether only its channel's name says where its message is."""
        return (
            self.names_a_message
            and not self.channel_id
            and not _CHANNEL_ID_LABEL.match(self.channel_label)
        )

    def channel(self, channel_ids_by_name: dict[str, tuple[str, ...]] | None) -> str:
        """The channel its message is in: the header's channel id, a label
        that is one, or the one channel of the guild with the label's name;
        "" when none of those says."""
        if self.channel_id:
            return self.channel_id
        if _CHANNEL_ID_LABEL.match(self.channel_label):
            return self.channel_label
        named = (channel_ids_by_name or {}).get(self.channel_label, ())
        return named[0] if len(named) == 1 else ""


def _line_starts(text: str) -> list[int]:
    starts = [0]
    starts.extend(index + 1 for index, char in enumerate(text) if char == "\n")
    return starts


def _metadata_claims(text: str, header: re.Match) -> tuple[int, dict[str, str]] | None:
    """Where a mention's or reply's metadata ends in ``text``, and the
    message, author and replied-to message it names; None for any other
    kind, or a header whose body does not read as its kind's."""
    pattern = _METADATA_BY_KIND.get(header["kind"])
    metadata = pattern.match(text, header.end()) if pattern is not None else None
    if metadata is None:
        return None
    senders = _SENDER.findall(metadata["sender"])
    if not senders:
        return None
    return metadata.end(), {
        "message_id": metadata["message_id"],
        "author_id": senders[-1],
        "target_id": metadata.groupdict().get("target_id") or "",
    }


def _saved_notifications(
    text: str,
) -> tuple[tuple[str, ...], tuple[_SavedNotification, ...]]:
    """The lines before the first notification, and each notification after
    them. A header line starts a notification; the watch instructions
    heading starts a block of its own. A mention's or reply's metadata
    (a reply's quote of the bot may run over several lines) is never read
    as the start of another notification."""
    lines = text.split("\n")
    starts = _line_starts(text)
    leading: list[str] = []
    blocks: list[tuple[dict[str, str], list[str]]] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        header = _NOTIFICATION_HEADER.match(
            text, starts[index], starts[index] + len(line)
        )
        if header is None and line != WATCH_INSTRUCTIONS_TITLE:
            (blocks[-1][1] if blocks else leading).append(line)
            index += 1
            continue
        claims = _metadata_claims(text, header) if header is not None else None
        if claims is None:
            blocks.append(({}, [line]))
            index += 1
            continue
        metadata_end, named = claims
        metadata_lines = text.count("\n", starts[index], metadata_end) + 1
        blocks.append(
            (
                {
                    "kind": header["kind"],
                    "channel_label": header["channel_label"] or "",
                    "channel_id": header["channel_id"] or "",
                    **named,
                },
                lines[index : index + metadata_lines],
            )
        )
        index += metadata_lines
    return tuple(leading), tuple(
        _SavedNotification(lines=tuple(block_lines), **claimed)
        for claimed, block_lines in blocks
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
    that author, still addressed to the bot the way its kind says, and a
    reply to the message its header names."""
    if message is None or message.blocked:
        return False
    if message.id != saved.message_id or message.author_id != saved.author_id:
        return False
    if not message.addressed_to_bot:
        return False
    if saved.kind == "mention":
        return identities_for(bot_user_id).mention_counts(
            message.mention_user_ids, message.id, message.content
        )
    if message.reply_to_id is None:
        return False
    return not saved.target_id or message.reply_to_id == saved.target_id


def _current_notification(
    saved: _SavedNotification, channel_id: str, message: ChannelMessage
) -> Notification:
    """The saved mention or reply as the bot would write it from ``message``
    now, its channel named by id: the saved label may be a title someone
    else wrote. A reply names the bot's message without quoting it."""
    if saved.kind == "mention":
        return mention_notification(message, channel_id)
    return reply_notification(message, None, channel_id)


def _rebuilt_notification(
    saved: _SavedNotification,
    channel_ids_by_name: dict[str, tuple[str, ...]] | None,
    current: dict[tuple[str, str], ChannelMessage | None],
    bot_user_id: str,
) -> LedgeredText:
    if not saved.names_a_message:
        return LedgeredText.unverified("\n".join(saved.lines))
    channel_id = saved.channel(channel_ids_by_name)
    message = current.get((channel_id, saved.message_id)) if channel_id else None
    if not _confirmed(saved, message, bot_user_id):
        return LedgeredText.plain(BLOCKED_PLACEHOLDER)
    return render_ledgered_notification(
        _current_notification(saved, channel_id, message)
    )


async def _rebuilt_notification_list(
    text: str, lookups: _DiscordLookups, bot_user_id: str
) -> LedgeredText | None:
    """A stored brief or notification read written again, its mentions and
    replies from Discord; None when it names no mention or reply, or Discord
    cannot be asked about them all."""
    leading, notifications = _saved_notifications(text)
    naming = [saved for saved in notifications if saved.names_a_message]
    if not naming:
        return None
    channel_ids_by_name = None
    if any(saved.needs_channel_names for saved in naming):
        channel_ids_by_name = await lookups.guild_channel_ids_by_name()
        if channel_ids_by_name is None:
            return None
    wanted = [
        (channel_id, saved.message_id)
        for saved in naming
        if (channel_id := saved.channel(channel_ids_by_name))
    ]
    current = await lookups.messages(wanted)
    if current is None:
        return None
    return reduce(
        add,
        [
            *_leading_text(leading),
            *(
                _rebuilt_notification(saved, channel_ids_by_name, current, bot_user_id)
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
    guild: CurrentGuild,
    *,
    bot_user_id: str,
) -> list[ModelMessage]:
    """A copy of ``messages`` with every channel read, wake brief and
    notification read whose ledger cannot be used written again from
    ``guild`` as Discord holds it now, each message (and the guild's
    channels) asked about at most once and at most
    :data:`MAX_RECHECKED_MESSAGES` questions in all. A text whose messages cannot all
    be asked about is left as stored, for the strict read."""
    channel_by_call = _channel_by_tool_call(messages)
    lookups = _DiscordLookups(guild)
    checked: list[ModelMessage] = []
    for message in messages:
        if isinstance(message, ModelRequest):
            message = await _rechecked_request(
                message, channel_by_call, lookups, bot_user_id
            )
        checked.append(message)
    return checked
