"""Saved channel labels are read with the labels the bot gives now.

A wake brief's watch headings and a ``list_channels`` result name each
channel by a label. Once saved, that label would stay in the guild history
after whoever wrote it (a thread's title is its owner's words) opts out.
Each read puts the current label (or the id) in its place, line for line,
so a saved ledger still describes its text. Synthetic ids only.
"""

from __future__ import annotations

import copy

from pydantic_ai.messages import ModelRequest
from pydantic_ai.messages import ModelResponse
from pydantic_ai.messages import SystemPromptPart
from pydantic_ai.messages import TextPart
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.messages import UserPromptPart

from smarter_dev.bot.proactive.channel_labels import saved_channel_ids
from smarter_dev.bot.proactive.channel_labels import with_current_channel_labels
from smarter_dev.bot.proactive.message_privacy import LedgeredText
from smarter_dev.bot.proactive.message_privacy import ledger_from_metadata
from smarter_dev.bot.proactive.message_privacy import ledger_matches

THREAD = "333333333333333333"
GENERAL = "444444444444444444"
TITLE = "ola's plans for the private benchmark"
OLD_THREAD_LABEL = f"{TITLE} (thread in #general)"
NOTIFICATIONS = (
    "[mention] in #thread in #general (channel_id=333333333333333333)\n"
    f"WATCH INSTRUCTIONS FOR #{TITLE} (channel_id={THREAD}):"
)
CLOSING = (
    "\n\nYOUR WATCH INSTRUCTIONS BY CHANNEL:\n"
    f"WATCH INSTRUCTIONS FOR #{OLD_THREAD_LABEL} (channel_id={THREAD}):\n"
    "- none set\n"
    f"WATCH INSTRUCTIONS FOR #general (channel_id={GENERAL}):\n"
    "- w1 (expires 10:00 UTC): help with rust"
)
CHANNEL_LIST = (
    "Channels you are enabled in (channel_id — name):\n"
    f"- {GENERAL} — #general\n"
    f"- {THREAD} — #{OLD_THREAD_LABEL}"
)
CURRENT_LABELS = {THREAD: "thread in #general", GENERAL: "general"}


def _saved_wake() -> list:
    brief = LedgeredText.unverified(NOTIFICATIONS) + LedgeredText.plain(CLOSING)
    return [
        ModelRequest(
            parts=[SystemPromptPart("be helpful"), UserPromptPart(brief.text)],
            metadata=brief.request_metadata(1),
        ),
        ModelResponse(
            parts=[
                TextPart(f"let me check #{OLD_THREAD_LABEL}"),
                ToolCallPart("list_channels", {}, tool_call_id="c1"),
                ToolCallPart("channel_history", {}, tool_call_id="c2"),
            ]
        ),
        ModelRequest(
            parts=[
                ToolReturnPart("list_channels", CHANNEL_LIST, tool_call_id="c1"),
                ToolReturnPart(
                    "channel_history",
                    f"- {THREAD} — #{OLD_THREAD_LABEL}",
                    tool_call_id="c2",
                ),
            ]
        ),
    ]


def _brief_text(messages: list) -> str:
    return messages[0].parts[1].content


def test_a_saved_watch_heading_takes_the_current_label():
    relabelled = with_current_channel_labels(_saved_wake(), CURRENT_LABELS)

    closing = _brief_text(relabelled).split("YOUR WATCH INSTRUCTIONS BY CHANNEL:")[1]
    assert closing == (
        f"\nWATCH INSTRUCTIONS FOR #thread in #general (channel_id={THREAD}):\n"
        "- none set\n"
        f"WATCH INSTRUCTIONS FOR #general (channel_id={GENERAL}):\n"
        "- w1 (expires 10:00 UTC): help with rust"
    )


def test_a_saved_channel_list_takes_the_current_labels():
    relabelled = with_current_channel_labels(_saved_wake(), CURRENT_LABELS)

    assert relabelled[2].parts[0].content == (
        "Channels you are enabled in (channel_id — name):\n"
        f"- {GENERAL} — #general\n"
        f"- {THREAD} — #thread in #general"
    )


def test_a_channel_with_no_current_label_is_named_by_its_id():
    relabelled = with_current_channel_labels(_saved_wake(), {})

    assert TITLE not in _brief_text(relabelled).split("BY CHANNEL:")[1]
    assert f"WATCH INSTRUCTIONS FOR #{THREAD} (channel_id={THREAD}):" in (
        _brief_text(relabelled)
    )
    assert f"- {THREAD} — #{THREAD}" in relabelled[2].parts[0].content


def test_the_ledger_still_describes_the_relabelled_brief():
    saved = _saved_wake()

    relabelled = with_current_channel_labels(saved, CURRENT_LABELS)

    assert relabelled[0].metadata == saved[0].metadata
    assert ledger_matches(
        _brief_text(relabelled), ledger_from_metadata(relabelled[0].metadata)
    )


def test_text_outside_the_closing_section_and_the_channel_list_is_left_alone():
    """A notification body or another tool's result that looks like a
    heading or a list line is a member's words (or the tool's), kept as
    saved for the privacy read to judge; so is the agent's own reply."""
    saved = _saved_wake()

    relabelled = with_current_channel_labels(saved, CURRENT_LABELS)

    assert _brief_text(relabelled).startswith(NOTIFICATIONS)
    assert relabelled[1] == saved[1]
    assert relabelled[2].parts[1] == saved[2].parts[1]


def test_the_saved_history_passed_in_is_not_changed():
    saved = _saved_wake()
    before = copy.deepcopy(saved)

    with_current_channel_labels(saved, CURRENT_LABELS)

    assert saved == before


def test_the_saved_channel_ids_are_read_from_headings_and_channel_lists():
    only_list = _saved_wake()[2:]

    assert saved_channel_ids(_saved_wake()) == {THREAD, GENERAL}
    assert saved_channel_ids(only_list) == {THREAD, GENERAL}
    assert saved_channel_ids([ModelResponse(parts=[TextPart("hi")])]) == set()
