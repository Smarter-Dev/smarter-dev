"""``#channel-name`` in a message becomes a channel mention."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import Mock

import pytest

from smarter_dev.bot.utils.channel_mentions import bot_channel_mentions
from smarter_dev.bot.utils.channel_mentions import fetch_channel_names
from smarter_dev.bot.utils.channel_mentions import link_channel_mentions
from smarter_dev.bot.utils.channel_mentions import with_channel_mentions

CHANNELS = [
    ("jam-chat", 12),
    ("jam-news", 11),
    ("jam-showcase", 14),
    ("jam", 15),
    ("help_1", 16),
    ("Lounge", 17),
    ("général", 18),
    ("testing", 19),
    ("testing", 20),
]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Talk in #jam-chat.", "Talk in <#12>."),
        ("#jam-news first, then #jam-showcase", "<#11> first, then <#14>"),
        ("(#jam-chat)", "(<#12>)"),
        ("**#jam-chat**", "**<#12>**"),
        ("_see #jam-chat_", "_see <#12>_"),
        ("#jam-chat- and #help_1", "<#12>- and <#16>"),
        # The whole name, not the start of one.
        ("#jam and #jam-chat and #jam-chatter", "<#15> and <#12> and #jam-chatter"),
        ("#JAM-Chat and #lounge", "<#12> and <#17>"),
        ("#général", "<#18>"),
        ("line one\n#jam-chat\nline three", "line one\n<#12>\nline three"),
    ],
)
def test_a_channel_name_becomes_a_mention(text, expected):
    assert link_channel_mentions(text, CHANNELS) == expected


@pytest.mark.parametrize(
    "text",
    [
        "No channels here.",
        "#no-such-channel",
        # Two channels have this name: which one is meant is not known.
        "#testing",
        "Already linked: <#12>",
        "https://smarter.dev/jam#jam-chat",
        "https://smarter.dev/#jam-chat",
        "issue#jam-chat and C#jam",
        "##jam-chat",
        "&#jam;",
        "`#jam-chat`",
        "```\n#jam-chat\n```",
        "```\n#jam-chat never closed",
        "```\n#jam-chat `never` closed",
        # A span in double backticks, which may hold a single one.
        "``#jam-chat``",
        "``a ` #jam-chat``",
        # A span that runs over a line break.
        "`first line\n#jam-chat`",
        "``first line\n#jam-chat\nlast``",
        # The fragment of a link.
        "https://smarter.dev/search?q=#jam-chat",
        "https://smarter.dev/jam-#jam-chat",
        "https://smarter.dev/a.html?x=(1)#jam-chat",
        "[the page](https://smarter.dev/?q=#jam-chat)",
        "/search?q=#jam-chat and page-#jam-chat",
        "# jam-chat",
        "#",
    ],
)
def test_other_text_is_left_as_written(text):
    assert link_channel_mentions(text, CHANNELS) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("``#jam-chat`` #jam-news", "``#jam-chat`` <#11>"),
        ("#jam `a\n#jam-chat` #jam-news", "<#15> `a\n#jam-chat` <#11>"),
        # A backtick that nothing closes is not code.
        ("it`s #jam-chat", "it`s <#12>"),
        ("`` #jam-chat", "`` <#12>"),
        # Two backticks do not close one.
        ("`a `` #jam-chat` #jam-news", "`a `` #jam-chat` <#11>"),
        (
            "https://smarter.dev/?q=#jam-chat then #jam-chat",
            "https://smarter.dev/?q=#jam-chat then <#12>",
        ),
        ("#jam-chat: https://smarter.dev/#jam", "<#12>: https://smarter.dev/#jam"),
        ("a = #jam-chat", "a = <#12>"),
        ("- #jam-chat", "- <#12>"),
    ],
)
def test_only_the_code_and_the_links_are_kept(text, expected):
    assert link_channel_mentions(text, CHANNELS) == expected


def test_code_is_kept_and_the_text_around_it_is_linked():
    text = "#jam-chat `#jam-chat` #jam-news\n```py\n#jam-news\n```\n#jam"

    assert link_channel_mentions(text, CHANNELS) == (
        "<#12> `#jam-chat` <#11>\n```py\n#jam-news\n```\n<#15>"
    )


def test_a_result_over_the_limit_is_left_as_written():
    text = "#jam-chat " * 3

    assert link_channel_mentions(text, CHANNELS, limit=len(text)) == "<#12> " * 3
    assert link_channel_mentions(text, CHANNELS, limit=17) == text


def test_no_channels_means_no_change():
    assert link_channel_mentions("#jam-chat", []) == "#jam-chat"


def _rest(channels=(), error=None) -> Mock:
    rest = Mock()
    rest.fetch_guild_channels = AsyncMock(
        return_value=list(channels), side_effect=error
    )
    return rest


def _channel(id: int, name: str | None, type: int = 0) -> SimpleNamespace:
    return SimpleNamespace(id=id, name=name, type=type)


async def test_categories_are_not_channels_to_mention():
    rest = _rest(
        [_channel(1, "jam-chat", 4), _channel(2, "jam-chat"), _channel(3, None)]
    )

    assert await fetch_channel_names(rest, "5") == [("jam-chat", 2)]
    rest.fetch_guild_channels.assert_awaited_once_with(5)


async def test_text_is_linked_with_the_guilds_channels():
    rest = _rest([_channel(1, "Code Jams", 4), _channel(12, "jam-chat")])

    assert await with_channel_mentions("See #jam-chat", rest, 5) == "See <#12>"


async def test_text_is_returned_as_written_when_discord_fails():
    rest = _rest(error=RuntimeError("down"))

    assert await with_channel_mentions("See #jam-chat", rest, 5) == "See #jam-chat"


@pytest.mark.parametrize(("text", "guild"), [("No name", 5), ("See #jam-chat", None)])
async def test_discord_is_not_asked_without_a_name_or_a_guild(text, guild):
    rest = _rest([_channel(12, "jam-chat")])

    assert await with_channel_mentions(text, rest, guild) == text
    rest.fetch_guild_channels.assert_not_awaited()


def _bot(cached=(), fetched=(), error=None) -> Mock:
    bot = Mock()
    bot.cache.get_guild_channels_view_for_guild.return_value = {
        channel.id: channel for channel in cached
    }
    bot.rest = _rest(fetched, error)
    return bot


async def test_the_bot_links_from_its_cache_without_asking_discord():
    bot = _bot(cached=[_channel(1, "help", 4), _channel(12, "help")])

    assert await bot_channel_mentions("Ask in #help", bot, "5") == "Ask in <#12>"
    bot.cache.get_guild_channels_view_for_guild.assert_called_once_with(5)
    bot.rest.fetch_guild_channels.assert_not_awaited()


async def test_the_bot_asks_discord_when_its_cache_is_empty():
    bot = _bot(fetched=[_channel(12, "help")])

    assert await bot_channel_mentions("Ask in #help", bot, 5) == "Ask in <#12>"


async def test_a_bot_without_a_cache_asks_discord():
    bot = SimpleNamespace(rest=_rest([_channel(12, "help")]))

    assert await bot_channel_mentions("Ask in #help", bot, 5) == "Ask in <#12>"


async def test_the_bot_posts_as_written_when_channels_cannot_be_read():
    bot = _bot(error=RuntimeError("down"))
    bot.cache.get_guild_channels_view_for_guild.side_effect = RuntimeError("cache")

    assert await bot_channel_mentions("Ask in #help", bot, 5) == "Ask in #help"


async def test_the_bot_keeps_a_message_that_mentions_would_make_too_long():
    bot = _bot(cached=[_channel(123456789012345678, "help")])
    text = "#help " * 300

    assert await bot_channel_mentions(text, bot, 5) == text


@pytest.mark.parametrize(("text", "guild"), [("No name", 5), ("In #help", None)])
async def test_the_bot_reads_no_channels_without_a_name_or_a_guild(text, guild):
    bot = _bot(cached=[_channel(12, "help")])

    assert await bot_channel_mentions(text, bot, guild) == text
    bot.cache.get_guild_channels_view_for_guild.assert_not_called()
