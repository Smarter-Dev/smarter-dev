"""Every sender of admin-set or model-written text links ``#channel-name``.

One test per sender: the text that reaches Discord carries the mention.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import MagicMock

import pytest

from smarter_dev.bot.plugins import proactive
from smarter_dev.bot.services import challenge_service
from smarter_dev.bot.services import quests_service
from smarter_dev.bot.services import repeating_message_service
from smarter_dev.bot.services import scheduled_message_service
from smarter_dev.bot.services.chat_engine import ChannelEngine

GUILD = 99
TYPED = "Ask in #help, not `#help`."
POSTED = "Ask in <#12>, not `#help`."


def _bot() -> MagicMock:
    bot = MagicMock()
    bot.cache.get_guild_channels_view_for_guild.return_value = {
        12: SimpleNamespace(id=12, name="help", type=0),
        1: SimpleNamespace(id=1, name="help", type=4),
    }
    bot.rest.create_message = AsyncMock()
    bot.rest.pin_message = AsyncMock()
    return bot


@pytest.fixture(autouse=True)
def _no_event_log(monkeypatch):
    for module in (
        challenge_service,
        quests_service,
        repeating_message_service,
        scheduled_message_service,
    ):
        monkeypatch.setattr(module, "record_guild_event", AsyncMock())


async def test_a_scheduled_message_links_channels():
    service = scheduled_message_service.ScheduledMessageService(
        MagicMock(), None, _bot()
    )
    service._send_message_to_channel = AsyncMock()

    assert await service._send_message_with_retry(
        "7", TYPED, "Title", guild_id=str(GUILD)
    )
    service._send_message_to_channel.assert_awaited_once_with("7", POSTED)


async def test_a_repeating_message_links_channels():
    service = repeating_message_service.RepeatingMessageService(
        MagicMock(), None, _bot()
    )
    service._send_message_to_channel = AsyncMock()

    assert await service._send_message_with_retry("7", TYPED, "m1", guild_id=str(GUILD))
    service._send_message_to_channel.assert_awaited_once_with("7", POSTED)


async def test_a_challenge_announcement_links_channels():
    service = challenge_service.ChallengeService(MagicMock(), None, _bot())
    service._send_challenge_message = AsyncMock()

    assert await service._send_challenge_with_retry(
        "7", TYPED, "c1", "Title", guild_id=str(GUILD)
    )
    service._send_challenge_message.assert_awaited_once_with("7", POSTED, "c1")


async def test_a_quest_announcement_links_channels():
    bot = _bot()
    service = quests_service.QuestService.__new__(quests_service.QuestService)
    service._bot = bot

    await service._send_quest_message(
        "7", TYPED, "q1", guild_id=str(GUILD), title="Title"
    )

    assert bot.rest.create_message.await_args.kwargs["content"] == POSTED


async def test_a_chat_reply_links_channels():
    bot = _bot()
    engine = ChannelEngine.__new__(ChannelEngine)
    engine.bot = bot
    engine.channel_id = 42
    engine.guild_id = GUILD

    assert await engine._send_message_part(TYPED, reply_to=5, attachments=[])
    bot.rest.create_message.assert_awaited_once_with(42, content=POSTED, reply=5)


async def test_a_proactive_reply_links_channels():
    bot = _bot()

    sent = await proactive.dispatch_response(
        bot, channel_id=42, content=TYPED, reply_to_id=None, guild_id=str(GUILD)
    )

    assert sent == 1
    bot.rest.create_message.assert_awaited_once_with(42, POSTED)
