"""The one opt-out gate for the bot's agents and their memory (#100).

An agent here is an LLM with tools and memory (Zech, #100): the chat engine
in every mode and the proactive agent. Someone on the blocked-users list
(opted out from ``/privacy``, or deleted) must not have their Discord
messages read by an agent, and nothing about or from them may be written to
an agent's memory. Memory writers call :func:`refuses` before they persist
anything about or from a person and :func:`redact` on free text; stored
histories go through :func:`blank_model_messages` (chat) and
:func:`blank_proactive_messages` (proactive) when written and when read back.
Plain LLM calls without tools and memory (``/tldr``, ``/help``, ``/rules``,
the forum tagger, moderation triage) are not gated.

All of it reads the process-wide :class:`BlockedUsersCache`, so it fails
closed before the list has loaded and sees an opt-out from this process's
button at once. The web side has the same gate over the database in
:mod:`smarter_dev.web.privacy_gate`.

Opting out deletes nothing already held; that is the admin's deletion.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from pydantic_ai.messages import ModelMessage
from pydantic_ai.messages import ModelRequest
from pydantic_ai.messages import ModelResponse
from pydantic_ai.messages import SystemPromptPart
from pydantic_ai.messages import TextPart
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.messages import UserPromptPart

from smarter_dev.bot.privacy.attribution import MEMORY_NOTE_PREFIX
from smarter_dev.bot.privacy.attribution import attributed_line
from smarter_dev.bot.privacy.attribution import is_transcript_line
from smarter_dev.bot.privacy.blocked_users import BLOCKED_PLACEHOLDER
from smarter_dev.bot.privacy.blocked_users import BlockedUsersCache
from smarter_dev.bot.privacy.blocked_users import get_blocked_users
from smarter_dev.bot.privacy.blocked_users import redact_blocked_mentions
from smarter_dev.bot.proactive.message_privacy import LEDGER_KEY
from smarter_dev.bot.proactive.message_privacy import LedgeredText
from smarter_dev.bot.proactive.message_privacy import TextSegment
from smarter_dev.bot.proactive.message_privacy import ledger_from_metadata
from smarter_dev.bot.proactive.message_privacy import ledger_matches
from smarter_dev.bot.proactive.message_privacy import ledger_part_index
from smarter_dev.bot.proactive.message_privacy import segment_hidden

__all__ = [
    "BLOCKED_PLACEHOLDER",
    "blank_chat_text",
    "blank_model_messages",
    "blank_proactive_messages",
    "blank_transcript_text",
    "checked_ledgered_text",
    "filter_ledgered_text",
    "redact",
    "refuses",
]


def refuses(*user_ids: Any) -> bool:
    """True when a memory write about or from any of ``user_ids`` must not
    happen. ``None`` ids (no subject, no known author) are ignored."""
    blocked = get_blocked_users()
    return any(u is not None and blocked.is_blocked(u) for u in user_ids)


def redact(text: str) -> str:
    """``text`` with every blocked person's id or mention replaced."""
    return redact_blocked_mentions(text, get_blocked_users())


# One rendered chat message (``chat_input_format._render_message``): the open
# tag on a line of its own, an XML-escaped body (it cannot hold a literal
# "\n</message>"), the close tag on a line of its own. Every message is
# matched, the bot's own (``self="true"``, no author id) included: a reply
# carries files from the message it answers whoever wrote it.
_CHAT_MESSAGE = re.compile(
    r"^<message\b[^>\n]*>\n.*?\n</message>$", re.MULTILINE | re.DOTALL
)
# " user-id" with its space, so "reply-to-user-id" is not read as the author.
_AUTHOR = re.compile(r' user-id="(?P<uid>[0-9]{1,22})"')
_MESSAGE_ID = re.compile(r' id="(?P<id>[0-9]{1,22})"')
_REPLY_TO = re.compile(r' reply-to="(?P<id>[0-9]{1,22})"')
_REPLY_TO_USER = re.compile(r' reply-to-user-id="(?P<uid>[0-9]{1,22})"')
_REPLY_TO_NAME = re.compile(r' reply-to-username="[^"\n]*"')
# The renderer's own flags for a message addressed to the bot. Attribute
# values are XML-escaped, so a name or nickname cannot spell one out.
_ADDRESSED_TO_BOT = re.compile(r' (?:mentions-bot|reply-to-self)="true"')
_REPLIED_TO_FILE = re.compile(r'^<attachment\b[^>\n]* on-message="[0-9]{1,22}"[^>\n]*/>\n', re.MULTILINE)


def _attribute(pattern: re.Pattern[str], open_tag: str, group: str) -> str | None:
    match = pattern.search(open_tag)
    return None if match is None else match[group]


def blank_chat_text(text: str, blocked: BlockedUsersCache | None = None) -> str:
    """Rendered chat input with every hidden ``<message>`` turned into the
    placeholder, and every other mention of an opted-out id redacted.

    A message is hidden by the rule :meth:`BlockedUsersCache.is_blocked`
    applies to live messages, with "addressed to the bot" read from the
    renderer's ``mentions-bot`` and ``reply-to-self`` flags, so a member on
    "replies and mentions only" keeps those messages on every read. A reply
    to a hidden message keeps its words, loses the files it carried over
    from that message and, when that author opted out, their name.

    For text about to be stored (chat history, compaction summaries) or read
    back from a store written before the setting changed.
    """
    blocked = blocked or get_blocked_users()

    def message(match: re.Match[str]) -> str:
        open_tag, _, rest = match[0].partition("\n")
        author = _attribute(_AUTHOR, open_tag, "uid")
        if author is not None and blocked.is_blocked(
            author,
            _attribute(_MESSAGE_ID, open_tag, "id"),
            directed=_ADDRESSED_TO_BOT.search(open_tag) is not None,
        ):
            return BLOCKED_PLACEHOLDER
        replied_to_author = _attribute(_REPLY_TO_USER, open_tag, "uid")
        if replied_to_author is None or not blocked.is_blocked(
            replied_to_author, _attribute(_REPLY_TO, open_tag, "id")
        ):
            return match[0]
        # Whether the replied-to message was addressed to the bot is not
        # recorded here, so its files go whenever its author could be hidden.
        rest = _REPLIED_TO_FILE.sub("", rest)
        if blocked.is_opted_out(replied_to_author):
            open_tag = _REPLY_TO_NAME.sub("", open_tag, count=1)
        return f"{open_tag}\n{rest}"

    if "<message" in text:
        text = _CHAT_MESSAGE.sub(message, text)
    return redact_blocked_mentions(text, blocked)


# A proactive transcript line (``proactive.transcript.render_transcript_line``)
# starts with its time and message id; ``attribution`` reads its author.
_TRANSCRIPT_MESSAGE_ID = re.compile(r"^\[[^\]\n]+\] \[id=([0-9]*)\] ")


def blank_transcript_text(text: str, blocked: BlockedUsersCache | None = None) -> str:
    """Proactive transcript text with every blocked author's line (and the
    lines its message continues on) turned into the placeholder, and every
    other blocked id redacted."""
    blocked = blocked or get_blocked_users()
    out: list[str] = []
    in_blocked_message = False
    for line in text.split("\n"):
        if is_transcript_line(line):
            match = attributed_line(line)
            message_id = _TRANSCRIPT_MESSAGE_ID.match(line)
            in_blocked_message = match is not None and blocked.is_blocked(
                match["uid"], message_id[1] if message_id and message_id[1] else None
            )
            out.append(BLOCKED_PLACEHOLDER if in_blocked_message else line)
        elif not in_blocked_message:
            out.append(line)
    return redact_blocked_mentions("\n".join(out), blocked)


def _blank_content(content: Any, blank: Callable[[str], str]) -> Any:
    """Every string in a part's content, however nested, through ``blank``."""
    if isinstance(content, str):
        return blank(content)
    if isinstance(content, list):
        return [_blank_content(item, blank) for item in content]
    if isinstance(content, dict):
        return {key: _blank_content(value, blank) for key, value in content.items()}
    return content


def _blank_messages(
    messages: list[ModelMessage],
    member_text: Callable[[str], str],
    other_text: Callable[[str], str],
) -> list[ModelMessage]:
    out: list[ModelMessage] = []
    for message in messages:
        if not isinstance(message, ModelRequest | ModelResponse):
            out.append(message)
            continue
        parts = []
        for part in message.parts:
            if isinstance(part, UserPromptPart | ToolReturnPart):
                part = replace(part, content=_blank_content(part.content, member_text))
            elif isinstance(part, SystemPromptPart | TextPart):
                part = replace(part, content=_blank_content(part.content, other_text))
            parts.append(part)
        out.append(replace(message, parts=parts))
    return out


def blank_model_messages(
    messages: list[ModelMessage], blocked: BlockedUsersCache | None = None
) -> list[ModelMessage]:
    """A copy of a stored chat history with blocked authors' messages blanked.

    Member input (user prompts, tool returns) goes through
    :func:`blank_chat_text`; the system prompt and the agent's replies have
    blocked ids redacted. Used before a history is written and when one
    written before someone opted out is read back for the model.
    """
    blocked = blocked or get_blocked_users()
    return _blank_messages(
        messages,
        lambda text: blank_chat_text(text, blocked),
        lambda text: redact_blocked_mentions(text, blocked),
    )


def filter_ledgered_text(
    text: str, segments: tuple[TextSegment, ...], blocked: BlockedUsersCache
) -> LedgeredText | None:
    """``text`` with every segment the current list hides turned into one
    placeholder line, and blocked ids redacted from the rest.

    A hidden segment's ledger entry loses its message facts, so the hidden
    ids leave the metadata too. None when the ledger does not describe the
    text; the caller then reads it as text stored without a ledger.
    """
    if not segments or not ledger_matches(text, segments):
        return None
    lines = text.split("\n")
    kept_lines: list[str] = []
    kept_segments: list[TextSegment] = []
    start = 0
    for segment in segments:
        segment_lines = lines[start : start + segment.lines]
        start += segment.lines
        if segment_hidden(blocked, segment):
            kept_lines.append(BLOCKED_PLACEHOLDER)
            kept_segments.append(TextSegment(lines=1, messages=()))
            continue
        kept_lines.extend(redact_blocked_mentions(line, blocked) for line in segment_lines)
        kept_segments.append(segment)
    return LedgeredText(text="\n".join(kept_lines), segments=tuple(kept_segments))


def checked_ledgered_text(
    ledgered: LedgeredText, blocked: BlockedUsersCache | None = None
) -> LedgeredText:
    """A text built this moment, checked against the current list before a
    model reads it: a notification queued before a member changed their
    choice is read by the choice they hold now."""
    blocked = blocked or get_blocked_users()
    checked = filter_ledgered_text(ledgered.text, ledgered.segments, blocked)
    if checked is None:
        raise ValueError("a ledger built with its text must describe it")
    return checked


# Tools whose returns are built from members' messages. Stored without a
# ledger that describes them, nothing says which message a line came from or
# where one message ends: a continuation line can look like another author's
# line, and a summary or quote names no source at all.
MEMBER_MESSAGE_TOOLS = frozenset(
    {"channel_history", "lookup_message", "skim_messages", "read_notifications"}
)


def _without_ledger(metadata: Any) -> Any:
    """``metadata`` without a ledger that no longer describes its text; the
    text is read as stored without one from then on."""
    if not isinstance(metadata, dict) or LEDGER_KEY not in metadata:
        return metadata
    rest = {key: value for key, value in metadata.items() if key != LEDGER_KEY}
    return rest or None


def _unledgered_member_text(
    content: Any, blocked: BlockedUsersCache, *, from_members: bool
) -> Any:
    """A part stored without a ledger that describes it, read the strict way.

    A part built from members' messages (a channel tool's transcript, a
    skim, a notification read, a wake brief) is withheld whole while any
    member's messages may be hidden: its lines cannot be checked one message
    at a time. Anything else has blocked authors' transcript lines blanked.
    """
    if from_members and blocked.has_restrictions:
        return BLOCKED_PLACEHOLDER
    return _blank_content(content, lambda text: blank_transcript_text(text, blocked))


def _is_memory_note(part: UserPromptPart) -> bool:
    return isinstance(part.content, str) and part.content.startswith(MEMORY_NOTE_PREFIX)


def _checked_request(message: ModelRequest, blocked: BlockedUsersCache) -> ModelRequest:
    request_metadata = message.metadata
    brief_index = ledger_part_index(request_metadata)
    parts = []
    for index, part in enumerate(message.parts):
        if isinstance(part, SystemPromptPart):
            parts.append(
                replace(
                    part,
                    content=_blank_content(
                        part.content, lambda text: redact_blocked_mentions(text, blocked)
                    ),
                )
            )
            continue
        if not isinstance(part, UserPromptPart | ToolReturnPart):
            parts.append(part)
            continue
        if index == brief_index:
            kept = _ledgered(part.content, request_metadata, blocked)
            if kept is not None:
                parts.append(replace(part, content=kept.text))
                request_metadata = {**request_metadata, **kept.request_metadata(index)}
                continue
            request_metadata = _without_ledger(request_metadata)
        if isinstance(part, ToolReturnPart):
            kept = _ledgered(part.content, part.metadata, blocked)
            if kept is not None:
                parts.append(
                    replace(part, content=kept.text, metadata={**part.metadata, **kept.metadata()})
                )
                continue
            parts.append(
                replace(
                    part,
                    content=_unledgered_member_text(
                        part.content,
                        blocked,
                        from_members=part.tool_name in MEMBER_MESSAGE_TOOLS,
                    ),
                    metadata=_without_ledger(part.metadata),
                )
            )
            continue
        parts.append(
            replace(
                part,
                content=_unledgered_member_text(
                    part.content, blocked, from_members=not _is_memory_note(part)
                ),
            )
        )
    return replace(message, parts=parts, metadata=request_metadata)


def _ledgered(
    content: Any, metadata: Any, blocked: BlockedUsersCache
) -> LedgeredText | None:
    """A part's text filtered by its ledger; None when it has no ledger that
    describes its text."""
    segments = ledger_from_metadata(metadata)
    if segments is None or not isinstance(content, str):
        return None
    return filter_ledgered_text(content, segments, blocked)


def blank_proactive_messages(
    messages: list[ModelMessage], blocked: BlockedUsersCache | None = None
) -> list[ModelMessage]:
    """A copy of the proactive agent's stored history checked against the
    current list, message by message.

    A part stored with a ``message_privacy`` ledger (a tool return's own
    metadata, or the wake brief's on its request) keeps every message the
    list allows, so a member on "replies and mentions only" keeps their
    mentions and replies to the bot, and loses the rest as one placeholder
    line each. A part stored without one is read the strict way
    (:func:`_unledgered_member_text`); the proactive plugin first rebuilds
    what it can from Discord (``proactive.history_recheck``). The agent's replies have blocked ids
    redacted. Used before a history is written and when it is read back.
    """
    blocked = blocked or get_blocked_users()
    checked: list[ModelMessage] = []
    for message in messages:
        if isinstance(message, ModelRequest):
            checked.append(_checked_request(message, blocked))
        elif isinstance(message, ModelResponse):
            checked.append(
                _blank_messages(
                    [message],
                    lambda text: blank_transcript_text(text, blocked),
                    lambda text: redact_blocked_mentions(text, blocked),
                )[0]
            )
        else:
            checked.append(message)
    return checked


def without_blocked_lines(text: str | None) -> str | None:
    """``text`` without the lines that carry a blocked id, for a prompt.

    For the guild memory the dream wrote (which names people as
    ``<N:username>``, or ``username (id N)`` before #104): a line about someone
    who opted out stays stored but
    is not shown to any agent (#100). ``None`` stays ``None``.
    """
    if not text:
        return text
    blocked = get_blocked_users()
    lines = text.splitlines()
    kept = [line for line in lines if redact_blocked_mentions(line, blocked) == line]
    return text if len(kept) == len(lines) else "\n".join(kept)
