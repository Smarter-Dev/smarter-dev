"""Turn ``#channel-name`` written in a message into a real channel mention.

A message typed in the admin, or written by a model, names a channel the way
people read it: ``#jam-chat``. Discord only links ``<#channel id>``; the name
alone is posted as plain text. ``link_channel_mentions`` rewrites the names of
the guild's channels and leaves everything else as it was written.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from typing import Any

logger = logging.getLogger(__name__)

# Discord's limit on the text of one message.
MESSAGE_LIMIT = 2000

_CATEGORY = 4

# ``#name`` that starts a word. Not after a word character, ``/``, ``=`` or
# ``-`` (the fragment of a link: ``page#top``, ``/#top``, ``?q=#top``), ``<``
# (already a mention), ``#`` or ``&`` (``&#39;``).
_NAME = re.compile(r"(?<![\w/=<&#-])#([\w-]{1,100})")

# Posted as written, in the order tried:
# - code: one or more backticks up to the next run of exactly as many. That is
#   a span in single or double backticks, on one line or across several, and a
#   fenced block;
# - a fenced block that is never closed, to the end of the text;
# - a link, whatever its fragment looks like.
_KEPT = re.compile(
    r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)|```.*\Z|https?://\S+",
    re.DOTALL,
)


def _by_name(channels: Iterable[tuple[str, int]]) -> dict[str, int | None]:
    """Channel ids by name. A name two channels share maps to ``None``."""
    ids: dict[str, int | None] = {}
    for name, channel_id in channels:
        key = name.casefold()
        ids[key] = None if key in ids and ids[key] != channel_id else channel_id
    return ids


def link_channel_mentions(
    text: str, channels: Iterable[tuple[str, int]], *, limit: int | None = None
) -> str:
    """``text`` with each ``#name`` of a channel in ``channels`` made a mention.

    ``channels`` is the guild's ``(name, id)`` pairs. A name is matched whole
    and without regard to case. A name that no channel has, or that more than
    one channel has, is left as written, and so are code and links.

    If the result would be longer than ``limit`` the text is returned
    unchanged: a mention is longer than the name it replaces, and a message
    that fits must not be made one Discord refuses.
    """
    if "#" not in text:
        return text
    ids = _by_name(channels)
    if not ids:
        return text

    def mention(match: re.Match[str]) -> str:
        name = match.group(1)
        # "_see #jam-chat_" and "#jam-chat-" end in a character a name may
        # hold. Try the whole word first, then without that ending.
        tail = ""
        while name:
            channel_id = ids.get(name.casefold())
            if channel_id is not None:
                return f"<#{channel_id}>{tail}"
            if name[-1] not in "-_":
                break
            name, tail = name[:-1], name[-1] + tail
        return match.group(0)

    pieces: list[str] = []
    end = 0
    for kept in _KEPT.finditer(text):
        pieces.append(_NAME.sub(mention, text[end : kept.start()]))
        pieces.append(kept.group(0))
        end = kept.end()
    pieces.append(_NAME.sub(mention, text[end:]))
    linked = "".join(pieces)
    if limit is not None and len(linked) > limit:
        return text
    return linked


async def fetch_channel_names(rest: Any, guild_id: int | str) -> list[tuple[str, int]]:
    """The ``(name, id)`` of every channel of the guild that can be mentioned."""
    return [
        (channel.name, int(channel.id))
        for channel in await rest.fetch_guild_channels(int(guild_id))
        if channel.name and int(channel.type) != _CATEGORY
    ]


async def with_channel_mentions(
    text: str,
    rest: Any,
    guild_id: int | str | None,
    *,
    limit: int | None = MESSAGE_LIMIT,
) -> str:
    """``text`` ready to post in the guild, its channel names made mentions.

    Never raises and never holds a message back: if the guild's channels
    cannot be read the text is returned as written.
    """
    if not guild_id or not _NAME.search(text):
        return text
    try:
        channels = await fetch_channel_names(rest, guild_id)
        return link_channel_mentions(text, channels, limit=limit)
    except Exception:  # noqa: BLE001 - the message is posted either way
        logger.warning(
            "channel names of guild %s could not be read; posting as written",
            guild_id,
            exc_info=True,
        )
        return text


def cached_channel_names(bot: Any, guild_id: int | str) -> list[tuple[str, int]]:
    """The guild's mentionable channels as the bot's gateway cache knows them.

    Empty when the bot keeps no cache or has not seen the guild.
    """
    cache = getattr(bot, "cache", None)
    if cache is None:
        return []
    view = cache.get_guild_channels_view_for_guild(int(guild_id))
    return [
        (channel.name, int(channel.id))
        for channel in view.values()
        if channel.name and int(channel.type) != _CATEGORY
    ]


async def bot_channel_mentions(
    text: str,
    bot: Any,
    guild_id: int | str | None,
    *,
    limit: int | None = MESSAGE_LIMIT,
) -> str:
    """``text`` ready for the bot to post in the guild.

    For senders that hold the running bot. The channel names come from the
    bot's cache, so a chat reply costs no request; Discord is asked only when
    the cache has nothing for the guild. Never raises: on any failure the text
    is returned as written.
    """
    if not guild_id or not isinstance(text, str) or not _NAME.search(text):
        return text
    try:
        channels = cached_channel_names(bot, guild_id)
        if not channels:
            channels = await fetch_channel_names(bot.rest, guild_id)
        return link_channel_mentions(text, channels, limit=limit)
    except Exception:  # noqa: BLE001 - the message is posted either way
        logger.warning(
            "channel names of guild %s could not be read; posting as written",
            guild_id,
            exc_info=True,
        )
        return text
