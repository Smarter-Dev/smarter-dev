"""Build an ``AgentInput`` from live Discord state.

Two entry points:

- ``build_initial_input`` — used on the first activation of an engagement
  (the @mention or reply that wakes the engine). Pulls the last ~10 channel
  messages so the agent can read the room, and merges in durable memory
  (``topic`` + ``notes``) from Redis.

- ``build_followup_input`` — used on every subsequent turn. Takes a snapshot
  of hikari messages already pulled out of the engine's queue and only
  passes those forward — older context lives in the agent's Pydantic AI
  message history.

Persistent memory (the guild's long-term blob, today's notes, and the short-term
event log) arrives here as plain *parameters*, never as a dependency: this module
talks to Discord and Redis-backed channel memory, and the engine — which already
resolves the override, the budget and the image quota — is the one place that
knows how to fetch guild memory and, crucially, when NOT to (a follow-up turn
must not re-send a blob that is already in history).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import hikari

from smarter_dev.bot.agents.chat_models import (
    Author,
    ChannelInfo,
    FollowupAgentInput,
    GuildEventView,
    InitialAgentInput,
    Me,
    MemoryNote,
    Message,
    MessageAttachment,
)
from smarter_dev.bot.privacy.addressed import addressed_to_bot
from smarter_dev.bot.privacy.addressed import identities_for
from smarter_dev.bot.privacy.addressed import mentions_bot as message_mentions_bot
from smarter_dev.bot.privacy.addressed import replies_to_bot
from smarter_dev.bot.privacy.blocked_users import get_blocked_users
from smarter_dev.bot.privacy.blocked_users import redact_blocked_mentions
from smarter_dev.bot.services.chat_memory import ChatMemory
from smarter_dev.bot.utils.messages import (
    fetch_channel_info,
    fetch_user_roles,
    resolve_mentions,
)

logger = logging.getLogger(__name__)

CONTEXT_MESSAGE_LIMIT = 10


async def build_initial_input(
    *,
    bot: hikari.GatewayBot,
    channel_id: int,
    guild_id: int,
    memory: ChatMemory,
    trigger_message: hikari.Message,
    long_term_memory: str | None = None,
    long_term_memory_updated_at: datetime | None = None,
    behavior: str | None = None,
    personality: str | None = None,
    facts: str | None = None,
    memory_notes: list[MemoryNote] | None = None,
    guild_events: list[GuildEventView] | None = None,
) -> InitialAgentInput:
    """Build the input for the first activation of an engagement.

    Pulls the last ``CONTEXT_MESSAGE_LIMIT`` channel messages *before* the
    activation trigger and surfaces them as ``channel_history``. The trigger
    itself is passed in as ``activation_message`` so the agent doesn't have
    to guess which message woke it up.

    The persistent-memory arguments are the engine's activation read, passed
    through unchanged: ``long_term_memory`` is the guild's blob (with the date
    its dream wrote it), ``behavior``, ``personality`` and ``facts`` its smaller
    durable blocks, ``memory_notes`` are the thoughts the agent kept since
    midnight UTC, and ``guild_events`` is the full rolling hour of what the
    bot's own account did. All are optional — an activation with nothing to
    remember simply renders no memory blocks.
    """
    raw_history = await _fetch_messages_before(
        bot, channel_id, before_id=trigger_message.id, limit=CONTEXT_MESSAGE_LIMIT
    )
    topic, notes = await _read_topic_and_notes(memory, channel_id)

    # Convert history + trigger together so authors/channel cover everything.
    all_msgs = raw_history + [trigger_message]
    messages, authors, channel, me = await _convert(
        bot=bot,
        channel_id=channel_id,
        guild_id=guild_id,
        raw_messages=all_msgs,
    )
    # Split: trigger is the message whose ID matches; everything else is history.
    trigger_str_id = str(trigger_message.id)
    history_messages = [m for m in messages if m.message_id != trigger_str_id]
    trigger_messages = [m for m in messages if m.message_id == trigger_str_id]
    if not trigger_messages:
        # Should never happen, but fall back to converting the trigger alone.
        trigger_only, _, _, _ = await _convert(
            bot=bot,
            channel_id=channel_id,
            guild_id=guild_id,
            raw_messages=[trigger_message],
        )
        trigger_messages = trigger_only

    return InitialAgentInput(
        me=me,
        channel_history=history_messages,
        activation_message=trigger_messages[0],
        authors=authors,
        channel=channel,
        now_utc=datetime.now(UTC),
        topic=topic,
        notes=notes,
        long_term_memory=long_term_memory,
        long_term_memory_updated_at=long_term_memory_updated_at,
        behavior=behavior,
        personality=personality,
        facts=facts,
        memory_notes=list(memory_notes or []),
        guild_events=list(guild_events or []),
    )


async def build_followup_input(
    *,
    bot: hikari.GatewayBot,
    channel_id: int,
    guild_id: int,
    queued: list[hikari.Message],
    memory: ChatMemory,
    long_term_memory: str | None = None,
    long_term_memory_updated_at: datetime | None = None,
    behavior: str | None = None,
    personality: str | None = None,
    facts: str | None = None,
    new_guild_events: list[GuildEventView] | None = None,
) -> FollowupAgentInput:
    """Build the input for a follow-up turn inside an active engagement.

    Only the queued messages (already drained from the engine queue) are
    surfaced. ``topic`` and ``notes`` are re-read from durable memory on
    every turn so the agent always sees the most recent version.

    ``new_guild_events`` is only what the bot's account did since the last turn —
    the full hour went out at activation and is still in history. ``long_term_memory``
    (with ``behavior``, ``personality`` and ``facts``) is normally ``None`` for the same
    reason; the engine sets them only to re-emit the blocks after a compaction
    drained the history that carried them.
    """
    messages, authors, channel, me = await _convert(
        bot=bot,
        channel_id=channel_id,
        guild_id=guild_id,
        raw_messages=queued,
    )
    topic, notes = await _read_topic_and_notes(memory, channel_id)
    return FollowupAgentInput(
        me=me,
        new_messages=messages,
        authors=authors,
        channel=channel,
        now_utc=datetime.now(UTC),
        topic=topic,
        notes=notes,
        long_term_memory=long_term_memory,
        long_term_memory_updated_at=long_term_memory_updated_at,
        behavior=behavior,
        personality=personality,
        facts=facts,
        new_guild_events=list(new_guild_events or []),
    )


def _build_attachments(
    msg: hikari.Message, *, is_self: bool
) -> list[MessageAttachment]:
    """Surface a message's attachments as readable URLs for the agent.

    Attachments on the bot's *own* messages are hidden entirely — the bot
    shouldn't try to read files it posted itself (e.g. its own .ogg voice
    replies).
    """
    if is_self:
        return []
    return [
        MessageAttachment(
            url=att.url,
            media_type=(getattr(att, "media_type", None) or None),
            filename=(getattr(att, "filename", "") or None),
            size=(getattr(att, "size", None) or None),
        )
        for att in msg.attachments or []
    ]


async def _convert(
    *,
    bot: hikari.GatewayBot,
    channel_id: int,
    guild_id: int,
    raw_messages: list[hikari.Message],
) -> tuple[list[Message], list[Author], ChannelInfo, Me]:
    bot_user = bot.get_me()
    bot_user_id = bot_user.id if bot_user else None
    identities = identities_for(bot_user_id)

    blocked = get_blocked_users()
    window_ids = {msg.id for msg in raw_messages}
    window_author_ids = {msg.id: msg.author.id for msg in raw_messages}
    messages: list[Message] = []
    visible_messages: list[hikari.Message] = []
    for msg in raw_messages:
        if blocked.is_blocked(
            msg.author.id,
            msg.id,
            directed=addressed_to_bot(msg, bot_user_id, window_author_ids),
        ):
            # Position only: no id, author, time, reply, mentions or files.
            messages.append(
                Message(message_id="", author_id="", body="", blocked=True)
            )
            continue
        visible_messages.append(msg)
        body = msg.content or ""
        if identities.is_me(msg.author.id) and not body.strip():
            continue
        # Redact before resolution, which would turn the id into a name.
        resolved_body = await resolve_mentions(
            redact_blocked_mentions(body, blocked), bot, guild_id
        )
        ref = getattr(msg, "referenced_message", None)
        ref_author = getattr(ref, "author", None) if ref is not None else None
        if ref_author is not None and blocked.is_blocked(
            ref_author.id,
            ref.id,
            directed=addressed_to_bot(ref, bot_user_id, window_author_ids),
        ):
            # A reply to a hidden message names nothing about it and carries
            # none of its files.
            ref = None
            ref_author = None
        reply_to = str(ref.id) if ref else None
        reply_to_author_id = str(ref_author.id) if ref_author else None
        # The same rule that decided visibility above, so a stored history
        # read back later keeps exactly the messages addressed to the bot.
        reply_to_is_self = replies_to_bot(msg, bot_user_id, window_author_ids)
        reactions = [
            (reaction.emoji.name if hasattr(reaction.emoji, "name") else str(reaction.emoji))
            for reaction in (msg.reactions or [])
        ]
        mentions_bot = message_mentions_bot(msg, bot_user_id)
        is_self = identities.is_me(msg.author.id)
        messages.append(
            Message(
                message_id=str(msg.id),
                author_id=str(msg.author.id),
                reply_to_message_id=reply_to,
                reply_to_author_id=reply_to_author_id,
                reply_to_is_self=reply_to_is_self,
                body=resolved_body,
                reactions=reactions,
                attachments=_build_attachments(msg, is_self=is_self),
                reply_to_attachments=(
                    _build_attachments(ref, is_self=reply_to_is_self)
                    if ref is not None and ref.id not in window_ids
                    else []
                ),
                sent_at=getattr(msg, "created_at", None) or getattr(msg, "timestamp", None),
                mentions_bot=mentions_bot,
            )
        )

    authors = await _build_authors(bot, guild_id, visible_messages)
    channel = await _build_channel_info(bot, channel_id)

    identity = identities.for_prompt(bot_user.username if bot_user else "bot")
    me = Me(
        user_id=identity.user_id,
        username=identity.name,
        other_user_id=identity.other_user_id,
        other_username=identity.other_name,
    )
    return messages, authors, channel, me


async def _read_topic_and_notes(
    memory: ChatMemory, channel_id: int
) -> tuple[str | None, str | None]:
    """The channel's topic and running notes, with blocked ids redacted: they
    may have been written before someone opted out (#100)."""
    topic = await memory.topic_for_activation(channel_id)
    notes = await memory.get_notes(channel_id)
    blocked = get_blocked_users()
    return (
        None if topic is None else redact_blocked_mentions(topic, blocked),
        None if notes is None else redact_blocked_mentions(notes, blocked),
    )


async def _fetch_recent_messages(
    bot: hikari.GatewayBot,
    channel_id: int,
    limit: int,
) -> list[hikari.Message]:
    """Fetch the most recent messages in oldest-first order."""
    fetched: list[hikari.Message] = []
    async for msg in bot.rest.fetch_messages(channel_id).limit(limit):
        fetched.append(msg)
    fetched.reverse()
    return fetched


async def _fetch_messages_before(
    bot: hikari.GatewayBot,
    channel_id: int,
    *,
    before_id: int,
    limit: int,
) -> list[hikari.Message]:
    """Fetch up to ``limit`` channel messages older than ``before_id``,
    oldest-first.

    Note: hikari takes ``before`` as a kwarg on ``fetch_messages``; the
    returned ``LazyIterator`` has ``.limit`` but no chainable ``.before``.
    """
    fetched: list[hikari.Message] = []
    iterator = bot.rest.fetch_messages(channel_id, before=int(before_id)).limit(limit)
    async for msg in iterator:
        fetched.append(msg)
    fetched.reverse()
    return fetched


async def _build_authors(
    bot: hikari.GatewayBot,
    guild_id: int,
    messages: list[hikari.Message],
) -> list[Author]:
    """Build Author entries for the authors of ``messages``, the messages the
    model may read; an author whose messages are all hidden gets no entry, so
    their name, roles and id stay out.
    """
    seen: dict[int, hikari.User] = {}
    for msg in messages:
        if msg.author.id not in seen:
            seen[msg.author.id] = msg.author

    guild_roles: dict[int, str] = {}
    try:
        roles = await bot.rest.fetch_roles(guild_id)
        guild_roles = {r.id: r.name for r in roles}
    except Exception as e:
        logger.debug(
            "Could not fetch guild roles for %s: %s", guild_id, type(e).__name__
        )

    authors: list[Author] = []
    for user_id, user in seen.items():
        nickname: str | None = None
        try:
            member = await bot.rest.fetch_member(guild_id, user_id)
            nickname = member.nickname
        except Exception:
            pass

        role_names = await fetch_user_roles(bot, guild_id, user_id, guild_roles)
        authors.append(
            Author(
                user_id=str(user_id),
                username=user.username,
                nickname=nickname,
                role_names=role_names,
            )
        )
    return authors


async def _build_channel_info(
    bot: hikari.GatewayBot,
    channel_id: int,
) -> ChannelInfo:
    info = await fetch_channel_info(bot, channel_id)
    return ChannelInfo(
        channel_id=str(channel_id),
        name=info.get("channel_name") or f"channel-{channel_id}",
        description=info.get("channel_description"),
    )


def reblank_newly_blocked(
    agent_input: InitialAgentInput | FollowupAgentInput, blocked
) -> bool:
    """Apply the blocked-users list again to an input built a moment ago.

    The engine calls this immediately before the model call (#100): someone
    can opt out while a turn is being prepared, and the input was converted
    against the list as it was then. Their messages turn into the same
    position-only placeholder :func:`_convert` writes, and the author entry
    of anyone who opted out goes. A member on "replies and mentions only"
    keeps the messages that mention or reply to the bot. Returns True when
    the activation message is now hidden, so the turn must not run at all.
    """

    def hidden(message: Message) -> bool:
        return bool(message.author_id) and blocked.is_blocked(
            message.author_id,
            message.message_id,
            directed=message.mentions_bot or message.reply_to_is_self,
        )

    def without_hidden_reply_target(message: Message) -> Message:
        target_author = message.reply_to_author_id
        if not target_author or not blocked.is_blocked(
            target_author, message.reply_to_message_id
        ):
            return message
        # Whether the replied-to message was addressed to the bot is not
        # kept, so its files go whenever its author could be hidden.
        if blocked.is_opted_out(target_author):
            return message.model_copy(
                update={
                    "reply_to_message_id": None,
                    "reply_to_author_id": None,
                    "reply_to_attachments": [],
                }
            )
        return message.model_copy(update={"reply_to_attachments": []})

    def reread(message: Message) -> Message:
        if message.blocked:
            return message
        if hidden(message):
            return Message(message_id="", author_id="", body="", blocked=True)
        return without_hidden_reply_target(message)

    def blank(messages: list[Message]) -> list[Message]:
        return [reread(m) for m in messages]

    agent_input.authors = [
        a for a in agent_input.authors if not blocked.is_opted_out(a.user_id)
    ]
    if isinstance(agent_input, InitialAgentInput):
        trigger = agent_input.activation_message
        if trigger.blocked or hidden(trigger):
            return True
        agent_input.activation_message = without_hidden_reply_target(trigger)
        agent_input.channel_history = blank(agent_input.channel_history)
        return False
    agent_input.new_messages = blank(agent_input.new_messages)
    return False


def input_author_ids(
    agent_input: InitialAgentInput | FollowupAgentInput,
) -> frozenset[str]:
    """Who wrote the messages this input carries (placeholders name no one).

    The ``remember`` tool refuses to keep a note once one of them is on the
    blocked-users list (#100).
    """
    if isinstance(agent_input, InitialAgentInput):
        messages = [*agent_input.channel_history, agent_input.activation_message]
    else:
        messages = agent_input.new_messages
    return frozenset(m.author_id for m in messages if m.author_id and not m.blocked)
