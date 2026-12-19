"""The saved guild history handed to the agent worker (#4) stays true to
the embedded bot: regenerating it gives the same messages and ledgers, and
reading it the way the bot does keeps exactly kai's @mention and no-ping
reply once kai chooses "replies and mentions only"."""

from __future__ import annotations

import json
import re

from smarter_dev.bot.privacy.blocked_users import get_blocked_users
from smarter_dev.bot.privacy.gate import blank_proactive_messages
from smarter_dev.bot.proactive.history_store import _parse
from smarter_dev.bot.proactive.message_privacy import LEDGER_KEY
from tests.bot.privacy_reply_mention_proactive_test import HIDDEN_WORDS
from tests.bot.privacy_reply_mention_proactive_test import KEPT_WORDS
from tests.bot.privacy_reply_mention_proactive_test import NIA_WORDS
from tests.bot.privacy_reply_mention_proactive_test import _assert_only_directed
from tests.bot.privacy_reply_mention_proactive_test import _member_text
from tests.bot.privacy_reply_mention_proactive_test import _selective
from tests.bot.selective_history_fixture import FACTS
from tests.bot.selective_history_fixture import MALFORMED_LEDGER
from tests.bot.selective_history_fixture import MISSING_LEDGER
from tests.bot.selective_history_fixture import SAVED
from tests.bot.selective_history_fixture import fixture_facts
from tests.bot.selective_history_fixture import record_mixed_history
from tests.bot.selective_history_fixture import saved_guild_history
from tests.bot.selective_history_fixture import with_malformed_ledgers
from tests.bot.selective_history_fixture import without_ledgers

TOOL_COMPLETED_AT = re.compile(r"\[tool_completed_at=[^\]]+\]")
PER_RUN_KEYS = frozenset({"timestamp", "run_id", "conversation_id"})


def _without_wall_clock(saved: str) -> list:
    """The saved history minus what changes on every run: timestamps, run
    and conversation ids, and the tool completion stamps."""

    def strip(value):
        if isinstance(value, dict):
            return {key: strip(item) for key, item in value.items() if key not in PER_RUN_KEYS}
        if isinstance(value, list):
            return [strip(item) for item in value]
        if isinstance(value, str):
            return TOOL_COMPLETED_AT.sub("[tool_completed_at=…]", value)
        return value

    return strip(json.loads(saved))


def _ledger_count(saved: str) -> int:
    return saved.count(f'"{LEDGER_KEY}"')


async def test_regenerating_the_saved_history_gives_the_committed_one():
    regenerated = await saved_guild_history(await record_mixed_history())
    get_blocked_users().reset()

    assert _without_wall_clock(regenerated) == _without_wall_clock(SAVED.read_text())
    assert _without_wall_clock(without_ledgers(regenerated)) == _without_wall_clock(
        MISSING_LEDGER.read_text()
    )
    assert _without_wall_clock(with_malformed_ledgers(regenerated)) == _without_wall_clock(
        MALFORMED_LEDGER.read_text()
    )
    assert json.loads(FACTS.read_text()) == fixture_facts()


def test_the_saved_history_has_every_kind_of_ledger():
    saved = SAVED.read_text()

    # The wake brief (on its request) and five tool returns (on each part).
    assert _ledger_count(saved) == 6
    assert _ledger_count(MISSING_LEDGER.read_text()) == 0
    assert _ledger_count(MALFORMED_LEDGER.read_text()) == 6


def test_with_no_rule_every_line_is_read():
    get_blocked_users().load(1, [])

    text = _member_text(blank_proactive_messages(_parse(SAVED.read_text())))

    for words in (*KEPT_WORDS, *HIDDEN_WORDS, NIA_WORDS):
        assert words in text


def test_replies_and_mentions_only_keeps_kais_mention_and_no_ping_reply():
    _selective()

    text = _member_text(blank_proactive_messages(_parse(SAVED.read_text())))

    _assert_only_directed(text)


def test_without_ledgers_kais_lines_are_read_the_strict_way():
    _selective()

    text = _member_text(blank_proactive_messages(_parse(MISSING_LEDGER.read_text())))

    for words in HIDDEN_WORDS:
        assert words not in text


def test_with_malformed_ledgers_kais_lines_are_read_the_strict_way():
    _selective()

    text = _member_text(blank_proactive_messages(_parse(MALFORMED_LEDGER.read_text())))

    for words in HIDDEN_WORDS:
        assert words not in text


def test_the_facts_mark_only_kais_mention_and_no_ping_reply_visible():
    facts = json.loads(FACTS.read_text())

    hidden_from_kai = [
        message["id"]
        for message in facts["messages"]
        if message["author_id"] == facts["selective_member_id"]
        and not message["visible_while_selective"]
    ]
    visible_from_kai = [
        message["content"]
        for message in facts["messages"]
        if message["author_id"] == facts["selective_member_id"]
        and message["visible_while_selective"]
    ]
    assert len(hidden_from_kai) == 5
    assert len(visible_from_kai) == 2
    assert all(
        any(words in content for words in KEPT_WORDS) for content in visible_from_kai
    )
