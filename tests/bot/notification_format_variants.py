"""Saved guild histories whose notifications use the formats bots have
written over time, for the embedded bot and the agent worker (#4) to read
the same way.

Each variant is one of the shared samples
(``tests/bot/fixtures/embedded_guild_history_mixed*``) with only its
notification headers changed. The shared samples stay as they are.

- ``old_named_header``: ``[#general] [time, kind]`` with no
  ``[channel_id=…]``, as the bot wrote mentions and replies before this
  change. The channel is found by its name among the guild's channels.
- ``old_numeric_header``: ``[#<channel id>] [time, kind]``, as the bot
  writes a channel it has no name for.
- ``multiline_preview``: the bot's answer kai replied to has two lines, so
  the reply's own message id is on the line after its header.
- ``bracketed_thread_label``: a thread label with brackets in it,
  ``[#Help [Python]]``.
- ``owner_restricted_title_*``: kai's mention and no-ping reply sit in a
  thread whose title ola wrote; ola opts out, kai does not. Saved without a
  ledger and with a malformed one.
- ``owner_titled_saved_labels``: the shared sample with its ledger, as an
  earlier bot saved it in ola's thread: her title in the watch heading and
  in a ``list_channels`` result. Each read names the channel as the bot
  does now, so the title is never read, whoever has opted out.

Regenerate the committed files with::

    uv run --all-groups python -m tests.bot.notification_format_variants
"""

from __future__ import annotations

import json
from collections.abc import Callable

from tests.bot.privacy_reply_mention_proactive_test import BOT_ANSWER
from tests.bot.privacy_reply_mention_proactive_test import CHANNEL
from tests.bot.selective_history_fixture import FIXTURES
from tests.bot.selective_history_fixture import MISSING_LEDGER
from tests.bot.selective_history_fixture import SAVED
from tests.bot.selective_history_fixture import with_malformed_ledgers
from tests.bot.selective_history_fixture import without_ledgers

# The member who wrote the thread title, and nothing else in the window.
OLA = "555555555555555555"
THREAD_TITLE = "ola's private benchmark plans"
BRACKETED_LABEL = "Help [Python]"
PREVIEW_SECOND_LINE = "and the bot keeps answering on a second line"

NAMED_HEADER = f"[#general] [channel_id={CHANNEL}] "
_QUOTED_ANSWER = f'"{BOT_ANSWER.content}")'

OLD_NAMED_HEADER = FIXTURES / "embedded_guild_history_old_named_header.json"
OLD_NUMERIC_HEADER = FIXTURES / "embedded_guild_history_old_numeric_header.json"
MULTILINE_PREVIEW = FIXTURES / "embedded_guild_history_multiline_preview.json"
BRACKETED_THREAD_LABEL = FIXTURES / "embedded_guild_history_bracketed_thread_label.json"
OWNER_RESTRICTED_TITLE_MISSING_LEDGER = (
    FIXTURES / "embedded_guild_history_owner_restricted_title_missing_ledger.json"
)
OWNER_RESTRICTED_TITLE_MALFORMED_LEDGER = (
    FIXTURES / "embedded_guild_history_owner_restricted_title_malformed_ledger.json"
)
OWNER_TITLED_SAVED_LABELS = (
    FIXTURES / "embedded_guild_history_owner_titled_saved_labels.json"
)
OLD_THREAD_LABEL = f"{THREAD_TITLE} (thread in #general)"
VARIANT_FACTS = FIXTURES / "embedded_guild_history_variants_facts.json"


def with_text_replaced(saved: str, old: str, new: str) -> str:
    """``saved`` with ``old`` replaced by ``new`` in every stored text."""

    def replaced(value):
        if isinstance(value, str):
            return value.replace(old, new)
        if isinstance(value, list):
            return [replaced(item) for item in value]
        if isinstance(value, dict):
            return {key: replaced(item) for key, item in value.items()}
        return value

    changed = json.dumps(replaced(json.loads(saved)))
    if changed == json.dumps(json.loads(saved)):
        raise ValueError(f"{old!r} is not in the saved history")
    return changed


def old_named_header(saved: str) -> str:
    return with_text_replaced(saved, NAMED_HEADER, "[#general] ")


def old_numeric_header(saved: str) -> str:
    return with_text_replaced(saved, NAMED_HEADER, f"[#{CHANNEL}] ")


def multiline_preview(saved: str) -> str:
    return with_text_replaced(
        saved,
        _QUOTED_ANSWER,
        f'"{BOT_ANSWER.content}\n{PREVIEW_SECOND_LINE}")',
    )


def bracketed_thread_label(saved: str) -> str:
    return with_text_replaced(
        saved, NAMED_HEADER, f"[#{BRACKETED_LABEL}] [channel_id={CHANNEL}] "
    )


def owner_titled_thread(saved: str) -> str:
    return with_text_replaced(
        saved, NAMED_HEADER, f"[#{THREAD_TITLE}] [channel_id={CHANNEL}] "
    )


def owner_titled_saved_labels(saved: str) -> str:
    """``saved`` with the agent's first step a ``list_channels`` call, and
    the thread's old label (ola's title) in the watch heading and the
    channel list."""
    messages = json.loads(saved)
    first_call, first_return = messages[1], messages[2]
    list_call = {
        **first_call,
        "parts": [
            {
                **first_call["parts"][0],
                "tool_name": "list_channels",
                "args": {},
                "tool_call_id": "call-list",
            }
        ],
    }
    list_return = {
        **first_return,
        "parts": [
            {
                **first_return["parts"][0],
                "tool_name": "list_channels",
                "content": (
                    "Channels you are enabled in (channel_id — name):\n"
                    f"- {CHANNEL} — #{OLD_THREAD_LABEL}"
                ),
                "tool_call_id": "call-list",
            }
        ],
    }
    with_list = json.dumps([messages[0], list_call, list_return, *messages[1:]])
    return with_text_replaced(
        with_list,
        f"WATCH INSTRUCTIONS FOR #general (channel_id={CHANNEL}):",
        f"WATCH INSTRUCTIONS FOR #{OLD_THREAD_LABEL} (channel_id={CHANNEL}):",
    )


def variants() -> dict[str, tuple[Callable[[], str], dict]]:
    """Each variant's committed file, how to build it, and what a reader
    needs to know about it."""
    missing_ledger = MISSING_LEDGER.read_text()
    saved = SAVED.read_text()
    return {
        OLD_NAMED_HEADER.name: (
            lambda: old_named_header(missing_ledger),
            {
                "from": MISSING_LEDGER.name,
                "headers": "[#general] [time, kind] with no channel_id",
                "guild_channels_by_name": {"general": [CHANNEL]},
                "same_name_case": "a second channel named general: withhold both",
            },
        ),
        OLD_NUMERIC_HEADER.name: (
            lambda: old_numeric_header(missing_ledger),
            {"from": MISSING_LEDGER.name, "headers": f"[#{CHANNEL}] [time, kind]"},
        ),
        MULTILINE_PREVIEW.name: (
            lambda: multiline_preview(missing_ledger),
            {
                "from": MISSING_LEDGER.name,
                "headers": "the reply's message id is on the line after its header",
                "never_copied_from_the_notification": [
                    BOT_ANSWER.content,
                    PREVIEW_SECOND_LINE,
                ],
            },
        ),
        BRACKETED_THREAD_LABEL.name: (
            lambda: bracketed_thread_label(missing_ledger),
            {
                "from": MISSING_LEDGER.name,
                "headers": f"[#{BRACKETED_LABEL}] [channel_id={CHANNEL}]",
                "never_read": [BRACKETED_LABEL],
            },
        ),
        OWNER_RESTRICTED_TITLE_MISSING_LEDGER.name: (
            lambda: without_ledgers(owner_titled_thread(saved)),
            {
                "from": SAVED.name,
                "headers": f"[#{THREAD_TITLE}] [channel_id={CHANNEL}]",
                "title_author_id": OLA,
                "blocked_list_for_the_check": {
                    "visibility_version": 2,
                    "user_ids": [OLA],
                    "directed_only_user_ids": [],
                },
                "never_read": [THREAD_TITLE],
            },
        ),
        OWNER_RESTRICTED_TITLE_MALFORMED_LEDGER.name: (
            lambda: with_malformed_ledgers(owner_titled_thread(saved)),
            {
                "from": SAVED.name,
                "headers": f"[#{THREAD_TITLE}] [channel_id={CHANNEL}]",
                "title_author_id": OLA,
                "blocked_list_for_the_check": {
                    "visibility_version": 2,
                    "user_ids": [OLA],
                    "directed_only_user_ids": [],
                },
                "never_read": [THREAD_TITLE],
            },
        ),
        OWNER_TITLED_SAVED_LABELS.name: (
            lambda: owner_titled_saved_labels(saved),
            {
                "from": SAVED.name,
                "ledger": "valid; the heading is in the closing segment, "
                "which names no message",
                "saved_labels": {
                    "watch_heading": (
                        f"WATCH INSTRUCTIONS FOR #{OLD_THREAD_LABEL} "
                        f"(channel_id={CHANNEL}):"
                    ),
                    "list_channels_line": f"- {CHANNEL} — #{OLD_THREAD_LABEL}",
                },
                "title_author_id": OLA,
                "read_as": {
                    "watch_heading": (
                        f"WATCH INSTRUCTIONS FOR #<current label or {CHANNEL}> "
                        f"(channel_id={CHANNEL}):"
                    ),
                    "list_channels_line": (
                        f"- {CHANNEL} — #<current label or {CHANNEL}>"
                    ),
                },
                "never_read": [THREAD_TITLE],
            },
        ),
    }


def variant_facts() -> dict:
    return {name: facts for name, (_, facts) in variants().items()}


def write_variants() -> None:
    for name, (build, _) in variants().items():
        (FIXTURES / name).write_text(build())
    VARIANT_FACTS.write_text(json.dumps(variant_facts(), indent=2) + "\n")


if __name__ == "__main__":
    write_variants()
