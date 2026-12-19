"""The history recheck's limits: what it leaves as stored, what it withholds.

``rechecked_through_discord`` rebuilds a stored part from Discord only when
it can ask about every message the part names. When Discord cannot be
asked, or the per-read budget is spent, the part is left as stored for the
strict read. A message Discord answers is gone, or cannot be confirmed as
the saved mention, is withheld. Synthetic users only.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import hikari
import pytest
from pydantic_ai.messages import ModelRequest
from pydantic_ai.messages import ModelResponse
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.messages import UserPromptPart

from smarter_dev.bot.plugins import proactive
from smarter_dev.bot.privacy.gate import blank_proactive_messages
from smarter_dev.bot.proactive.history_recheck import MAX_RECHECKED_MESSAGES
from smarter_dev.bot.proactive.history_recheck import DiscordUnavailable
from smarter_dev.bot.proactive.history_recheck import rechecked_through_discord
from smarter_dev.bot.proactive.message_privacy import ledger_from_metadata
from smarter_dev.bot.proactive.message_privacy import ledger_part_index
from smarter_dev.bot.proactive.notifications import mention_notification
from smarter_dev.bot.proactive.notifications import render_ledgered_notifications
from smarter_dev.shared.privacy_purge import BLOCKED_PLACEHOLDER
from tests.bot.privacy_reply_mention_proactive_test import BOT
from tests.bot.privacy_reply_mention_proactive_test import CHANNEL
from tests.bot.privacy_reply_mention_proactive_test import KAI_MENTION
from tests.bot.privacy_reply_mention_proactive_test import KAI_MENTION_MESSAGE
from tests.bot.privacy_reply_mention_proactive_test import NIA_QUESTION
from tests.bot.privacy_reply_mention_proactive_test import NIA_WORDS
from tests.bot.privacy_reply_mention_proactive_test import _selective

MEMORY_WORDS = "guild memory: kai benchmarks in private"


class _Fetches:
    """Answers each fetch from ``messages``; records every fetch."""

    def __init__(self, messages=(), *, error: Exception | None = None):
        self.by_id = {message.id: message for message in messages}
        self.error = error
        self.asked: list[str] = []

    async def __call__(self, channel_id: str, message_id: str):
        self.asked.append(message_id)
        if self.error is not None:
            raise self.error
        return self.by_id.get(message_id)


def _brief(*, preamble: str = "") -> str:
    notifications = render_ledgered_notifications(
        [mention_notification(KAI_MENTION_MESSAGE, CHANNEL, "general")]
    ).text
    return f"{preamble}\n{notifications}" if preamble else notifications


def _brief_history(brief: str) -> list:
    return [ModelRequest(parts=[UserPromptPart(brief)]), ModelResponse(parts=[])]


def _read_history(message_ids: list[str]) -> list:
    lines = "\n".join(
        f"[2026-10-03T12:00:10Z] [id={message_id}] A·nia (uid=2): hello"
        for message_id in message_ids
    )
    return [
        ModelResponse(
            parts=[
                ToolCallPart(
                    "channel_history", {"channel_id": CHANNEL}, tool_call_id="c"
                )
            ]
        ),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    "channel_history",
                    f"[tool_completed_at=now]\n{lines}",
                    tool_call_id="c",
                )
            ]
        ),
    ]


async def test_a_brief_is_rebuilt_with_its_ledger_on_the_request():
    fetches = _Fetches([KAI_MENTION_MESSAGE])

    rebuilt = await rechecked_through_discord(
        _brief_history(_brief()), fetches, bot_user_id=BOT
    )

    request = rebuilt[0]
    assert ledger_part_index(request.metadata) == 0
    assert KAI_MENTION in request.parts[0].content
    assert fetches.asked == [KAI_MENTION_MESSAGE.id]


async def test_a_memory_block_before_the_notifications_is_never_confirmed():
    _selective()
    history = _brief_history(_brief(preamble=MEMORY_WORDS))

    rebuilt = await rechecked_through_discord(
        history, _Fetches([KAI_MENTION_MESSAGE]), bot_user_id=BOT
    )
    read = blank_proactive_messages(rebuilt)[0].parts[0].content

    assert KAI_MENTION in read
    assert MEMORY_WORDS not in read


async def test_a_mention_discord_no_longer_has_is_withheld():
    rebuilt = await rechecked_through_discord(
        _brief_history(_brief()), _Fetches(), bot_user_id=BOT
    )

    content = rebuilt[0].parts[0].content
    assert KAI_MENTION not in content
    assert BLOCKED_PLACEHOLDER in content


async def test_without_discord_a_brief_is_left_as_stored_and_nothing_more_is_asked():
    history = [*_brief_history(_brief()), *_read_history([NIA_QUESTION.id])]
    fetches = _Fetches(error=DiscordUnavailable("unreachable"))

    rebuilt = await rechecked_through_discord(history, fetches, bot_user_id=BOT)

    assert rebuilt == history
    assert fetches.asked == [KAI_MENTION_MESSAGE.id]


async def test_a_read_naming_more_messages_than_the_budget_is_left_as_stored():
    message_ids = [str(10**17 + offset) for offset in range(MAX_RECHECKED_MESSAGES + 1)]
    history = _read_history(message_ids)
    fetches = _Fetches()

    rebuilt = await rechecked_through_discord(history, fetches, bot_user_id=BOT)

    assert rebuilt == history
    assert fetches.asked == []


async def test_a_read_within_the_budget_is_rebuilt_with_a_ledger():
    history = _read_history([NIA_QUESTION.id])

    rebuilt = await rechecked_through_discord(
        history, _Fetches([NIA_QUESTION]), bot_user_id=BOT
    )

    part = rebuilt[1].parts[0]
    assert NIA_WORDS in part.content
    assert ledger_from_metadata(part.metadata) is not None


# -- the plugin's fetch -------------------------------------------------------


def _bot_whose_fetch_raises(error: Exception) -> SimpleNamespace:
    return SimpleNamespace(
        rest=SimpleNamespace(fetch_message=AsyncMock(side_effect=error))
    )


@pytest.mark.parametrize(
    "error",
    [
        hikari.NotFoundError(url="u", headers={}, raw_body=b""),
        hikari.ForbiddenError(url="u", headers={}, raw_body=b""),
    ],
    ids=["not-found", "forbidden"],
)
async def test_a_message_discord_says_is_gone_or_unreadable_is_none(error):
    message = await proactive._fetch_current_message(
        _bot_whose_fetch_raises(error), BOT, CHANNEL, KAI_MENTION_MESSAGE.id
    )

    assert message is None


async def test_any_other_discord_error_means_discord_could_not_be_asked():
    error = hikari.InternalServerError(url="u", status=500, headers={}, raw_body=b"")

    with pytest.raises(DiscordUnavailable):
        await proactive._fetch_current_message(
            _bot_whose_fetch_raises(error), BOT, CHANNEL, KAI_MENTION_MESSAGE.id
        )
