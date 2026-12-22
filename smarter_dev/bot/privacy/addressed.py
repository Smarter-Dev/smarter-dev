"""Whether a Discord message is addressed to this bot.

"The bot" is one bot with up to two Discord ids; which of them counts, and
until when, is :mod:`smarter_dev.bot.bot_identities`. Every function takes the
existing bot's id and adds the configured rest.

A member on "replies and mentions only" lets the bot read just two kinds of
message from them: one carrying a real Discord mention of the bot's own user
id, and a direct reply to a message the bot wrote (ping on or off). Nothing
else counts: the bot's name typed as text, ``@everyone``, a reply to someone
else, a forward, an automatic response or simply talking in a thread the bot
is in.

Discord's own metadata decides it: the message's mention ids, its type and the
author of the message it replies to. The text can only rule a mention out: once
chat has moved to Qubit, a mention of the existing bot that Discord added
because a reply pings is not one the member typed. When Discord left the
replied-to message out, its author is looked up among messages the caller
already holds; an author nobody can confirm means "not addressed".
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from smarter_dev.bot.bot_identities import BotIdentities
from smarter_dev.shared.config import get_settings

REPLY_MESSAGE_TYPE = 19

__all__ = [
    "REPLY_MESSAGE_TYPE",
    "addressed_to_bot",
    "identities_for",
    "mentions_bot",
    "referenced_message_id",
    "replies_to_bot",
]


def identities_for(bot_user_id: Any) -> BotIdentities:
    """The existing bot's id with the configured Qubit id and cutoff."""
    settings = get_settings()
    return BotIdentities(
        reader_id=str(bot_user_id) if bot_user_id else None,
        qubit_id=settings.qubit_user_id or None,
        switched_at=settings.qubit_switched_at,
    )


def referenced_message_id(message: Any) -> int | None:
    """The id of the message ``message`` replies to, from whichever of the
    replied-to message or the reference Discord sent."""
    referenced = getattr(message, "referenced_message", None)
    if referenced is not None and getattr(referenced, "id", None) is not None:
        return int(referenced.id)
    reference = getattr(message, "message_reference", None)
    reference_id = getattr(reference, "id", None) if reference is not None else None
    return int(reference_id) if reference_id is not None else None


def addressed_to_bot(
    message: Any,
    bot_user_id: Any,
    known_author_ids: Mapping[int, int] | None = None,
) -> bool:
    """True when ``message`` mentions the bot or is a reply to the bot.

    ``known_author_ids`` maps message ids to author ids for messages the
    caller fetched alongside ``message``; it resolves a reply whose
    replied-to message Discord did not include.
    """
    return mentions_bot(message, bot_user_id) or replies_to_bot(
        message, bot_user_id, known_author_ids
    )


def mentions_bot(message: Any, bot_user_id: Any) -> bool:
    """True when ``message`` carries a real Discord mention of the bot."""
    return identities_for(bot_user_id).mention_counts(
        getattr(message, "user_mentions_ids", None) or (),
        getattr(message, "id", None),
        getattr(message, "content", None),
    )


def replies_to_bot(
    message: Any,
    bot_user_id: Any,
    known_author_ids: Mapping[int, int] | None = None,
) -> bool:
    """True when ``message`` is a Discord reply to a message the bot wrote,
    whether or not the reply pings."""
    if getattr(message, "type", None) != REPLY_MESSAGE_TYPE:
        return False
    return identities_for(bot_user_id).reply_counts(
        _replied_to_author_id(message, known_author_ids or {}),
        referenced_message_id(message),
    )


def _replied_to_author_id(message: Any, known_author_ids: Mapping[int, int]) -> int | None:
    referenced = getattr(message, "referenced_message", None)
    author = getattr(referenced, "author", None) if referenced is not None else None
    if author is not None and getattr(author, "id", None) is not None:
        return int(author.id)
    replied_to_id = referenced_message_id(message)
    if replied_to_id is None:
        return None
    return known_author_ids.get(replied_to_id)
