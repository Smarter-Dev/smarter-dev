"""How the agent's own text names its channels, and how a saved copy is read.

Two texts name every channel the agent acts in by a label: the watch
headings that close a wake brief, and the ``list_channels`` result. Both
are kept in the guild history. A label once carried a thread's title,
which is its owner's words; a saved title would stay after the owner opts
out, and a saved label does not say whose words it holds. So each read
puts the label the bot gives now (or the channel id) in its place.

Only those two places are rewritten, line for line, so a saved ledger
(which counts lines) still describes its text. A member's message, another
tool's result and the agent's own words are left as saved, for the privacy
read to judge.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable
from collections.abc import Iterator

from pydantic_ai.messages import ModelMessage
from pydantic_ai.messages import ModelRequest
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.messages import UserPromptPart

WATCH_INSTRUCTIONS_TITLE = "YOUR WATCH INSTRUCTIONS BY CHANNEL:"
CHANNEL_LIST_TOOL = "list_channels"
CHANNEL_LIST_TITLE = "Channels you are enabled in (channel_id — name):"

_WATCH_HEADING = re.compile(
    r"^WATCH INSTRUCTIONS FOR #.* \(channel_id=(?P<channel_id>\d+)\):$"
)
_CHANNEL_LIST_LINE = re.compile(r"^- (?P<channel_id>\d+) — #.*$")


def watch_instructions_heading(channel_id: str, label: str) -> str:
    return f"WATCH INSTRUCTIONS FOR #{label or channel_id} (channel_id={channel_id}):"


def channel_list_line(channel_id: str, label: str) -> str:
    return f"- {channel_id} — #{label or channel_id}"


def saved_channel_ids(messages: list[ModelMessage]) -> set[str]:
    """Every channel id a saved watch heading or channel list names."""
    found: set[str] = set()
    for text, pattern in _labelled_texts(messages):
        for line in text.split("\n"):
            match = pattern.match(line)
            if match is not None:
                found.add(match["channel_id"])
    return found


def with_current_channel_labels(
    messages: list[ModelMessage], labels: dict[str, str]
) -> list[ModelMessage]:
    """``messages`` with each saved watch heading and channel list line
    naming its channel by ``labels`` (the id when it has none there)."""
    return [_relabelled_message(message, labels) for message in messages]


def _labelled_texts(
    messages: list[ModelMessage],
) -> Iterator[tuple[str, re.Pattern]]:
    for message in messages:
        if not isinstance(message, ModelRequest):
            continue
        for part in message.parts:
            if _is_brief(part):
                yield _closing_section(part.content), _WATCH_HEADING
            elif _is_channel_list(part):
                yield part.content, _CHANNEL_LIST_LINE


def _is_brief(part) -> bool:
    return isinstance(part, UserPromptPart) and isinstance(part.content, str)


def _is_channel_list(part) -> bool:
    return (
        isinstance(part, ToolReturnPart)
        and part.tool_name == CHANNEL_LIST_TOOL
        and isinstance(part.content, str)
    )


def _closing_section(brief: str) -> str:
    """The text after a brief's last watch-instructions title; "" without
    one. A member's message quoted above it is never part of it."""
    _, title, closing = brief.rpartition(WATCH_INSTRUCTIONS_TITLE)
    return closing if title else ""


def _relabelled_message(message: ModelMessage, labels: dict[str, str]) -> ModelMessage:
    if not isinstance(message, ModelRequest):
        return message
    parts = [_relabelled_part(part, labels) for part in message.parts]
    if parts == list(message.parts):
        return message
    return dataclasses.replace(message, parts=parts)


def _relabelled_part(part, labels: dict[str, str]):
    if _is_brief(part):
        return dataclasses.replace(
            part, content=_relabelled_brief(part.content, labels)
        )
    if _is_channel_list(part):
        return dataclasses.replace(
            part,
            content=_relabelled_lines(
                part.content, _CHANNEL_LIST_LINE, channel_list_line, labels
            ),
        )
    return part


def _relabelled_brief(brief: str, labels: dict[str, str]) -> str:
    before, title, closing = brief.rpartition(WATCH_INSTRUCTIONS_TITLE)
    if not title:
        return brief
    return (
        before
        + title
        + _relabelled_lines(closing, _WATCH_HEADING, watch_instructions_heading, labels)
    )


def _relabelled_lines(
    text: str,
    pattern: re.Pattern,
    render: Callable[[str, str], str],
    labels: dict[str, str],
) -> str:
    lines = []
    for line in text.split("\n"):
        match = pattern.match(line)
        if match is None:
            lines.append(line)
            continue
        channel_id = match["channel_id"]
        lines.append(render(channel_id, labels.get(channel_id, channel_id)))
    return "\n".join(lines)
