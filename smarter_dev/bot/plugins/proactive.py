"""Proactive chat bot plugin: watcher scheduling and /proactive toggle.

The default generative watcher has two scheduling modes per enabled channel:

- PASSIVE (the default, all messages at all times): messages buffer and the
  15-minute sweep reviews each batch through the DeepSeek watcher — cold
  entries happen here, at sweep latency and minimal cost.
- ACTIVE ingest: when a member engages the bot (@mention or reply to a bot
  message) the channel switches to the fast 15s-quiet/60s-cap debounce for
  ACTIVE_WINDOW_SECONDS, so the conversation feels responsive; every
  further engagement extends the window, and it decays back to passive by
  absence.

When Jev is configured, every channel instead uses ten-message batches with
five minutes of quiet or ten minutes from the oldest pending message as its
partial-batch deadline. Engagement still wakes the agent immediately.

Other activity goes through the watcher gate. The agent (Gemini 3.8 Flash by
default, full chat-tool parity) acts or deliberately stays silent. Its watch
instructions persist per channel via the proactive-settings API, and its history
persists in Redis.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import logging
import os
import socket
import time
from collections import OrderedDict
from collections import deque
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from uuid import UUID
from uuid import uuid4

import hikari
import lightbulb
from pydantic import ValidationError
from pydantic_ai.messages import ModelMessage
from pydantic_ai.messages import ModelMessagesTypeAdapter
from redis.exceptions import RedisError

from smarter_dev.bot import leadership
from smarter_dev.bot.agents.response_fitting import SUMMARIZE_THRESHOLD
from smarter_dev.bot.agents.response_fitting import fit_writer_message
from smarter_dev.bot.agents.response_fitting import split_for_discord
from smarter_dev.bot.chat_sender import chat_rest
from smarter_dev.bot.forum_posts import EffectiveSettings
from smarter_dev.bot.forum_posts import cached_thread_label
from smarter_dev.bot.forum_posts import effective_settings
from smarter_dev.bot.forum_posts import forum_parents
from smarter_dev.bot.forum_posts import forum_post_label
from smarter_dev.bot.forum_posts import new_post_preamble
from smarter_dev.bot.forum_posts import post_info
from smarter_dev.bot.forum_posts import thread_label
from smarter_dev.bot.plugins.admin_gate import is_admin
from smarter_dev.bot.privacy.addressed import addressed_to_bot
from smarter_dev.bot.privacy.addressed import identities_for
from smarter_dev.bot.privacy.blocked_users import get_blocked_users
from smarter_dev.bot.privacy.blocked_users import redact_blocked_mentions
from smarter_dev.bot.privacy.gate import blank_proactive_messages
from smarter_dev.bot.privacy.gate import checked_ledgered_text
from smarter_dev.bot.proactive.adapter import JEV_WATCHER_CONTEXT_SIZE
from smarter_dev.bot.proactive.adapter import WATCHER_CONTEXT_SIZE
from smarter_dev.bot.proactive.adapter import AgentConsumer
from smarter_dev.bot.proactive.adapter import WatcherProducer
from smarter_dev.bot.proactive.adapter import bot_directed_message_ids
from smarter_dev.bot.proactive.agent import OPERATING_POLICY_BRIEF
from smarter_dev.bot.proactive.agent import KimiAgentRunner
from smarter_dev.bot.proactive.agent import build_guild_agent_system_prompt
from smarter_dev.bot.proactive.agent import estimated_history_tokens
from smarter_dev.bot.proactive.agent import fold_whole_history
from smarter_dev.bot.proactive.agent import is_summary_only
from smarter_dev.bot.proactive.agent import leading_note_pair
from smarter_dev.bot.proactive.agent import self_compaction_summary
from smarter_dev.bot.proactive.channel_labels import saved_channel_ids
from smarter_dev.bot.proactive.channel_labels import with_current_channel_labels
from smarter_dev.bot.proactive.contracts import ControlCommand
from smarter_dev.bot.proactive.contracts import NotificationEnvelope
from smarter_dev.bot.proactive.environment import ChannelEnvironment
from smarter_dev.bot.proactive.environment import InstructionStore
from smarter_dev.bot.proactive.fold_cost import fold_pays_estimated
from smarter_dev.bot.proactive.history_recheck import DiscordUnavailable
from smarter_dev.bot.proactive.history_recheck import rechecked_through_discord
from smarter_dev.bot.proactive.history_store import HistoryUnreadable
from smarter_dev.bot.proactive.history_store import ProactiveHistoryStore
from smarter_dev.bot.proactive.history_store import oldest_verbatim_at
from smarter_dev.bot.proactive.message_privacy import LedgeredText
from smarter_dev.bot.proactive.models import build_twopass_model
from smarter_dev.bot.proactive.models import build_watcher_runner
from smarter_dev.bot.proactive.models import resolve_agent_model_id
from smarter_dev.bot.proactive.notifications import Notification
from smarter_dev.bot.proactive.notifications import NotificationQueue
from smarter_dev.bot.proactive.notifications import channel_enabled_notification
from smarter_dev.bot.proactive.notifications import instruction_expired_notification
from smarter_dev.bot.proactive.notifications import mention_notification
from smarter_dev.bot.proactive.notifications import mode_change_notification
from smarter_dev.bot.proactive.notifications import new_post_notification
from smarter_dev.bot.proactive.notifications import reaction_notification
from smarter_dev.bot.proactive.notifications import recovery_notification
from smarter_dev.bot.proactive.notifications import render_ledgered_notifications
from smarter_dev.bot.proactive.notifications import reply_notification
from smarter_dev.bot.proactive.parity import ProactiveDeps
from smarter_dev.bot.proactive.parity import build_proactive_agent
from smarter_dev.bot.proactive.redis_queue import RedisNotificationQueue
from smarter_dev.bot.proactive.types import ActivationContext
from smarter_dev.bot.proactive.types import ChannelAttachment
from smarter_dev.bot.proactive.types import ChannelMessage
from smarter_dev.bot.proactive.types import blocked_channel_message
from smarter_dev.bot.proactive.watcher import JevWatcherRunner
from smarter_dev.bot.proactive.watcher import SkimRunner
from smarter_dev.bot.proactive.watcher import WatcherRunner
from smarter_dev.bot.proactive.watcher import merge_usage
from smarter_dev.bot.proactive.watcher import meter_usage_dict
from smarter_dev.bot.proactive.windows import JEV_BATCH_SIZE
from smarter_dev.bot.proactive.windows import JEV_MAX_WAIT_SECONDS
from smarter_dev.bot.proactive.windows import JEV_QUIET_SECONDS
from smarter_dev.bot.proactive.windows import MAX_WAIT_SECONDS
from smarter_dev.bot.proactive.windows import PASSIVE_SECONDS
from smarter_dev.bot.proactive.windows import QUIET_SECONDS
from smarter_dev.bot.services.exceptions import APIError
from smarter_dev.bot.services.proactive_settings_service import ProactiveSettingsService
from smarter_dev.bot.utils.channel_mentions import bot_channel_mentions
from smarter_dev.shared.exception_logging import log_exception
from smarter_dev.shared.proactive_channel_wake import CHANNEL_ENABLED_MAX_AGE
from smarter_dev.shared.proactive_channel_wake import CHANNEL_ENABLED_STREAM
from smarter_dev.shared.proactive_channel_wake import ChannelEnabledRequest
from smarter_dev.shared.retention_policy import AGENT_VERBATIM_AGE_FOLD_AT
from smarter_dev.shared.retention_policy import PROACTIVE_IDLE_SWEEP_TICK
from smarter_dev.shared.retention_policy import PROACTIVE_IDLE_WINDOW
from smarter_dev.shared.usage_meter import UsageMeter

logger = logging.getLogger(__name__)

plugin = lightbulb.Plugin("proactive")

MODERATOR_DENIAL_MESSAGE = (
    "The /proactive command is limited to moderators — it needs the Manage "
    "Messages permission."
)
# How long a channel stays in active ingest (fast 15s/60s debounce) after a
# member engages the bot; outside it, messages wait for the 15-min sweep.
ACTIVE_WINDOW_SECONDS = 600
# Review messages buffered during startup promptly, then use the normal cadence.
FIRST_PASSIVE_SWEEP_SECONDS = 120
# How often the guild/channel memory bundle is re-read and injected into the
# agent's brief; the refresh runs lazily on the next wake after expiry.
MEMORY_REFRESH_SECONDS = 3600
# Restart recovery: how far back a startup catch-up wake may reach, and how
# many missed messages it will at most replay.
CATCHUP_MAX_AGE_SECONDS = 3600
CATCHUP_MAX_MESSAGES = 50
# A forum that sends new posts straight to the agent does so for at most
# this many posts in any rolling window (#297); later posts go through the
# watcher as if the setting were off, so a burst of posts cannot spend the
# budget on wakes. Counted in this process: a restart starts it afresh.
NEW_POST_WAKES_PER_WINDOW = 10
NEW_POST_WAKE_WINDOW_SECONDS = 3600
AGENT_MODEL_ENV_VAR = "PROACTIVE_AGENT_MODEL"
WATCHER_MODEL_ENV_VAR = "PROACTIVE_WATCHER_MODEL"
SKIM_MODEL_ENV_VAR = "PROACTIVE_SKIM_MODEL"
# Match the shared ConfigMap. build_agent_model routes Claude Opus 5.6
# directly to Anthropic.
DEFAULT_AGENT_MODEL = "claude-opus-5-6"
DEFAULT_WATCHER_MODEL = "typesafe:jev-1.16.0"
# The agent's skim tool still needs a separate text model.
DEFAULT_SKIM_MODEL = "claude-haiku-5-5"
HISTORY_FETCH_LIMIT = 60
# Cap on one compaction-summarize LLM call; past it the wake falls back to
# the agent model, then to truncation. A hung summarize blocks the guild's
# whole consumer loop, so this must be finite.
COMPACTION_TIMEOUT_SECONDS = 120
SETTINGS_RETRY_BACKOFF_SECONDS = 5
EXECUTION_MODE_ENV_VAR = "PROACTIVE_AGENT_EXECUTION_MODE"
EXTERNAL_GUILDS_ENV_VAR = "PROACTIVE_AGENT_EXTERNAL_GUILD_IDS"
SHADOW_GUILDS_ENV_VAR = "PROACTIVE_AGENT_SHADOW_GUILD_IDS"
EMBEDDED_GUILDS_ENV_VAR = "PROACTIVE_AGENT_EMBEDDED_GUILD_IDS"
# On: watcher summaries name every message they were written from on the
# wire, so the agent worker can check them against members' privacy choices.
# Off by default until every worker accepts the field.
SEND_SOURCE_MESSAGE_IDS_ENV_VAR = "PROACTIVE_SEND_SOURCE_MESSAGE_IDS"
EMBEDDED_EXECUTION_MODE = "embedded"
SHADOW_EXECUTION_MODE = "shadow"
EXTERNAL_EXECUTION_MODE = "external"
EXECUTION_MODES = {
    EMBEDDED_EXECUTION_MODE,
    SHADOW_EXECUTION_MODE,
    EXTERNAL_EXECUTION_MODE,
}
CONTROL_STREAM_KEY = "proactive:v1:control"
CONTROL_GROUP = "proactive-bot-v1"
CONTROL_PROCESSED_PREFIX = "proactive:v1:control-processed"
CONTROL_STREAMS = (CONTROL_STREAM_KEY, CHANNEL_ENABLED_STREAM)
# Kept set by every proactive-agent worker that runs a whole forum's posts
# as channels (#248). An external guild's forum posts go to the worker only
# while it is set: an older worker would take the forum for a channel.
FORUM_POSTS_CAPABILITY_KEY = "proactive:v1:capability:forum-posts"
FORUM_POSTS_CAPABILITY_CACHE_SECONDS = 30.0
# Kept set by every worker that also runs the threads of an ordinary text or
# announcement channel as channels of their own (#529). A worker with only
# the forum key would take such a thread for a channel it does not watch and
# drop it, so an external guild's text-channel threads stay off until it is set.
CHANNEL_THREADS_CAPABILITY_KEY = "proactive:v1:capability:channel-threads"
# Channels whose publication route (#248) is remembered; well beyond the
# channels one bot sees active between two of a channel's notifications.
ROUTE_CACHE_MAX_ENTRIES = 10_000


class ChannelTypeUnknownError(RuntimeError):
    """Discord could not say whether a channel is a forum; try again later."""


def _guild_id_set(raw: str) -> set[str]:
    return {value.strip() for value in raw.split(",") if value.strip()}


def _env_flag(name: str) -> bool:
    """True when the environment variable ``name`` is set to an "on" value."""
    return os.getenv(name, "").strip().lower() in {"1", "true", "on", "yes"}


def compute_fire_delay(
    first_at: float,
    last_at: float,
    now: float,
    *,
    quiet_seconds: float = QUIET_SECONDS,
    max_wait_seconds: float = MAX_WAIT_SECONDS,
) -> float:
    """Seconds until the current burst should fire, measured from ``now``."""
    fire_at = min(last_at + quiet_seconds, first_at + max_wait_seconds)
    return max(0.0, fire_at - now)


def producer_fire_delay(
    state: ChannelProducerState, now: float, *, jev: bool
) -> float:
    if jev:
        if len(state.buffer) >= JEV_BATCH_SIZE:
            return 0.0
        return compute_fire_delay(
            state.first_at,
            state.last_at,
            now,
            quiet_seconds=JEV_QUIET_SECONDS,
            max_wait_seconds=JEV_MAX_WAIT_SECONDS,
        )
    return compute_fire_delay(state.first_at, state.last_at, now)


def has_moderator_permissions(permissions: hikari.Permissions) -> bool:
    """True for Manage Messages (or Administrator, which implies it).

    Deliberately looser than the Administrator gate the other admin commands
    use: a moderator who can police a channel must be able to switch the
    proactive bot off there without holding full admin.
    """
    return bool(permissions & hikari.Permissions.MANAGE_MESSAGES) or is_admin(
        permissions
    )


async def deny_without_moderator_permissions(ctx, denial_message: str) -> bool:
    """Gate a command on moderator permissions; respond ephemerally on deny."""
    if not isinstance(ctx.member, hikari.InteractionMember):
        await ctx.respond(
            "This command only works in a server.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return True
    if not has_moderator_permissions(lightbulb.utils.permissions_for(ctx.member)):
        await ctx.respond(denial_message, flags=hikari.MessageFlag.EPHEMERAL)
        return True
    return False


def event_engages_bot(message, bot_user_id: str) -> bool:
    """True when the message @mentions the bot or replies to a bot message."""
    mention_ids = getattr(message, "user_mentions_ids", None) or ()
    identities = identities_for(bot_user_id)
    if identities.mention_counts(
        mention_ids, getattr(message, "id", None), getattr(message, "content", None)
    ):
        return True
    referenced = getattr(message, "referenced_message", None)
    author = getattr(referenced, "author", None) if referenced else None
    return author is not None and identities.reply_counts(
        author.id, getattr(referenced, "id", None)
    )


async def dispatch_response(
    bot,
    *,
    channel_id: int,
    content: str,
    reply_to_id: str | None,
    guild_id: str | None = None,
) -> int:
    """Send one agent response, honoring Discord's length cap.

    Mirrors the chat engine: up to SUMMARIZE_THRESHOLD the text goes out as
    at most two messages split at a newline; beyond that (the send tools
    normally refuse first) the shared summarizer condenses it rather than
    letting the tail be dropped. The reply anchor rides the first message
    only. Returns how many messages were actually sent.
    """
    if len(content) > SUMMARIZE_THRESHOLD:
        # The summarizer's spend is the bot's, attributed to where it posts.
        fit = await fit_writer_message(
            content, usage_fields={"guild_id": guild_id, "channel_id": channel_id}
        )
        logger.info(
            "proactive overlong reply (%d chars) fitted via %s to %d chars",
            len(content),
            fit.method,
            len(fit.text),
        )
        content = fit.text
    parts = split_for_discord(content)
    reply_target = int(reply_to_id) if reply_to_id and reply_to_id.isdigit() else None
    sent = 0
    for index, part in enumerate(parts):
        kwargs = {}
        if index == 0 and reply_target is not None:
            kwargs["reply"] = reply_target
        part = await bot_channel_mentions(part, bot, guild_id)
        try:
            await chat_rest(bot, channel_id, "reply").create_message(
                channel_id, part, **kwargs
            )
        except Exception:  # noqa: BLE001 — one failed part must not kill the wake
            log_exception(logger, "proactive send failed")
            break
        sent += 1
    return sent


def render_memory_block(
    *, long_term_memory, long_term_updated_at, notes, behavior=None, personality=None, facts=None
) -> str:
    """The memory bundle as one brief-ready block; empty when nothing is known.

    The dream's four durable blocks each carry a label saying what they are
    for, most stable first, before today's notes.
    """
    sections = []
    if personality:
        sections.append(
            "PERSONALITY (who you are here and how you want people to feel "
            f"about you; let it set your tone):\n{personality}"
        )
    if behavior:
        sections.append(
            "BEHAVIOR (what you've learned about how to act here; follow it "
            f"unless it clashes with your instructions):\n{behavior}"
        )
    if facts:
        sections.append(
            "FACTS (what is true about you, your setup and this server, "
            f"including what the owner or an admin decided; unless it clashes with your instructions):\n{facts}"
        )
    if long_term_memory:
        stamp = (
            f" (dreamed {long_term_updated_at:%Y-%m-%d})"
            if long_term_updated_at
            else ""
        )
        sections.append(
            f"GUILD MEMORY{stamp} (what you know about this place and its "
            f"people):\n{long_term_memory}"
        )
    if notes:
        note_lines = "\n".join(
            f"- [{note.channel_name or note.channel_id or 'somewhere'}] {note.text}"
            for note in notes
        )
        sections.append(f"NOTES YOU KEPT TODAY:\n{note_lines}")
    if not sections:
        return ""
    return "YOUR MEMORY (refreshed at most hourly):\n" + "\n\n".join(sections)


async def load_memory_block(run: ProactiveRuntime, guild_id: str) -> str:
    """Read guild memory only; per-channel reads do not scale with a guild."""
    long_term = None
    long_term_at = None
    behavior = None
    personality = None
    facts = None
    kept_notes = ()
    guild_service = run.bot.d.get("guild_chat_memory_service")
    if guild_service is not None:
        try:
            snapshot = await guild_service.load_snapshot(guild_id)
            long_term = snapshot.long_term_memory
            long_term_at = snapshot.updated_at
            behavior = snapshot.behavior
            personality = snapshot.personality
            facts = snapshot.facts
            kept_notes = snapshot.notes
        except Exception:  # noqa: BLE001 — memory is best-effort context
            log_exception(logger, "proactive guild memory read failed", level=logging.WARNING)
    return render_memory_block(
        long_term_memory=long_term,
        long_term_updated_at=long_term_at,
        notes=kept_notes,
        behavior=behavior,
        personality=personality,
        facts=facts,
    )


def channel_message_from_hikari(
    message,
    bot_user_id: str | None = None,
    known_author_ids: dict[int, int] | None = None,
) -> ChannelMessage:
    """Convert a hikari message (or a test stub) to the shared shape.

    The only door from Discord into the proactive pipeline, so the blocked-
    users list applies here: a blocked author's message becomes a placeholder
    with no id, author, text, reply, mentions or attachments; a reply to one
    loses its reply marker, and ``<@id>`` mentions of an opted-out member in
    anyone's text are redacted.

    A message that mentions the bot or replies to it (``bot_user_id``) is
    marked addressed, which is all a "replies and mentions only" member's
    message needs; the message it replies to is judged on its own. Without
    ``bot_user_id`` nothing counts as addressed. ``known_author_ids`` maps
    message ids to author ids fetched alongside, for a reply whose replied-to
    message Discord left out.
    """
    author = message.author
    blocked = get_blocked_users()
    addressed = addressed_to_bot(message, bot_user_id, known_author_ids)
    if blocked.is_blocked(author.id, message.id, directed=addressed):
        return blocked_channel_message(message.created_at)
    member = getattr(message, "member", None)
    nickname = getattr(member, "nickname", None) if member else None
    role_names: tuple[str, ...] = ()
    get_roles = getattr(member, "get_roles", None) if member else None
    if callable(get_roles):
        try:
            role_names = tuple(role.name for role in get_roles())
        except Exception:  # noqa: BLE001 — roles are metadata, never load-bearing
            role_names = ()
    display = nickname or getattr(author, "global_name", None) or author.username
    referenced = getattr(message, "referenced_message", None)
    referenced_author = getattr(referenced, "author", None) if referenced else None
    referenced_hidden = referenced_author is not None and blocked.is_blocked(
        referenced_author.id,
        referenced.id,
        directed=addressed_to_bot(referenced, bot_user_id, known_author_ids),
    )
    reply_to_id = str(referenced.id) if referenced and not referenced_hidden else None
    # Mentioning a member names the person: only a full opt-out hides that.
    mention_ids = tuple(
        str(mention_id)
        for mention_id in (getattr(message, "user_mentions_ids", None) or ())
        if not blocked.is_opted_out(mention_id)
    )
    try:
        message_type = int(message.type)
    except (TypeError, ValueError):
        message_type = 0
    attachments = tuple(getattr(message, "attachments", ()) or ())
    return ChannelMessage(
        id=str(message.id),
        timestamp=message.created_at,
        author_id=str(author.id),
        author_name=author.username,
        author_display=display,
        is_bot=bool(author.is_bot),
        content=redact_blocked_mentions(message.content or "", blocked),
        reply_to_id=reply_to_id,
        reply_to_author_id=(
            str(referenced_author.id)
            if reply_to_id is not None and referenced_author is not None
            else None
        ),
        replies_to_blocked=referenced_hidden,
        mention_user_ids=mention_ids,
        mention_everyone=bool(getattr(message, "mentions_everyone", False)),
        attachment_count=len(attachments),
        sticker_count=len(getattr(message, "stickers", ()) or ()),
        message_type=message_type,
        roles=role_names,
        attachments=tuple(
            ChannelAttachment(
                filename=getattr(attachment, "filename", "") or "",
                url=attachment.url,
                content_type=getattr(attachment, "media_type", None) or "",
                size=getattr(attachment, "size", 0) or 0,
            )
            for attachment in attachments
            if isinstance(getattr(attachment, "url", None), str)
        ),
        addressed_to_bot=addressed,
    )


def recheck_against_blocked_list(
    messages: list[ChannelMessage], blocked
) -> list[ChannelMessage]:
    """Drop messages whose author is blocked now and redact mentions of
    members who opted out after conversion. A message addressed to the bot
    keeps its place for a "replies and mentions only" author."""
    rechecked: list[ChannelMessage] = []
    for message in messages:
        if message.blocked or blocked.is_blocked(
            message.author_id, message.id, directed=message.addressed_to_bot
        ):
            continue
        content = redact_blocked_mentions(message.content, blocked)
        mentions = tuple(
            user_id for user_id in message.mention_user_ids
            if not blocked.is_opted_out(user_id)
        )
        reply_to_id = message.reply_to_id
        if message.reply_to_author_id and blocked.is_blocked(
            message.reply_to_author_id, message.reply_to_id
        ):
            reply_to_id = None
        if (
            content != message.content
            or mentions != message.mention_user_ids
            or reply_to_id != message.reply_to_id
        ):
            message = dataclasses.replace(
                message,
                content=content,
                mention_user_ids=mentions,
                reply_to_id=reply_to_id,
                reply_to_author_id=(
                    message.reply_to_author_id if reply_to_id else None
                ),
            )
        rechecked.append(message)
    return rechecked


@dataclass
class ChannelProducerState:
    """Per-channel watcher buffer and review cursor."""

    guild_id: str
    channel_id: str
    buffer: list[ChannelMessage] = field(default_factory=list)
    buffer_arrivals: list[float] = field(default_factory=list)
    first_at: float = 0.0
    last_at: float = 0.0
    timer: asyncio.Task | None = None
    producer_tasks: set[asyncio.Task] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    processing_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_wake_at: float = 0.0
    # Monotonic deadline of the active-ingest window; 0 means passive.
    active_until: float = 0.0
    # Whether the stored active window was already restored after a restart.
    active_window_restored: bool = False
    last_reviewed_message_id: str | None = None
    pending_directed_ids: set[str] = field(default_factory=set)
    # New posts already sent to the agent without the watcher (#297).
    pending_new_post_ids: set[str] = field(default_factory=set)


@dataclass
class GuildAgentState:
    """One notification consumer and persistent agent per guild."""

    guild_id: str
    queue: NotificationQueue = field(default_factory=NotificationQueue)
    consumer_task: asyncio.Task | None = None
    agent_runner: KimiAgentRunner | None = None
    history_loaded: bool = False
    memory_refreshed_at: float = 0.0
    pending_passive_wake: bool = False
    # Held for a whole wake; a privacy purge takes it to rewrite the history
    # and watch instructions without a wake writing stale copies back.
    wake_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _channel_name_for_id(bot, channel_id: str) -> str:
    """How the agent sees a channel among its channels: a channel's own
    name; a thread (a forum's posts among them) by its parent, never its
    title (``forum_posts.thread_label``); the id when the cache has
    neither."""
    channel = bot.cache.get_guild_channel(int(channel_id))
    if channel is not None:
        return getattr(channel, "name", None) or channel_id
    return cached_thread_label(bot, channel_id) or channel_id


async def _effective_settings(
    run: ProactiveRuntime, service, guild_id: str, channel_id: str
) -> EffectiveSettings:
    """The channel's settings, or its parent's for a thread with no row
    (a forum's post, #248; a text channel's thread, #529).

    An external guild's thread is held off while no worker says it runs
    threads of that kind, so an older worker never gets one.
    """
    effective = await effective_settings(
        service, forum_parents(run.bot), str(guild_id), str(channel_id)
    )
    # Only positive evidence decides a route: the parent it inherits, or a
    # row of its own. No row and no parent named (Discord could not say, or
    # not a thread) leaves any decision already made standing.
    own_row = getattr(effective.settings, "exists", True)
    if effective.parent_id is not None or own_row:
        run.remember_route(str(channel_id), effective.parent_id)
    if (
        effective.parent_id is None
        or not effective.enabled
        or await run.threads_supported(
            str(guild_id), parent_is_forum=effective.parent_is_forum
        )
    ):
        return effective
    return EffectiveSettings(
        dataclasses.replace(effective.settings, enabled=False),
        parent_id=effective.parent_id,
        parent_is_forum=effective.parent_is_forum,
        held=True,
    )


async def _row_is_forum(run: ProactiveRuntime, row) -> bool | None:
    """Whether an enabled row is a whole forum's: its stored mark, else
    Discord's word; None when Discord could not say."""
    if getattr(row, "is_forum", False):
        return True
    return await forum_parents(run.bot).is_forum(str(row.channel_id))


def _notification_channel_name(bot, channel_id: str) -> str:
    """The name a notification's header gives its channel: a channel's own
    name; "" for a thread (a forum's posts among them) or a channel not in
    the cache, so the header names it by id. A thread's title is its
    author's words, and a saved notification would carry it on after the
    author opts out, under the ledger of the message it reports."""
    channel = bot.cache.get_guild_channel(int(channel_id))
    return getattr(channel, "name", None) or ""


class ProactiveRuntime:
    """Shared models, per-channel producers, and per-guild agents."""

    def __init__(
        self,
        bot: lightbulb.BotApp,
        *,
        start_consumers: bool = True,
        execution_mode: str | None = None,
    ):
        self.bot = bot
        self.execution_mode = execution_mode or os.getenv(
            EXECUTION_MODE_ENV_VAR, EMBEDDED_EXECUTION_MODE
        )
        if self.execution_mode not in EXECUTION_MODES:
            raise ValueError(
                f"{EXECUTION_MODE_ENV_VAR} must be one of "
                f"{', '.join(sorted(EXECUTION_MODES))}"
            )
        self.channel_states: dict[int, ChannelProducerState] = {}
        self.guild_states: dict[int, GuildAgentState] = {}
        self._watcher: WatcherRunner | JevWatcherRunner | None = None
        self._skim: SkimRunner | None = None
        self._agent_model_id: str | None = None
        self._history_store: ProactiveHistoryStore | None = None
        self._redis_notification_queue: RedisNotificationQueue | None = None
        self.passive_task: asyncio.Task | None = None
        self.recovery_task: asyncio.Task | None = None
        self.control_task: asyncio.Task | None = None
        self.idle_compaction_task: asyncio.Task | None = None
        self.external_guild_ids = _guild_id_set(os.getenv(EXTERNAL_GUILDS_ENV_VAR, ""))
        self.shadow_guild_ids = _guild_id_set(os.getenv(SHADOW_GUILDS_ENV_VAR, ""))
        self.embedded_guild_ids = _guild_id_set(os.getenv(EMBEDDED_GUILDS_ENV_VAR, ""))
        self.send_source_message_ids = _env_flag(SEND_SOURCE_MESSAGE_IDS_ENV_VAR)
        selections = (
            self.external_guild_ids,
            self.shadow_guild_ids,
            self.embedded_guild_ids,
        )
        if any(
            left & right
            for i, left in enumerate(selections)
            for right in selections[i + 1 :]
        ):
            raise ValueError("proactive per-guild execution lists must not overlap")
        self.start_consumers = start_consumers
        # Capability key -> (checked at, whether a worker said it runs forum
        # posts / the threads of text channels)
        self._capabilities: dict[str, tuple[float, bool]] = {}
        # Forum id -> when its recent new posts went straight to the agent
        # (monotonic), and the forums whose cap was logged since (#297).
        self.new_post_wakes: dict[str, deque[float]] = {}
        self.new_post_cap_logged: set[str] = set()
        # Channel id -> the parent whose settings it last ran on (None: its
        # own row). Publication routes by it, so it never looks the parent
        # up again (#248).
        self._routes: OrderedDict[str, str | None] = OrderedDict()

    def remember_route(self, channel_id: str, parent_id: str | None) -> None:
        self._routes[channel_id] = parent_id
        self._routes.move_to_end(channel_id)
        while len(self._routes) > ROUTE_CACHE_MAX_ENTRIES:
            self._routes.popitem(last=False)

    def execution_mode_for(self, guild_id: str) -> str:
        """Resolve ownership per guild so rollout can be canaried safely."""
        if guild_id in self.embedded_guild_ids:
            return EMBEDDED_EXECUTION_MODE
        if guild_id in self.external_guild_ids:
            return EXTERNAL_EXECUTION_MODE
        if guild_id in self.shadow_guild_ids:
            return SHADOW_EXECUTION_MODE
        return self.execution_mode

    async def threads_supported(self, guild_id: str, *, parent_is_forum: bool) -> bool:
        """Whether the consumer that runs this guild runs the threads of a
        forum (its posts) or of a text channel (#529)."""
        return await self._capability(
            guild_id,
            FORUM_POSTS_CAPABILITY_KEY
            if parent_is_forum
            else CHANNEL_THREADS_CAPABILITY_KEY,
        )

    async def forum_posts_supported(self, guild_id: str) -> bool:
        """Whether the consumer that runs this guild runs forum posts."""
        return await self.threads_supported(guild_id, parent_is_forum=True)

    async def _capability(self, guild_id: str, key: str) -> bool:
        """This process runs everything, for the guilds it runs. An external
        guild's worker does while it keeps ``key`` set; a Redis that cannot
        be read counts as no."""
        if self.execution_mode_for(guild_id) != EXTERNAL_EXECUTION_MODE:
            return True
        now = time.monotonic()
        cached = self._capabilities.get(key)
        if cached is not None and now - cached[0] < FORUM_POSTS_CAPABILITY_CACHE_SECONDS:
            return cached[1]
        redis_client = self.bot.d.get("chat_memory_redis")
        supported = False
        if redis_client is not None:
            try:
                supported = bool(
                    await asyncio.wait_for(redis_client.exists(key), 2.0)
                )
            except Exception:  # noqa: BLE001 — unknown counts as no
                log_exception(
                    logger,
                    "proactive capability check failed key=%s",
                    key,
                    level=logging.WARNING,
                )
        self._capabilities[key] = (now, supported)
        return supported

    # -- lazy model construction (env keys are only needed on first wake) --

    @property
    def watcher_model_id(self) -> str:
        return os.getenv(WATCHER_MODEL_ENV_VAR, DEFAULT_WATCHER_MODEL)

    @property
    def uses_jev_batching(self) -> bool:
        return self.watcher_model_id.startswith("typesafe:jev")

    @property
    def agent_model_id(self) -> str:
        if self._agent_model_id is None:
            self._agent_model_id = resolve_agent_model_id(
                os.getenv(AGENT_MODEL_ENV_VAR, DEFAULT_AGENT_MODEL)
            )
        return self._agent_model_id

    @property
    def skim_model_id(self) -> str:
        return os.getenv(SKIM_MODEL_ENV_VAR, DEFAULT_SKIM_MODEL)

    def watcher(self) -> WatcherRunner | JevWatcherRunner:
        if self._watcher is None:
            self._watcher = build_watcher_runner(
                self.watcher_model_id,
                # Match the evaluated Jev setting: valid low-confidence
                # judgments are used instead of forcing an abstention.
                minimum_confidence=0.0,
            )
        return self._watcher

    def skim(self) -> SkimRunner:
        if self._skim is None:
            self._skim = SkimRunner(build_twopass_model(self.skim_model_id))
        return self._skim

    def settings_service(self) -> ProactiveSettingsService | None:
        return self.bot.d.get("proactive_settings_service")

    def history_store(self) -> ProactiveHistoryStore | None:
        if self._history_store is None:
            redis_client = self.bot.d.get("chat_memory_redis")
            if redis_client is None:
                return None
            self._history_store = ProactiveHistoryStore(redis_client)
        return self._history_store

    def redis_notification_queue(self) -> RedisNotificationQueue | None:
        if self._redis_notification_queue is None:
            redis_client = self.bot.d.get("chat_memory_redis")
            if redis_client is None:
                return None
            self._redis_notification_queue = RedisNotificationQueue(redis_client)
        return self._redis_notification_queue

    async def sync_execution_ownership(self) -> None:
        """Publish the authoritative owner for every connected/canary guild."""
        redis_queue = self.redis_notification_queue()
        guild_ids = {
            *(str(guild_id) for guild_id in self.bot.cache.get_guilds_view()),
            *self.external_guild_ids,
            *self.shadow_guild_ids,
            *self.embedded_guild_ids,
        }
        if redis_queue is None:
            external = [
                guild_id
                for guild_id in guild_ids
                if self.execution_mode_for(guild_id) == EXTERNAL_EXECUTION_MODE
            ]
            if external:
                raise RuntimeError(
                    "proactive external notification queue is unavailable"
                )
            return
        for guild_id in guild_ids:
            await redis_queue.set_execution_owner(
                guild_id, self.execution_mode_for(guild_id)
            )

    async def enqueue_notification(
        self,
        guild_id: str,
        notification: Notification,
        *,
        passive: bool = False,
        watcher_usage: dict[str, dict] | None = None,
        notification_id: UUID | None = None,
    ) -> None:
        """Route one notification to the embedded and/or extracted consumer.

        ``notification_id`` names the notification on the wire, so the
        watcher's ledger row can carry the id the agent's wake is named by.

        ``shadow`` deliberately publishes both copies while only the embedded
        consumer owns side effects. ``external`` publishes only Redis and never
        starts an in-process guild consumer.
        """
        destination = self.execution_mode_for(guild_id)
        redis_queue = self.redis_notification_queue()
        if redis_queue is not None:
            await redis_queue.set_execution_owner(guild_id, destination)
        if destination != EXTERNAL_EXECUTION_MODE:
            self.guild_state_for(int(guild_id)).queue.push(notification)
        if destination == EMBEDDED_EXECUTION_MODE:
            return

        if redis_queue is None:
            message = "proactive external notification queue is unavailable"
            if destination == EXTERNAL_EXECUTION_MODE:
                raise RuntimeError(message)
            logger.warning(message)
            return
        envelope = NotificationEnvelope.from_notification(
            notification,
            guild_id=guild_id,
            passive=passive,
            watcher_usage=watcher_usage,
            notification_id=notification_id,
            send_source_message_ids=self.send_source_message_ids,
        )
        if destination == SHADOW_EXECUTION_MODE:
            await redis_queue.publish_shadow(envelope)
            return
        await redis_queue.publish(
            envelope,
            forum_post=await self._inherits_from_parent(
                guild_id, notification.channel_id
            ),
        )

    async def _inherits_from_parent(self, guild_id: str, channel_id: str) -> bool:
        """Whether a notification is a thread's running on its parent's
        settings (#248, #529): those go where only a worker that runs
        threads reads. Anything with its own row goes where it always has.

        The decision made when the channel was admitted stands. Without one
        (a restart since, say), its own row is read first; then a post with
        none whose parent Discord cannot name is taken as inherited, since
        nothing else could have switched it on, and the forum keys are the
        ones an older worker cannot take it from.
        """
        channel_id = str(channel_id or "")
        if not channel_id:
            return False
        if channel_id in self._routes:
            return self._routes[channel_id] is not None
        service = self.settings_service()
        if service is not None:
            try:
                own = await service.get_settings(str(guild_id), channel_id)
            except Exception:  # noqa: BLE001 — unknown: decided by its parent
                log_exception(
                    logger,
                    "proactive routing settings lookup failed channel=%s",
                    channel_id,
                    level=logging.WARNING,
                )
            else:
                if own.enabled or getattr(own, "exists", True):
                    return False
        try:
            parent = await forum_parents(self.bot).parent_for(
                channel_id, strict=True
            )
        except Exception:  # noqa: BLE001 — unknown parent: kept from older workers
            log_exception(
                logger,
                "proactive routing parent lookup failed channel=%s",
                channel_id,
                level=logging.WARNING,
            )
            return True
        return parent is not None

    def state_for(self, guild_id: int, channel_id: int) -> ChannelProducerState:
        state = self.channel_states.get(channel_id)
        if state is None:
            state = ChannelProducerState(
                guild_id=str(guild_id), channel_id=str(channel_id)
            )
            self.channel_states[channel_id] = state
        return state

    def guild_state_for(self, guild_id: int) -> GuildAgentState:
        state = self.guild_states.get(guild_id)
        if state is None:
            state = GuildAgentState(guild_id=str(guild_id))
            self.guild_states[guild_id] = state
            if (
                self.start_consumers
                and self.execution_mode_for(str(guild_id)) != EXTERNAL_EXECUTION_MODE
            ):
                state.consumer_task = asyncio.create_task(_consumer_loop(state))
        return state

    async def compaction_summarize(self, messages) -> str:
        """The agent writes its own carry-forward memory: the folded
        transcript rides as message history and the agent's own model
        decides what its future self needs to keep. Every attempt is
        bounded — an unbounded ~100k-token summarize once stalled the whole
        consumer loop (2026-09-01) — and failure degrades to a watcher-model
        skim, then truncation, so neither a wake nor the idle sweep can
        block on summarization. What each model spent is added, by model, to
        the caller's ``_compaction_spent`` for its usage report. An attempt
        that fails or times out after the provider answered (a thinking-only
        reply cut off at its output limit) was billed all the same: a meter
        on its model keeps what it got."""
        spent = _compaction_spent.get()

        def bill(model_id: str | None, usage: dict) -> None:
            if spent is not None and usage:
                merge_usage(spent, model_id, usage)

        def bill_failed(model_id: str | None, meter: UsageMeter) -> None:
            if meter:
                bill(model_id, meter_usage_dict(meter))

        agent_meter = UsageMeter()
        try:
            try:
                summary, usage = await asyncio.wait_for(
                    self_compaction_summary(
                        agent_meter.wrap(
                            build_twopass_model(self.agent_model_id),
                            model_name=self.agent_model_id,
                        ),
                        messages,
                    ),
                    timeout=COMPACTION_TIMEOUT_SECONDS,
                )
            except BaseException:
                bill_failed(self.agent_model_id, agent_meter)
                raise
            bill(self.agent_model_id, usage)
            logger.info("proactive self-compaction: %s", _usage_totals(usage))
            return summary
        except Exception:  # noqa: BLE001 — fall back, never hang a wake
            log_exception(
                logger,
                "self-compaction failed; falling back to a watcher-model skim"
            )
        skim_model_id = self.skim_model_id or self.watcher_model_id
        skim_meter = UsageMeter()
        try:
            dumped = ModelMessagesTypeAdapter.dump_json(messages).decode()
            try:
                summary, usage = await asyncio.wait_for(
                    self.skim().skim(dumped, meter=skim_meter),
                    timeout=COMPACTION_TIMEOUT_SECONDS,
                )
            except BaseException:
                bill_failed(skim_model_id, skim_meter)
                raise
            bill(skim_model_id, usage)
            logger.info(
                "proactive history compaction (skim fallback): %s",
                _usage_totals(usage),
            )
            return summary
        except Exception:  # noqa: BLE001 — truncation beats a hung agent
            log_exception(
                logger,
                "compaction summarize failed on both models; "
                "compacting by truncation"
            )
            return (
                "[Earlier history could not be summarized this wake "
                "and was dropped; only recent messages follow.]"
            )

    def agent_runner_for(self, state: GuildAgentState) -> KimiAgentRunner:
        if state.agent_runner is None:
            guild = self.bot.cache.get_guild(int(state.guild_id))
            me = self.bot.get_me()

            async def persist_compacted(history) -> None:
                # Only over a history this wake loaded: an unreadable key is
                # never written over (see _consume_guild_once).
                store = self.history_store()
                if store is None or not state.history_loaded:
                    return
                try:
                    await store.write_guild(
                        int(state.guild_id), history, freshly_compacted=True
                    )
                except Exception:  # noqa: BLE001 — persistence is best-effort
                    log_exception(
                        logger, "failed to persist compacted proactive history"
                    )

            runner = KimiAgentRunner(
                agent=build_proactive_agent(
                    build_twopass_model(self.agent_model_id),
                    system_prompt=build_guild_agent_system_prompt(
                        bot_display_name=me.username if me else "smarter-bot",
                        bot_user_id=str(me.id) if me else "",
                        guild_name=(getattr(guild, "name", None) or state.guild_id),
                    ),
                ),
                summarize=self.compaction_summarize,
                on_compacted=persist_compacted,
                model_id=self.agent_model_id,
            )
            async def summarize(messages) -> str:
                # A wake's compaction is billed with the wake that ran it.
                token = _compaction_spent.set(runner.unreported_usage)
                try:
                    return await self.compaction_summarize(messages)
                finally:
                    _compaction_spent.reset(token)

            runner.summarize = summarize
            state.agent_runner = runner
        return state.agent_runner


runtime: ProactiveRuntime | None = None


def _runtime() -> ProactiveRuntime:
    if runtime is None:
        raise RuntimeError("proactive plugin not loaded")
    return runtime


async def _fetch_history(
    bot, channel_id: int, exclude_ids: set[str], *, before_id: str | None = None
) -> list[ChannelMessage]:
    fetched: list[ChannelMessage] = []
    if before_id is not None and before_id.isdigit():
        stream = bot.rest.fetch_messages(channel_id, before=int(before_id))
    else:
        stream = bot.rest.fetch_messages(channel_id)
    raw = [message async for message in stream.limit(HISTORY_FETCH_LIMIT)]
    bot_user_id = _bot_user_id(bot)
    known_author_ids = _author_ids(raw)
    for message in raw:
        converted = channel_message_from_hikari(message, bot_user_id, known_author_ids)
        if converted.id not in exclude_ids:
            fetched.append(converted)
    fetched.reverse()
    return fetched


async def _fetch_current_message(
    bot, bot_user_id: str, channel_id: str, message_id: str
) -> ChannelMessage | None:
    """One message as Discord holds it now; None when Discord no longer has
    it or the bot may not read it (the caller withholds it). Raises
    ``DiscordUnavailable`` when Discord cannot be asked (the caller keeps
    the stored text for the strict read)."""
    try:
        message = await bot.rest.fetch_message(int(channel_id), int(message_id))
    except (hikari.NotFoundError, hikari.ForbiddenError) as error:
        logger.info(
            "proactive history recheck found no readable message channel=%s (%s)",
            channel_id,
            type(error).__name__,
        )
        return None
    except hikari.HikariError as error:
        raise DiscordUnavailable(type(error).__name__) from error
    return channel_message_from_hikari(message, bot_user_id)


@dataclass
class _GuildOnDiscord:
    """One guild as Discord holds it now, for one history recheck
    (``proactive.history_recheck.CurrentGuild``): a message is fetched only
    from a channel of this guild."""

    bot: hikari.GatewayBot
    bot_user_id: str
    guild_id: str
    in_guild_by_channel: dict[str, bool] = field(default_factory=dict)

    async def message(self, channel_id: str, message_id: str) -> ChannelMessage | None:
        if not await self._in_guild(channel_id):
            return None
        return await _fetch_current_message(
            self.bot, self.bot_user_id, channel_id, message_id
        )

    async def channel_ids_by_name(self) -> dict[str, tuple[str, ...]]:
        channels = list(
            self.bot.cache.get_guild_channels_view_for_guild(int(self.guild_id)).values()
        )
        if not channels:
            try:
                channels = await self.bot.rest.fetch_guild_channels(int(self.guild_id))
            except hikari.HikariError as error:
                raise DiscordUnavailable(type(error).__name__) from error
        ids_by_name: dict[str, list[str]] = {}
        for channel in channels:
            if channel.type != hikari.ChannelType.GUILD_CATEGORY:
                ids_by_name.setdefault(channel.name, []).append(str(channel.id))
        return {name: tuple(ids) for name, ids in ids_by_name.items()}

    async def _in_guild(self, channel_id: str) -> bool:
        if channel_id not in self.in_guild_by_channel:
            channel = await self._channel(channel_id)
            self.in_guild_by_channel[channel_id] = channel is not None and str(
                getattr(channel, "guild_id", "")
            ) == self.guild_id
        return self.in_guild_by_channel[channel_id]

    async def _channel(self, channel_id: str):
        """The channel or thread; None when Discord no longer has it or the
        bot may not see it."""
        cached = self.bot.cache.get_guild_channel(
            int(channel_id)
        ) or self.bot.cache.get_thread(int(channel_id))
        if cached is not None:
            return cached
        try:
            return await self.bot.rest.fetch_channel(int(channel_id))
        except (hikari.NotFoundError, hikari.ForbiddenError):
            return None
        except hikari.HikariError as error:
            raise DiscordUnavailable(type(error).__name__) from error


def _history_with_current_channel_labels(
    bot, history: list[ModelMessage]
) -> list[ModelMessage]:
    """``history`` with each saved watch heading and channel list naming
    its channel as the bot does now (``proactive.channel_labels``): a label
    saved with a thread's title loses it, whoever owns it and whatever they
    chose."""
    labels = {
        channel_id: _channel_name_for_id(bot, channel_id)
        for channel_id in saved_channel_ids(history)
    }
    return with_current_channel_labels(history, labels)


async def _history_read_now(
    bot, guild_id: str, history: list[ModelMessage]
) -> list[ModelMessage]:
    """``history`` as a wake or an idle fold may read it: channel labels as
    the bot gives them now, then each part checked against the list held
    now (rebuilt from Discord first where it has no usable ledger)."""
    relabelled = _history_with_current_channel_labels(bot, history)
    rechecked = await _history_rechecked_through_discord(bot, guild_id, relabelled)
    return blank_proactive_messages(rechecked)


async def _history_rechecked_through_discord(
    bot, guild_id: str, history: list[ModelMessage]
) -> list[ModelMessage]:
    """``history`` (guild ``guild_id``'s) with each part stored without a
    usable ledger written again from Discord where Discord confirms it in a
    channel of that guild (``proactive.history_recheck``).

    Run before every check that could withhold such a part whole (a wake's
    load, an idle fold), whatever the list holds now: a member may narrow
    their choice before the next check, and a part withheld whole is gone
    once it is written back. Before Discord has sent the bot its own id no
    message can be confirmed as addressed to it, so nothing is rebuilt."""
    bot_user_id = _bot_user_id(bot)
    if bot_user_id is None:
        return history
    return await rechecked_through_discord(
        history,
        _GuildOnDiscord(bot, bot_user_id, str(guild_id)),
        bot_user_id=bot_user_id,
    )


def _bot_user_id(bot) -> str | None:
    """The bot's own user id, or None before Discord has sent it (then no
    message counts as addressed to the bot)."""
    me = bot.get_me()
    return str(me.id) if me else None


def _author_ids(messages) -> dict[int, int]:
    """Message id to author id for messages fetched together, so a reply
    whose replied-to message Discord left out can still be attributed."""
    return {
        int(message.id): int(message.author.id)
        for message in messages
        if getattr(message, "author", None) is not None
    }


def _message_is_after_cursor(message: ChannelMessage, cursor: str | None) -> bool:
    if cursor is None:
        return True
    if message.id.isdigit() and cursor.isdigit():
        return int(message.id) > int(cursor)
    return message.id != cursor


# Where ``ProactiveRuntime.compaction_summarize`` adds what it spent: the
# wake's runner, or the idle fold's report.
_compaction_spent: contextvars.ContextVar[dict[str, dict] | None] = (
    contextvars.ContextVar("proactive_compaction_spent", default=None)
)


def _usage_totals(usage: dict) -> dict:
    """A usage dict for the log: its totals, not every request's counts."""
    return {key: value for key, value in usage.items() if key != "requests"}


def _watcher_wake_report(
    producer_details: dict,
    *,
    messages: int,
    notification_ids: list[UUID],
) -> dict:
    """The watcher's decision for its ledger row (#528): ids, booleans and
    counts, never the reason or summary, which quote messages.

    ``wake_id`` is the id of the first notification the decision produced:
    the id the agent's wake is named by when this one leads the wake.
    ``notification_ids`` are all of them, which the agent's row also lists.
    """
    decision = producer_details.get("watcher") or {}
    classifier = decision.get("classifier") or {}
    judgments = classifier.get("judgments") or {}
    report: dict = {
        "decision": {
            "wake": bool(decision.get("wake")),
            "abstained": bool(classifier.get("abstained")),
            "deterministic": bool(decision.get("deterministic")),
            "messages": messages,
            "judgments": sorted(name for name, held in judgments.items() if held),
        },
        "notification_ids": [str(value) for value in notification_ids],
    }
    for key, value in (
        ("confidence", classifier.get("minimum_confidence")),
        ("failure", classifier.get("failure")),
        ("provider", classifier.get("provider")),
    ):
        if value is not None:
            report["decision"][key] = value
    if notification_ids:
        report["wake_id"] = str(notification_ids[0])
    return report


async def _record_usage(
    service,
    *,
    guild_id: str,
    channel_id: str,
    metered_at: datetime,
    passive: bool,
    responses: int,
    operation: str,
    usage_by_model: dict[str, dict] | None,
    wake_id: str | None = None,
    wake: dict | None = None,
) -> None:
    entries = [
        {
            "model_id": model_id,
            "operation": operation,
            "input_tokens": usage.get("input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0),
            "cache_read_tokens": usage.get("cache_read_tokens", 0),
            "cache_write_tokens": usage.get("cache_write_tokens", 0),
            # Each request's own counts, so the ledger prices each on its
            # own (a long-context tier is decided per request).
            **(
                {"requests": usage["requests"]}
                if usage.get("requests") is not None
                else {}
            ),
        }
        for model_id, usage in (usage_by_model or {}).items()
    ]
    if not entries:
        return
    try:
        await service.record_wake_usage(
            guild_id,
            channel_id,
            wake_id=wake_id or uuid4().hex,
            metered_at=metered_at,
            passive=passive,
            responses=responses,
            entries=entries,
            # Rows that have no decision to record send nothing extra.
            **({"wake": wake} if wake is not None else {}),
        )
    except Exception:  # noqa: BLE001 — the ledger must not stop either loop
        log_exception(logger, "failed to persist proactive usage")


async def _run_producer(state: ChannelProducerState, *, passive: bool = False) -> None:
    """Serialize reviews so a later Jev batch cannot advance the cursor first."""
    async with state.processing_lock:
        try:
            await _run_producer_once(state, passive=passive)
        finally:
            if (
                _runtime().uses_jev_batching
                and state.buffer
                and not passive
                and get_blocked_users().loaded
            ):
                _schedule_producer(state)


async def _run_producer_once(
    state: ChannelProducerState, *, passive: bool = False
) -> None:
    """Review the next buffered batch and enqueue any watcher wake."""
    run = _runtime()
    if not get_blocked_users().loaded:
        # Deferred, not dropped: the buffer waits for the list to load.
        return
    service = run.settings_service()
    if service is None:
        return
    async with state.lock:
        if run.uses_jev_batching and not passive:
            if producer_fire_delay(state, time.monotonic(), jev=True) > 0:
                return
        take = JEV_BATCH_SIZE if run.uses_jev_batching else len(state.buffer)
        buffered = state.buffer[:take]
        state.buffer = state.buffer[take:]
        if run.uses_jev_batching:
            state.buffer_arrivals = state.buffer_arrivals[take:]
            if state.buffer_arrivals:
                state.first_at = state.buffer_arrivals[0]
                state.last_at = state.buffer_arrivals[-1]
            elif state.buffer:
                state.first_at = state.last_at = time.monotonic()
            else:
                state.first_at = state.last_at = 0.0
        buffered_ids = {message.id for message in buffered}
        live_notified_directed_ids = state.pending_directed_ids & buffered_ids
        state.pending_directed_ids.difference_update(buffered_ids)
        sent_new_post_ids = state.pending_new_post_ids & buffered_ids
        state.pending_new_post_ids.difference_update(buffered_ids)
    # The list may have changed since these were buffered: re-check them now,
    # as the chat engine re-checks its queue, so a message buffered before its
    # author was blocked never reaches the watcher or an envelope.
    buffered = recheck_against_blocked_list(buffered, get_blocked_users())
    new_messages = [
        message
        for message in buffered
        if _message_is_after_cursor(message, state.last_reviewed_message_id)
    ]
    if not new_messages and not passive:
        return
    # A forum post with no row of its own runs on its forum's settings
    # (mode, watch instructions); its buffer, cursor and wakes stay its own.
    settings = (
        await _effective_settings(run, service, state.guild_id, state.channel_id)
    ).settings
    if not settings.enabled:
        return

    activated_at = datetime.now(UTC)
    me = run.bot.get_me()
    bot_user_id = str(me.id) if me else ""
    # Messages that already woke the agent (a mention, a new post sent
    # straight to it) are context for the rest, not messages to judge: a
    # follow-up batched with them is judged with them, and with the bot's
    # answers after them, in view. Jev's history therefore ends at the
    # first message left to judge, not at the batch's first.
    woken_ids = live_notified_directed_ids | sent_new_post_ids
    to_judge = [message for message in new_messages if message.id not in woken_ids]
    history_end = (to_judge or new_messages)[0].id if new_messages else None
    fetched = await _fetch_history(
        run.bot,
        int(state.channel_id),
        exclude_ids={message.id for message in to_judge},
        before_id=history_end if run.uses_jev_batching else None,
    )
    fetched_ids = {message.id for message in fetched}
    visible = ChannelEnvironment(
        visible=[
            *fetched,
            *(message for message in new_messages if message.id not in fetched_ids),
        ],
        bot_user_id=bot_user_id,
    )
    directed_ids = set(bot_directed_message_ids(new_messages, visible, bot_user_id))
    already_notified_directed_ids = directed_ids & live_notified_directed_ids
    watcher_messages = [
        message
        for message in new_messages
        if message.id not in already_notified_directed_ids
        and message.id not in sent_new_post_ids
    ]
    watcher_ids = {message.id for message in watcher_messages}
    history = [message for message in fetched if message.id not in watcher_ids]
    instruction_store = InstructionStore.from_stored(
        OPERATING_POLICY_BRIEF, settings.watch_addendum
    )
    produced_queue = NotificationQueue()
    usage_by_model: dict[str, dict] = {}
    details: dict = {}
    if watcher_messages or passive:
        producer = WatcherProducer(
            watcher=run.watcher(),
            instruction_store=instruction_store,
            watcher_model_id=run.watcher_model_id,
            notification_queue=produced_queue,
            context_size=(
                JEV_WATCHER_CONTEXT_SIZE
                if run.uses_jev_batching
                else WATCHER_CONTEXT_SIZE
            ),
            bot_display_name=me.username if me else "the bot",
        )
        context = ActivationContext(
            channel_name=_notification_channel_name(run.bot, state.channel_id),
            guild_name=str(state.guild_id),
            bot_user_id=bot_user_id,
            activated_at=activated_at,
            history=history,
            new_messages=watcher_messages,
            channel_id=state.channel_id,
        )
        usage_by_model = await producer.produce(context)
        details = producer.details
        failure = (
            details.get("watcher", {}).get("classifier", {}).get("failure")
        )
        if failure:
            logger.warning(
                "proactive Jev watcher abstained channel=%s failure=%s",
                state.channel_id,
                failure,
            )
        if (
            producer.wake_produced
            and run.execution_mode_for(state.guild_id) != EXTERNAL_EXECUTION_MODE
        ):
            run.guild_state_for(int(state.guild_id)).pending_passive_wake = passive
        produced_ids = [uuid4() for _ in produced_queue.items]
        for notification, notification_id in zip(
            produced_queue.items, produced_ids, strict=True
        ):
            await run.enqueue_notification(
                state.guild_id,
                notification,
                passive=passive,
                watcher_usage=usage_by_model,
                notification_id=notification_id,
            )
        wake_report = _watcher_wake_report(
            details,
            messages=len(watcher_messages),
            notification_ids=produced_ids,
        )
        await _record_usage(
            service,
            guild_id=state.guild_id,
            channel_id=state.channel_id,
            metered_at=activated_at,
            passive=passive,
            responses=0,
            operation="watcher",
            usage_by_model=usage_by_model,
            wake_id=wake_report.get("wake_id"),
            wake=wake_report,
        )
    if new_messages:
        state.last_reviewed_message_id = new_messages[-1].id
        # External wakes are durable in Redis by this point; their consumer
        # never executes the embedded consumer's cursor persistence below.
        if run.execution_mode_for(state.guild_id) == EXTERNAL_EXECUTION_MODE:
            store = run.history_store()
            if store is not None:
                await store.write_cursor(
                    int(state.channel_id), guild_id=state.guild_id,
                    last_message_id=state.last_reviewed_message_id,
                )
    state.last_wake_at = time.monotonic()
    logger.info(
        "proactive producer channel=%s reviewed=%d passive=%s wake=%s",
        state.channel_id,
        len(new_messages),
        passive,
        details.get("watcher", {}).get("wake"),
    )


async def _guild_privacy_locked(run: ProactiveRuntime, guild_id: str) -> bool:
    """Whether a privacy purge holds the guild's lock (purge contract v1)."""
    from smarter_dev.bot.privacy.purge import privacy_lock_key

    redis_client = run.bot.d.get("chat_memory_redis")
    if redis_client is None:
        return False
    try:
        return bool(await redis_client.exists(privacy_lock_key(guild_id)))
    except RedisError:
        # Cannot tell: wait rather than risk writing over a purge.
        logger.warning("privacy lock check failed guild=%s", guild_id)
        return True


async def _consume_guild_once(state: GuildAgentState) -> None:
    """Drain one guild wake and route every action to its named channel."""
    run = _runtime()
    if not get_blocked_users().loaded:
        # No blocked-users list yet: no Discord message may reach the model.
        # The wake stays queued and runs once the list has loaded.
        logger.info(
            "proactive wake deferred guild=%s: blocked-users list not loaded",
            state.guild_id,
        )
        await asyncio.sleep(SETTINGS_RETRY_BACKOFF_SECONDS)
        return
    if await _guild_privacy_locked(run, state.guild_id):
        # A purge (here or in the worker) is rewriting this guild's history;
        # the wake waits so it neither reads nor writes back the old copy.
        logger.info("proactive wake deferred guild=%s: privacy purge running",
                    state.guild_id)
        await asyncio.sleep(SETTINGS_RETRY_BACKOFF_SECONDS)
        return
    service = run.settings_service()
    if service is None:
        state.queue.drain()
        return
    try:
        enabled_rows = await service.list_enabled_channels(state.guild_id)
    except APIError:
        log_exception(
            logger,
            "proactive enabled-channel lookup failed guild=%s",
            state.guild_id,
            level=logging.WARNING,
        )
        await asyncio.sleep(SETTINGS_RETRY_BACKOFF_SECONDS)
        return
    if not enabled_rows:
        state.queue.drain()
        return

    me = run.bot.get_me()
    bot_user_id = str(me.id) if me else ""
    activated_at = datetime.now(UTC)
    parents = forum_parents(run.bot)
    enabled_channels = {}
    instruction_stores = {}
    persisted_updates = {}
    forum_names: dict[str, str] = {}
    for row in enabled_rows:
        channel_id = str(row.channel_id)
        channel_name = _channel_name_for_id(run.bot, channel_id)
        is_forum = await _row_is_forum(run, row)
        if is_forum is None:
            # Discord could not say what it is: not a channel to act in
            # this wake, which would be wrong for a forum.
            continue
        if is_forum:
            # The agent acts in a forum's posts, never in the forum itself;
            # its watch instructions are shared by every post (#248).
            forum_names[channel_id] = channel_name
        else:
            enabled_channels[channel_id] = channel_name
        instruction_store = InstructionStore.from_stored(
            OPERATING_POLICY_BRIEF, row.watch_addendum
        )
        persisted_updates[channel_id] = instruction_store.updates
        for expired in instruction_store.prune_expired(now=activated_at):
            state.queue.push(
                instruction_expired_notification(
                    instruction_id=expired.instruction_id,
                    text=expired.text,
                    created_at=activated_at,
                    channel_id=channel_id,
                    channel_name=_notification_channel_name(run.bot, channel_id),
                )
            )
        instruction_stores[channel_id] = instruction_store

    # The enabled text and announcement channels whose threads the agent acts
    # in (#529): fixed before any thread is admitted, so a thread never
    # counts as a parent.
    text_parent_names = dict(enabled_channels)

    async def admit_post(channel_id: str) -> None:
        """Let the agent act in a thread of an enabled forum or text channel,
        as its own channel. Its arrival cached its parent; its own row is
        read again here, past the settings cache, since /proactive off in
        the thread or the web form may have come since."""
        known = parents.known_parent_for(channel_id)
        if known is None or channel_id in enabled_channels:
            return
        forum_id = known.parent_id
        names = forum_names if known.is_forum else text_parent_names
        if forum_id not in names:
            return
        try:
            own = await service.get_settings(state.guild_id, channel_id, fresh=True)
        except Exception:  # noqa: BLE001 — unknown: not admitted this wake
            log_exception(
                logger,
                "proactive thread settings unavailable channel=%s",
                channel_id,
                level=logging.WARNING,
            )
            return
        if own.exists:
            # A row of its own wins: on, it is an enabled row already
            # listed; off, the post stays out.
            return
        enabled_channels[channel_id] = (
            forum_post_label(names[forum_id])
            if known.is_forum
            else thread_label(names[forum_id])
        )
        instruction_stores[channel_id] = instruction_stores[forum_id]

    # This wake's batch is taken now and admitted whole; anything queued
    # while it is admitted and set up stays queued for the agent's own
    # drain, which admits what it takes.
    wake_items, wake_dropped = state.queue.drain()
    for channel_id in dict.fromkeys(item.channel_id for item in wake_items):
        await admit_post(channel_id)
    if not enabled_channels:
        # Only forums are on and nothing queued is from one of their posts.
        return
    wake_queue = NotificationQueue(items=wake_items, dropped=wake_dropped)

    runner = run.agent_runner_for(state)
    history_store = run.history_store()
    if history_store is not None and not state.history_loaded:
        try:
            runner.history = await history_store.read_guild(int(state.guild_id))
            state.history_loaded = True
        except Exception as error:  # noqa: BLE001 — never fatal to the wake
            # Unreadable (or Redis failed): the wake runs without history and
            # does NOT write one back, so an unreadable key (which may hold
            # memory a purge must still see) is never replaced by [] plus
            # this wake. The next wake tries to load again. Type only: the
            # error text could quote the stored content.
            logger.warning(
                "proactive guild history not loaded guild=%s (%s); this wake "
                "keeps no history",
                state.guild_id,
                type(error).__name__,
            )
            runner.history = []
    # Kept before someone opted out (or loaded wakes ago): they leave only
    # the placeholder for this wake, and in what the wake writes back (#100).
    # A part stored without a usable ledger is first written again from
    # Discord, so a member's mentions and replies to the bot survive; also
    # while nobody has a rule, as a member may switch before the next check.
    # A saved channel label is read as the bot gives it now.
    if runner is not None and runner.history:
        runner.history = await _history_read_now(
            run.bot, state.guild_id, runner.history
        )

    brief_preamble = ""
    now = time.monotonic()
    if now - state.memory_refreshed_at >= MEMORY_REFRESH_SECONDS:
        brief_preamble = await load_memory_block(run, state.guild_id)
        state.memory_refreshed_at = now

    async def channel_envs(channel_id: str) -> ChannelEnvironment:
        try:
            history = await _fetch_history(run.bot, int(channel_id), exclude_ids=set())
        except hikari.HikariError:
            # An unreachable channel must not discard every channel's wake.
            log_exception(
                logger,
                "proactive channel history unavailable channel=%s",
                channel_id,
                level=logging.WARNING,
            )
            history = []
        return ChannelEnvironment(visible=history, bot_user_id=bot_user_id)

    wake_deps: list[ProactiveDeps] = []

    def request_mode(channel_id: str, mode: str, minutes: int) -> str:
        if run.uses_jev_batching:
            return (
                "Jev uses the same 10-message / 5-minute quiet / 10-minute "
                "oldest-message schedule in both monitoring modes."
            )
        channel_state = run.state_for(int(state.guild_id), int(channel_id))
        if mode == "active":
            duration = max(1, minutes)
            channel_state.active_until = time.monotonic() + duration * 60
            until = datetime.now(UTC) + timedelta(minutes=duration)
            confirmation = f"Monitoring mode set to active for {minutes} minutes."
        else:
            channel_state.active_until = 0.0
            until = None
            confirmation = "Monitoring mode set to passive."
        state.queue.push(
            mode_change_notification(
                mode=mode,
                cause="you requested it",
                until=until,
                created_at=datetime.now(UTC),
                channel_id=channel_id,
                channel_name=_notification_channel_name(run.bot, channel_id),
            )
        )
        return confirmation

    async def drain_notifications() -> LedgeredText:
        items, dropped = state.queue.drain()
        if not items:
            # Ledgered so it still reads while a member is restricted.
            return LedgeredText.plain("No new notifications.")
        for channel_id in dict.fromkeys(item.channel_id for item in items):
            await admit_post(channel_id)
        # Checked as read, not as queued, by the list held now.
        return checked_ledgered_text(render_ledgered_notifications(items, dropped))

    def deps_factory(**kwargs):
        # The tools check the very dicts dispatch and admission use, so a
        # post admitted mid-wake can be answered, and its watch instructions
        # (its forum's) read and set, in this wake.
        kwargs["enabled_channels"] = enabled_channels
        kwargs["instruction_stores"] = instruction_stores
        deps = ProactiveDeps(
            bot=run.bot,
            channel_id=0,
            guild_id=int(state.guild_id),
            channel_name=None,
            request_mode=request_mode,
            drain_notifications=drain_notifications,
            **kwargs,
        )
        wake_deps.append(deps)
        return deps

    consumer = AgentConsumer(
        agent_runner=runner,
        skim=run.skim(),
        agent_model_id=run.agent_model_id,
        notification_queue=wake_queue,
        watcher_model_id=run.watcher_model_id,
        skim_model_id=run.skim_model_id,
        deps_factory=deps_factory,
        brief_preamble=brief_preamble,
        instruction_stores=instruction_stores,
        enabled_channels=enabled_channels,
        channel_envs=channel_envs,
    )
    guild = run.bot.cache.get_guild(int(state.guild_id))
    context = ActivationContext(
        channel_name="",
        guild_name=getattr(guild, "name", None) or state.guild_id,
        bot_user_id=bot_user_id,
        activated_at=activated_at,
        history=[],
        new_messages=[],
        channel_id="",
    )
    passive = state.pending_passive_wake
    state.pending_passive_wake = False
    try:
        result = await consumer.consume(context)
    except BaseException:
        # The provider billed what the wake got before it failed (and any
        # compaction it ran); that is reported before the error goes on.
        unreported = getattr(runner, "unreported_usage", None) or {}
        failed_usage = dict(unreported)
        unreported.clear()
        await _record_usage(
            service,
            guild_id=state.guild_id,
            channel_id="guild-wide",
            metered_at=activated_at,
            passive=passive,
            responses=0,
            operation="agent",
            usage_by_model=failed_usage,
        )
        raise

    dispatched_responses = 0
    sent_message_parts = 0
    try:
        for response in result.responses:
            if response.channel_id not in enabled_channels:
                logger.warning(
                    "proactive response rejected for disabled channel=%s",
                    response.channel_id,
                )
                continue
            response_message_parts = await dispatch_response(
                run.bot,
                guild_id=state.guild_id,
                channel_id=int(response.channel_id),
                content=response.content,
                reply_to_id=response.reply_to_id,
            )
            sent_message_parts += response_message_parts
            if response_message_parts:
                dispatched_responses += 1
        for reaction in result.reactions:
            if (
                reaction.channel_id not in enabled_channels
                or not reaction.message_id.isdigit()
            ):
                continue
            try:
                await chat_rest(
                    run.bot, reaction.channel_id, "reaction"
                ).add_reaction(
                    int(reaction.channel_id),
                    int(reaction.message_id),
                    reaction.emoji,
                )
            except Exception:  # noqa: BLE001
                log_exception(logger, "proactive reaction failed")

        images_by_channel: dict[str, list] = {}
        for deps in wake_deps:
            for pending_image in deps.pending_images:
                if pending_image.channel_id in enabled_channels:
                    images_by_channel.setdefault(pending_image.channel_id, []).append(
                        pending_image
                    )
        for channel_id, pending_images in images_by_channel.items():
            reply_target = next(
                (
                    int(response.reply_to_id)
                    for response in result.responses
                    if response.channel_id == channel_id
                    and response.reply_to_id
                    and response.reply_to_id.isdigit()
                ),
                None,
            )
            image_kwargs = {
                "attachments": [
                    hikari.Bytes(image.data, image.filename, image.mime_type)
                    for image in pending_images
                ]
            }
            if reply_target is not None:
                image_kwargs["reply"] = reply_target
            try:
                await chat_rest(run.bot, channel_id, "image").create_message(
                    int(channel_id), **image_kwargs
                )
            except Exception:  # noqa: BLE001 — images are best-effort extras
                log_exception(logger, "proactive image post failed")

        if history_store is not None:
            if state.history_loaded:
                try:
                    await history_store.write_guild(int(state.guild_id), runner.history)
                except Exception:  # noqa: BLE001 — persistence is best-effort
                    log_exception(logger, "failed to persist proactive guild history")
            for producer_state in run.channel_states.values():
                if (
                    producer_state.guild_id != state.guild_id
                    or producer_state.last_reviewed_message_id is None
                    or not producer_state.last_reviewed_message_id.isdigit()
                ):
                    continue
                try:
                    await history_store.write_cursor(
                        int(producer_state.channel_id),
                        guild_id=producer_state.guild_id,
                        last_message_id=producer_state.last_reviewed_message_id,
                    )
                except Exception:  # noqa: BLE001 — persistence is best-effort
                    log_exception(logger, "failed to persist proactive cursor")
        # Rows only: a forum post shares its forum's store, saved on the forum.
        for channel_id, updates in persisted_updates.items():
            instruction_store = instruction_stores[channel_id]
            if instruction_store.updates == updates:
                continue
            try:
                await service.set_watch_addendum(
                    state.guild_id, channel_id, instruction_store.to_stored()
                )
            except Exception:  # noqa: BLE001 — persistence is best-effort
                log_exception(logger, "failed to persist watch instructions")
    finally:
        # Reported even when sending or saving fails: the model was billed.
        await _record_usage(
            service,
            guild_id=state.guild_id,
            channel_id="guild-wide",
            metered_at=activated_at,
            passive=passive,
            responses=dispatched_responses,
            operation="agent",
            usage_by_model=result.usage_by_model,
        )
    logger.info(
        "proactive guild agent guild=%s responses=%d message_parts=%d reactions=%d "
        "tokens_in=%d tokens_out=%d",
        state.guild_id,
        dispatched_responses,
        sent_message_parts,
        len(result.reactions),
        result.input_tokens,
        result.output_tokens,
    )


async def _consumer_loop_iteration(state: GuildAgentState) -> None:
    await state.queue.wait_for_wake()
    async with state.wake_lock:
        await _consume_guild_once(state)


async def _consumer_loop(state: GuildAgentState) -> None:
    while True:
        try:
            await _consumer_loop_iteration(state)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — a failed wake must not kill the loop
            log_exception(logger, "proactive agent wake failed guild=%s", state.guild_id)


def _engagement_notification(
    bot,
    state: ChannelProducerState,
    message,
    converted: ChannelMessage,
    bot_user_id: str,
) -> Notification:
    """Build a mention/reply notification for the guild agent, verbatim."""
    channel_name = _notification_channel_name(bot, state.channel_id)
    mention_ids = getattr(message, "user_mentions_ids", None) or ()
    if identities_for(bot_user_id).mention_counts(
        mention_ids, message.id, message.content
    ):
        return mention_notification(
            converted,
            channel_id=state.channel_id,
            channel_name=channel_name,
        )
    referenced = getattr(message, "referenced_message", None)
    replied_to = (
        channel_message_from_hikari(referenced, bot_user_id)
        if referenced is not None
        else None
    )
    return reply_notification(
        converted,
        replied_to,
        channel_id=state.channel_id,
        channel_name=channel_name,
    )


def _reaction_preview(message, bot_user_id: str | None) -> str:
    """The reacted-to bot message, as the agent may see it: opted-out ids
    redacted, and nothing at all when the message it replied to is hidden."""
    blocked = get_blocked_users()
    referenced = getattr(message, "referenced_message", None)
    referenced_author = getattr(referenced, "author", None) if referenced else None
    if referenced_author is not None and blocked.is_blocked(
        referenced_author.id,
        getattr(referenced, "id", None),
        directed=addressed_to_bot(referenced, bot_user_id),
    ):
        return ""
    return redact_blocked_mentions(getattr(message, "content", "") or "", blocked)


def _schedule_producer(state: ChannelProducerState) -> None:
    if state.timer is not None and not state.timer.done():
        state.timer.cancel()

    async def fire_after_delay() -> None:
        run = _runtime()
        delay = producer_fire_delay(
            state, time.monotonic(), jev=run.uses_jev_batching
        )
        await asyncio.sleep(delay)
        task = leadership.track(asyncio.create_task(_run_producer_guarded(state)))
        state.producer_tasks.add(task)
        task.add_done_callback(state.producer_tasks.discard)

    state.timer = asyncio.create_task(fire_after_delay())


async def _run_producer_guarded(state: ChannelProducerState) -> None:
    try:
        await _run_producer(state)
    except Exception:  # noqa: BLE001 — a failed run must not kill scheduling
        log_exception(logger, "proactive producer failed channel=%s", state.channel_id)


async def _persist_active_window(
    run: ProactiveRuntime, state: ChannelProducerState
) -> None:
    """Store the wall-clock window deadline so restarts keep conversations
    responsive; a Redis blip only costs the persistence, never the wake."""
    store = run.history_store()
    if store is None:
        return
    try:
        await store.write_active_until(
            int(state.channel_id),
            until_epoch=time.time() + ACTIVE_WINDOW_SECONDS,
            ttl_seconds=ACTIVE_WINDOW_SECONDS,
        )
    except Exception:  # noqa: BLE001 — persistence is best-effort
        log_exception(logger, "failed to persist active window channel=%s", state.channel_id)


def _claim_new_post_wake(run: ProactiveRuntime, forum_id: str, now: float) -> bool:
    """Whether a forum's new post may still go straight to the agent: at
    most ``NEW_POST_WAKES_PER_WINDOW`` in any rolling window (#297)."""
    wakes = run.new_post_wakes.setdefault(forum_id, deque())
    while wakes and wakes[0] <= now - NEW_POST_WAKE_WINDOW_SECONDS:
        wakes.popleft()
    if len(wakes) < NEW_POST_WAKES_PER_WINDOW:
        wakes.append(now)
        run.new_post_cap_logged.discard(forum_id)
        return True
    if forum_id not in run.new_post_cap_logged:
        run.new_post_cap_logged.add(forum_id)
        logger.warning(
            "proactive forum=%s sent %d new posts straight to the agent within "
            "%ds; later posts go to the watcher until the window frees up",
            forum_id,
            NEW_POST_WAKES_PER_WINDOW,
            NEW_POST_WAKE_WINDOW_SECONDS,
        )
    return False


async def _persist_engaged(
    run: ProactiveRuntime, state: ChannelProducerState, message_id: str
) -> None:
    """Record a message whose wake is already published, so restart
    recovery does not replay it before the watcher's cursor has passed it."""
    store = run.history_store()
    if store is None:
        return
    try:
        await store.mark_engaged(
            int(state.channel_id), message_id, ttl_seconds=CATCHUP_MAX_AGE_SECONDS
        )
    except Exception:  # noqa: BLE001 — persistence is best-effort
        log_exception(logger, "failed to persist engaged message channel=%s", state.channel_id)


async def _restore_active_window(
    run: ProactiveRuntime, state: ChannelProducerState
) -> None:
    """Rehydrate a live active window once per channel after a restart."""
    if state.active_window_restored:
        return
    state.active_window_restored = True
    store = run.history_store()
    if store is None:
        return
    try:
        stored_until = await store.read_active_until(int(state.channel_id))
    except Exception:  # noqa: BLE001 — restoration is best-effort
        log_exception(logger, "failed to read active window channel=%s", state.channel_id)
        return
    remaining = (stored_until or 0) - time.time()
    if remaining > 0:
        state.active_until = max(state.active_until, time.monotonic() + remaining)


@plugin.listener(hikari.GuildMessageCreateEvent)
async def on_guild_message(event: hikari.GuildMessageCreateEvent) -> None:
    if not event.author or event.author.is_bot or not event.guild_id:
        return
    run = runtime
    if run is None:
        return
    bot_user_id = _bot_user_id(run.bot) or ""
    # A blocked author (or any author before the list has loaded) never
    # reaches the watcher or the agent: no buffer entry, no wake, no reply.
    # A "replies and mentions only" member gets through only with a message
    # that mentions the bot or replies to it.
    if get_blocked_users().is_blocked(
        event.author.id,
        event.message.id,
        directed=addressed_to_bot(event.message, bot_user_id or None),
    ):
        return
    service = run.settings_service()
    if service is None:
        return
    try:
        settings = await _effective_settings(
            run, service, str(event.guild_id), str(event.channel_id)
        )
    except Exception:  # noqa: BLE001 — settings failure means "off", not a crash
        log_exception(logger, "proactive settings lookup failed", level=logging.WARNING)
        return
    if not settings.enabled:
        return
    state = run.state_for(event.guild_id, event.channel_id)
    await _restore_active_window(run, state)
    converted = channel_message_from_hikari(event.message, bot_user_id or None)
    new_post = settings.forum_id is not None and str(event.message.id) == str(
        event.channel_id
    )
    if new_post:
        # A post's opening message shares the post's id. Its title and tags
        # say what the post is about, so they travel with it.
        info = await post_info(
            forum_parents(run.bot), str(event.channel_id), settings.forum_id
        )
        converted = dataclasses.replace(
            converted, content=f"{new_post_preamble(info)}\n{converted.content}"
        )
    now = time.monotonic()
    if not state.buffer:
        state.first_at = now
    state.last_at = now
    state.buffer.append(converted)
    if run.uses_jev_batching:
        state.buffer_arrivals.append(now)

    engaged = event_engages_bot(event.message, bot_user_id)
    if engaged:
        # A member engaged the bot: active ingest for a while, so the
        # conversation feels responsive.
        if now >= state.active_until:
            await run.enqueue_notification(
                str(event.guild_id),
                mode_change_notification(
                    mode="active",
                    cause=f"{event.author.username} engaged the bot",
                    until=datetime.now(UTC) + timedelta(seconds=ACTIVE_WINDOW_SECONDS),
                    created_at=datetime.now(UTC),
                    channel_id=state.channel_id,
                    channel_name=_notification_channel_name(run.bot, state.channel_id),
                ),
            )
        state.active_until = now + ACTIVE_WINDOW_SECONDS
        await _persist_active_window(run, state)
        await run.enqueue_notification(
            str(event.guild_id),
            _engagement_notification(
                run.bot,
                state,
                event.message,
                converted,
                bot_user_id,
            ),
        )
        state.pending_directed_ids.add(converted.id)
        # Only an external wake is durable once enqueued (in the Redis
        # stream); an embedded or shadow one lives in this process's queue
        # until consumed, so a restart must still replay it.
        if run.execution_mode_for(str(event.guild_id)) == EXTERNAL_EXECUTION_MODE:
            await _persist_engaged(run, state, converted.id)
    elif (
        new_post
        and getattr(settings.settings, "new_posts_to_agent", False)
        and _claim_new_post_wake(run, str(settings.forum_id), now)
    ):
        # The forum sends new posts straight to the agent (#297): the
        # opening message wakes it as a mention does, and the watcher never
        # sees it. Replies in the post are still the watcher's to judge, as
        # is a post past the forum's cap.
        await run.enqueue_notification(
            str(event.guild_id),
            new_post_notification(
                converted,
                channel_id=state.channel_id,
                channel_name=_notification_channel_name(run.bot, state.channel_id),
            ),
        )
        state.pending_new_post_ids.add(converted.id)
        if run.execution_mode_for(str(event.guild_id)) == EXTERNAL_EXECUTION_MODE:
            await _persist_engaged(run, state, converted.id)
    if run.uses_jev_batching or now < state.active_until:
        _schedule_producer(state)
    # GLM passive channels leave the buffer for the 15-minute sweep.


DISCORD_EPOCH_MS = 1420070400000


def _synthetic_message_id() -> str:
    """A now-timestamped snowflake so synthetic entries pass the review
    cursor exactly once, like a real message would."""
    return str((int(time.time() * 1000) - DISCORD_EPOCH_MS) << 22)


def _reaction_channel_message(
    *, reactor_name: str, reactor_id: str, emoji: str, message_id: str
) -> ChannelMessage:
    """A reaction as a buffer entry, so the watcher reviews it at the same
    cadence as plain messages (sweep in passive, debounce in active)."""
    return ChannelMessage(
        id=_synthetic_message_id(),
        timestamp=datetime.now(UTC),
        author_id=reactor_id,
        author_name=reactor_name,
        author_display=reactor_name,
        is_bot=False,
        content=f"[reacted {emoji} to the bot's message {message_id}]",
        reply_to_id=None,
        mention_user_ids=(),
        mention_everyone=False,
        attachment_count=0,
        sticker_count=0,
        message_type=0,
    )


@plugin.listener(hikari.GuildReactionAddEvent)
async def on_guild_reaction(event: hikari.GuildReactionAddEvent) -> None:
    """Reactions to the bot's messages flow like plain messages: they join
    the channel's producer buffer for watcher review at normal cadence, and
    a low-signal notification carries the detail into the next wake."""
    run = runtime
    if run is None or not event.guild_id:
        return
    if get_blocked_users().is_blocked(event.user_id):
        return  # a blocked reactor's reaction is dropped entirely
    me = run.bot.get_me()
    if me is None:
        return
    identities = identities_for(me.id)
    if identities.is_me(event.user_id):
        return
    service = run.settings_service()
    if service is None:
        return
    try:
        settings = await _effective_settings(
            run, service, str(event.guild_id), str(event.channel_id)
        )
    except Exception:  # noqa: BLE001 — settings failure means "off", not a crash
        log_exception(logger, "proactive settings lookup failed", level=logging.WARNING)
        return
    if not settings.enabled:
        return
    message = run.bot.cache.get_message(event.message_id)
    if message is None:
        try:
            message = await run.bot.rest.fetch_message(
                event.channel_id, event.message_id
            )
        except Exception:  # noqa: BLE001 — a lost lookup only drops one signal
            log_exception(logger, "proactive reaction message fetch failed", level=logging.WARNING)
            return
    author = getattr(message, "author", None)
    # Judged as a reply to that message would be: what the existing bot writes
    # after the cutoff (a moderation notice) is not the chat bot's.
    if author is None or not identities.reply_counts(author.id, event.message_id):
        return
    reactor = getattr(event, "member", None)
    reactor_name = (
        getattr(reactor, "display_name", None)
        or getattr(reactor, "username", None)
        or str(event.user_id)
    )
    emoji = getattr(event, "emoji_name", None) or "a custom emoji"
    await run.enqueue_notification(
        str(event.guild_id),
        reaction_notification(
            reactor_name=reactor_name,
            reactor_id=str(event.user_id),
            emoji=emoji,
            message_id=str(event.message_id),
            # Through the single door: blocked mentions redacted, and no
            # preview at all of a bot reply to a blocked member.
            message_preview=_reaction_preview(message, str(me.id)),
            created_at=datetime.now(UTC),
            channel_id=str(event.channel_id),
            channel_name=_notification_channel_name(run.bot, str(event.channel_id)),
        ),
    )
    # Same review cadence as a plain message: buffer for the watcher, and
    # arm the fast debounce only if the channel is already in its active
    # window (a reaction is low signal — it never opens one).
    state = run.state_for(event.guild_id, event.channel_id)
    await _restore_active_window(run, state)
    now = time.monotonic()
    if not state.buffer:
        state.first_at = now
    state.last_at = now
    state.buffer.append(
        _reaction_channel_message(
            reactor_name=reactor_name,
            reactor_id=str(event.user_id),
            emoji=emoji,
            message_id=str(event.message_id),
        )
    )
    if run.uses_jev_batching:
        state.buffer_arrivals.append(now)
    if run.uses_jev_batching or now < state.active_until:
        _schedule_producer(state)


async def _passive_sweep(run: ProactiveRuntime) -> None:
    """One 15-minute pass: review passive buffers and long-idle channels."""
    if run.uses_jev_batching:
        return
    for state in list(run.channel_states.values()):
        try:
            if state.buffer:
                await _run_producer(state, passive=True)
                continue
            idle_for = time.monotonic() - max(state.last_wake_at, state.last_at)
            if idle_for >= PASSIVE_SECONDS:
                await _run_producer(state, passive=True)
        except Exception:  # noqa: BLE001 — one channel must not kill the ticker
            log_exception(logger, "passive sweep failed channel=%s", state.channel_id)


async def _sweep_expired_envelopes(run: ProactiveRuntime) -> None:
    """Bound the envelope streams of guilds no recent publish has trimmed."""
    queue = run.redis_notification_queue()
    if queue is None:
        return
    connected_guild_ids = [
        str(guild_id) for guild_id in run.bot.cache.get_guilds_view()
    ]
    try:
        dropped = await queue.trim_expired_envelopes(connected_guild_ids)
    except RedisError:
        log_exception(logger, "proactive envelope retention trim failed")
        return
    logger.info("proactive envelope retention trim dropped=%d", dropped)


async def _compact_idle_guild(
    run: ProactiveRuntime, store: ProactiveHistoryStore, guild_id: int
) -> str:
    """Fold one guild history to its memory note; returns the outcome.

    Two bounds make a history due: it has not been written for the idle
    window, or its oldest verbatim message is near 24 hours old (a busy guild
    included). Under the guild's ``wake_lock`` (a wake or a purge in flight
    finishes first), and only if it is still due once the lock is held. A
    freshly compacted history drops its kept tail without a model call; any
    other is folded whole by the agent's own model. An idle fold that would
    cost more than it saves (``fold_pays_estimated``, which allows for the
    size estimate running high) is skipped, and the history
    stays verbatim until the age bound folds it, whatever it costs. A
    summary that fails still drops the verbatim text (``compaction_summarize``
    falls back to a skim, then to truncation).
    """
    if await _guild_privacy_locked(run, str(guild_id)):
        return "purge running"
    if run.execution_mode_for(str(guild_id)) == EXTERNAL_EXECUTION_MODE:
        # The bot never writes an external guild's key (the worker may still
        # read it as legacy history), so no wake can race the fold.
        state = run.guild_states.get(guild_id)
    else:
        state = run.guild_state_for(guild_id)
    lock = state.wake_lock if state is not None else contextlib.nullcontext()
    async with lock:
        now = time.time()
        written_at, fresh = await store.guild_idle_state(guild_id)
        idle = (
            written_at is not None
            and now - written_at >= PROACTIVE_IDLE_WINDOW.total_seconds()
        )
        age_cutoff = now - AGENT_VERBATIM_AGE_FOLD_AT.total_seconds()
        indexed_age = await store.guild_age(guild_id)
        if not idle and not (indexed_age is not None and indexed_age <= age_cutoff):
            return "not indexed" if written_at is None else "written since"
        raw = await store.read_guild_raw(guild_id)
        if not raw:
            await store.forget_idle(guild_id)
            await store.set_age(guild_id, None)
            return "empty"
        try:
            history = await store.read_guild(guild_id)
        except HistoryUnreadable:
            # Verbatim bytes nobody can use, and no purge can rewrite what it
            # cannot parse: past a bound they are deleted. A loaded runner
            # starts empty rather than write its old copy back.
            await store.delete_guild(guild_id)
            if state is not None and state.agent_runner is not None:
                state.agent_runner.history = []
            return "unreadable deleted"
        # The age is read from what is stored, not trusted from the index.
        oldest = oldest_verbatim_at(raw)
        aged = oldest is not None and oldest <= age_cutoff
        if not aged:
            await store.set_age(guild_id, oldest)
            if not idle:
                return "written since"
        # The summarising model never reads someone who opted out (#100).
        # What Discord confirms is rebuilt first, as on a wake.
        history = await _history_read_now(run.bot, guild_id, history)
        if is_summary_only(history):
            await store.forget_idle(guild_id)
            await store.set_age(guild_id, None)
            return "already summary only"
        note_pair = leading_note_pair(history) if fresh else None
        if note_pair is not None:
            compacted = note_pair
            outcome = "tail dropped"
        else:
            # The bot's fold is a request of the cold shape: it does not
            # share a wake's cache, so it is priced as cold.
            if not aged and not fold_pays_estimated(
                estimated_history_tokens(history), warm=False
            ):
                await store.forget_idle(guild_id)
                return "fold skipped: costs more than it saves"
            spent: dict[str, dict] = {}
            token = _compaction_spent.set(spent)
            try:
                compacted = await fold_whole_history(
                    history, summarize=run.compaction_summarize
                )
            finally:
                _compaction_spent.reset(token)
                # Billed like a wake's: one report under the agent operation.
                service = run.settings_service()
                if service is not None:
                    await _record_usage(
                        service,
                        guild_id=str(guild_id),
                        channel_id="guild-wide",
                        metered_at=datetime.now(UTC),
                        passive=True,
                        responses=0,
                        operation="agent",
                        usage_by_model=spent,
                    )
            outcome = "folded (aged)" if aged else "folded"
        if await store.read_guild_raw(guild_id) != raw:
            return "written since"
        await store.write_guild_idle_compacted(guild_id, compacted)
        if state is not None and state.agent_runner is not None:
            state.agent_runner.history = list(compacted)
        return outcome


async def compact_idle_histories(run: ProactiveRuntime) -> dict[int, str]:
    """One sweep pass: every guild history unwritten for the idle window, or
    whose oldest verbatim message nears 24 hours, becomes its memory note
    alone (an idle one only when that pays), with no verbatim message."""
    store = run.history_store()
    if store is None:
        return {}
    if not get_blocked_users().loaded:
        # Before the list loads everyone reads as blocked, so a fold now
        # would summarise placeholders. The next tick tries again (#100).
        logger.info("proactive idle compaction deferred: blocked-users list not loaded")
        return {}
    now = time.time()
    due = await store.idle_guild_ids(
        written_before=now - PROACTIVE_IDLE_WINDOW.total_seconds()
    )
    due += [
        guild_id
        for guild_id in await store.aged_guild_ids(
            oldest_before=now - AGENT_VERBATIM_AGE_FOLD_AT.total_seconds()
        )
        if guild_id not in due
    ]
    outcomes = {}
    for guild_id in due:
        try:
            outcomes[guild_id] = await _compact_idle_guild(run, store, guild_id)
        except Exception:  # noqa: BLE001 — one guild must not stop the sweep
            log_exception(
                logger, "proactive idle compaction failed guild=%s", guild_id
            )
            continue
        logger.info(
            "proactive idle compaction guild=%s outcome=%s",
            guild_id,
            outcomes[guild_id],
        )
    return outcomes


async def _idle_compaction_ticker() -> None:
    """Runs whether or not any wake happens. The idle clock lives in Redis
    (``history_store.IDLE_INDEX_KEY``), so a restart resumes it; histories
    written before the index existed start their clock at the first tick,
    and the same first pass deletes the legacy per-channel history keys."""
    indexed = False
    while True:
        await asyncio.sleep(PROACTIVE_IDLE_SWEEP_TICK.total_seconds())
        run = runtime
        if run is None:
            return
        if not leadership.is_acting():
            continue
        store = run.history_store()
        try:
            if store is not None and not indexed:
                await store.index_unindexed_guild_histories(now=time.time())
                await store.index_guild_ages()
                await store.delete_legacy_channel_histories()
                indexed = True
            await compact_idle_histories(run)
        except Exception:  # noqa: BLE001 — the ticker must keep running
            log_exception(logger, "proactive idle compaction sweep failed")


async def _passive_ticker() -> None:
    delay = FIRST_PASSIVE_SWEEP_SECONDS
    while True:
        await asyncio.sleep(delay)
        run = runtime
        if run is None:
            return
        if leadership.is_acting():
            await _passive_sweep(run)
            await _sweep_expired_envelopes(run)
        delay = PASSIVE_SECONDS


async def _fetch_missed(
    bot, channel_id: int, last_message_id: str
) -> list[ChannelMessage]:
    """Human messages sent after the cursor, capped by age and count."""
    fetched = []
    try:
        async for message in bot.rest.fetch_messages(
            int(channel_id), after=int(last_message_id)
        ).limit(CATCHUP_MAX_MESSAGES):
            fetched.append(message)
    except Exception:  # noqa: BLE001 — catch-up is best-effort
        log_exception(logger, "proactive catch-up fetch failed channel=%s", channel_id)
        return []
    fetched.sort(key=lambda message: int(message.id))
    cutoff = datetime.now(UTC) - timedelta(seconds=CATCHUP_MAX_AGE_SECONDS)
    bot_user_id = _bot_user_id(bot)
    known_author_ids = _author_ids(fetched)
    converted = [
        channel_message_from_hikari(m, bot_user_id, known_author_ids) for m in fetched
    ]
    return [
        m
        for m in converted
        if not m.is_bot and not m.blocked and m.timestamp >= cutoff
    ]


async def _recovery_channel_settings(
    run: ProactiveRuntime, guild_id: str, channel_id: int
):
    """Wait out a transient settings outage without abandoning the cursor."""
    while True:
        service = run.settings_service()
        if service is not None:
            try:
                return await _effective_settings(
                    run, service, guild_id, str(channel_id)
                )
            except APIError:
                log_exception(
                    logger,
                    "proactive recovery settings unavailable channel=%s",
                    channel_id,
                    level=logging.WARNING,
                )
        await asyncio.sleep(SETTINGS_RETRY_BACKOFF_SECONDS)


async def _recover_channels(run: ProactiveRuntime) -> None:
    """Replay what enabled channels received while the bot was down."""
    store = run.history_store()
    if store is None:
        return
    # Recovery feeds the watcher; it waits for the blocked-users list.
    await get_blocked_users().wait_loaded()
    cursors = {}
    for channel_id in await store.cursor_channel_ids():
        cursor = await store.read_cursor(channel_id)
        if cursor:
            cursors[channel_id] = cursor
    guild_ids = {
        *(str(guild_id) for guild_id in run.bot.cache.get_guilds_view()),
        *(cursor["guild_id"] for cursor in cursors.values()),
    }
    # A channel may never have had an embedded consumer (and hence a cursor).
    # Discover it from settings and use the existing bounded catch-up window.
    fallback_id = str(hikari.Snowflake.from_datetime(
        datetime.now(UTC) - timedelta(seconds=CATCHUP_MAX_AGE_SECONDS)
    ))
    for guild_id in guild_ids:
        while True:
            service = run.settings_service()
            if service is not None:
                try:
                    enabled = await service.list_enabled_channels(guild_id)
                    break
                except APIError:
                    logger.warning("proactive recovery channel discovery unavailable guild=%s", guild_id)
            await asyncio.sleep(SETTINGS_RETRY_BACKOFF_SECONDS)
        for row in enabled:
            if await _row_is_forum(run, row) is not False:
                # A forum holds no messages; its posts keep their own
                # cursors. One Discord could not type is left for next time.
                continue
            cursors.setdefault(int(row.channel_id), {
                "guild_id": guild_id, "last_message_id": fallback_id,
            })
    for channel_id, cursor in cursors.items():
        try:
            settings = await _recovery_channel_settings(
                run, cursor["guild_id"], channel_id
            )
            if not settings.enabled:
                continue
            state = run.state_for(int(cursor["guild_id"]), channel_id)
            missed = await _fetch_missed(run.bot, channel_id, cursor["last_message_id"])
            # Mentions and replies already woke the agent; only the rest is new.
            try:
                engaged = await store.engaged_ids(
                    channel_id, since=time.time() - CATCHUP_MAX_AGE_SECONDS
                )
            except Exception:  # noqa: BLE001 — replaying beats losing messages
                log_exception(
                    logger, "proactive engaged ids unreadable channel=%s", channel_id
                )
                engaged = set()
            missed = [message for message in missed if message.id not in engaged]
            if not missed:
                continue
            state.buffer.extend(missed)
            state.first_at = state.last_at = time.monotonic()
            if run.uses_jev_batching:
                state.buffer_arrivals.extend([state.first_at] * len(missed))
            await run.enqueue_notification(
                cursor["guild_id"],
                recovery_notification(
                    missed=missed,
                    created_at=datetime.now(UTC),
                    channel_id=state.channel_id,
                    channel_name=_notification_channel_name(run.bot, state.channel_id),
                ),
            )
            logger.info(
                "proactive recovery: %d missed messages in channel %s",
                len(missed),
                channel_id,
            )
            while state.buffer:
                remaining = len(state.buffer)
                await _run_producer(state, passive=True)
                if len(state.buffer) >= remaining:
                    break
        except Exception:  # noqa: BLE001 — one channel must not kill recovery
            log_exception(logger, "proactive recovery failed channel=%s", channel_id)


def _redis_text(value) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


async def _wake_for_enabled_channel(
    run: ProactiveRuntime, guild_id: str, channel_id: str
) -> None:
    """Wake the guild agent to get oriented in a channel just switched on."""
    await run.enqueue_notification(
        guild_id,
        channel_enabled_notification(
            created_at=datetime.now(UTC),
            channel_id=channel_id,
            channel_name=_notification_channel_name(run.bot, channel_id),
        ),
    )


async def _apply_channel_enabled_request(
    run: ProactiveRuntime, request: ChannelEnabledRequest
) -> None:
    """Wake the agent for a channel the web switched on, if it still is."""
    age = datetime.now(UTC) - request.created_at
    if age > CHANNEL_ENABLED_MAX_AGE:
        logger.info(
            "dropping stale proactive channel-enabled wake guild=%s channel=%s "
            "age=%ss",
            request.guild_id,
            request.channel_id,
            int(age.total_seconds()),
        )
        return
    service = run.settings_service()
    settings = None
    if service is not None:
        # The web wrote the row; the cached copy may still say off.
        service.invalidate(request.guild_id, request.channel_id)
        settings = await service.get_settings(request.guild_id, request.channel_id)
        if not settings.enabled:
            return  # switched off again before the wake was read
    if settings is not None and getattr(settings, "is_forum", False):
        is_forum = True
    else:
        is_forum = await forum_parents(run.bot).is_forum(request.channel_id)
    if is_forum is None:
        # Unknown: no wake yet. Raising leaves the request pending, so it is
        # reclaimed and tried again until it is too old to matter.
        raise ChannelTypeUnknownError(request.channel_id)
    if is_forum:
        # No orientation wake for a whole forum, and none per post: a post
        # reaches the agent when someone writes in it (#248).
        logger.info(
            "proactive forum switched on without a wake guild=%s forum=%s",
            request.guild_id,
            request.channel_id,
        )
        return
    await _wake_for_enabled_channel(run, request.guild_id, request.channel_id)


async def _apply_control_command(
    run: ProactiveRuntime, command: ControlCommand
) -> None:
    """Apply one worker request to the bot-owned watcher schedule."""
    state = run.state_for(int(command.guild_id), int(command.channel_id))
    now = datetime.now(UTC)
    if command.mode == "active":
        duration = max(1, command.minutes)
        state.active_until = time.monotonic() + duration * 60
        until = now + timedelta(minutes=duration)
        store = run.history_store()
        if store is not None:
            await store.write_active_until(
                int(command.channel_id),
                until_epoch=until.timestamp(),
                ttl_seconds=duration * 60,
            )
    else:
        state.active_until = 0.0
        until = None
        store = run.history_store()
        if store is not None:
            await store.write_active_until(
                int(command.channel_id), until_epoch=0, ttl_seconds=1
            )
    await run.enqueue_notification(
        command.guild_id,
        mode_change_notification(
            mode=command.mode,
            cause="you requested it",
            until=until,
            created_at=now,
            channel_id=command.channel_id,
            channel_name=_notification_channel_name(run.bot, command.channel_id),
        ),
    )


# While this process does not act it reads no commands; one it read but has
# not started stays pending until a consumer that acts reclaims it after
# CONTROL_RECLAIM_MS idle.
CONTROL_IDLE_SECONDS = 1.0
CONTROL_BLOCK_MS = 5_000
CONTROL_RECLAIM_MS = 60_000
# Backoff after a failed Redis read, doubling up to the cap.
CONTROL_RETRY_MIN_SECONDS = 1.0
CONTROL_RETRY_MAX_SECONDS = 30.0


async def _control_loop(run: ProactiveRuntime) -> None:
    """Consume commands for the bot, only while acting.

    Two streams: watcher-control commands emitted by workers
    (:data:`CONTROL_STREAM_KEY`) and channel-enabled wake requests from the
    web (:data:`CHANNEL_ENABLED_STREAM`).

    Delivery is at least once. A command is marked processed (by its
    command_id) and acked only after it was applied, so one reclaimed from a
    process that stopped mid-command is applied if it was not yet marked.
    A process that dies between applying and marking applies it twice: the
    active-window write is idempotent, the agent's mode-change notification
    repeats. A command already running when its process stops acting
    finishes there (``leadership.run_accepted``) rather than being cut off.

    A failed Redis read backs off and retries rather than ending the loop;
    a consumer group deleted underneath it is recreated.
    """
    redis_client = run.bot.d.get("chat_memory_redis")
    if redis_client is None:
        return
    consumer = f"{socket.gethostname()}-{id(run)}"
    groups_ready = False
    backoff = CONTROL_RETRY_MIN_SECONDS
    while True:
        try:
            if not groups_ready:
                await _create_control_groups(redis_client)
                groups_ready = True
            if not leadership.is_acting():
                await asyncio.sleep(CONTROL_IDLE_SECONDS)
                continue
            records = await _read_control_records(redis_client, consumer)
        except RedisError as error:
            if "NOGROUP" in str(error):
                groups_ready = False
            log_exception(
                logger,
                "proactive control read failed; retrying in %ss",
                backoff,
                level=logging.WARNING,
            )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, CONTROL_RETRY_MAX_SECONDS)
            continue
        backoff = CONTROL_RETRY_MIN_SECONDS
        for stream, entries in records or ():
            for stream_id, fields in entries:
                if not leadership.is_acting():
                    break
                await leadership.run_accepted(
                    _process_control_entry(
                        run, redis_client, _redis_text(stream), stream_id, fields
                    )
                )


async def _create_control_groups(redis_client) -> None:
    for stream in CONTROL_STREAMS:
        try:
            await redis_client.xgroup_create(
                stream, CONTROL_GROUP, id="0", mkstream=True
            )
        except Exception as error:  # redis-py has sync/async ResponseError variants
            if "BUSYGROUP" not in str(error):
                raise


async def _read_control_records(redis_client, consumer: str):
    """Entries idle past CONTROL_RECLAIM_MS first, else new ones."""
    for stream in CONTROL_STREAMS:
        reclaimed = await redis_client.xautoclaim(
            stream,
            CONTROL_GROUP,
            consumer,
            CONTROL_RECLAIM_MS,
            "0-0",
            count=20,
        )
        if reclaimed and reclaimed[1]:
            return [(stream, reclaimed[1])]
    return await redis_client.xreadgroup(
        CONTROL_GROUP,
        consumer,
        dict.fromkeys(CONTROL_STREAMS, ">"),
        count=20,
        block=CONTROL_BLOCK_MS,
    )


async def _process_control_entry(
    run: ProactiveRuntime, redis_client, stream: str, stream_id, fields
) -> None:
    try:
        payload = _redis_text(fields.get(b"payload", fields.get("payload")))
        try:
            if stream == CHANNEL_ENABLED_STREAM:
                command = ChannelEnabledRequest.model_validate_json(payload)
                apply = _apply_channel_enabled_request
            else:
                command = ControlCommand.model_validate_json(payload)
                apply = _apply_control_command
        except ValidationError:
            if stream != CHANNEL_ENABLED_STREAM:
                # A worker newer than this bot may send a shape it cannot
                # read yet; leave it pending for a bot that can.
                raise
            # This repo writes both ends of the wake stream, so no bot will
            # ever read this one: drop it rather than reclaim it forever.
            logger.warning(
                "dropping unreadable proactive channel-enabled wake stream_id=%s",
                _redis_text(stream_id),
            )
            await redis_client.xack(stream, CONTROL_GROUP, stream_id)
            await redis_client.xdel(stream, stream_id)
            return
        processed_key = f"{CONTROL_PROCESSED_PREFIX}:{command.command_id}"
        if not await redis_client.exists(processed_key):
            await apply(run, command)
            await redis_client.set(processed_key, "1", ex=7 * 24 * 60 * 60)
        await redis_client.xack(stream, CONTROL_GROUP, stream_id)
        await redis_client.xdel(stream, stream_id)
    except Exception:
        log_exception(
            logger,
            "failed proactive control command stream=%s stream_id=%s",
            stream,
            _redis_text(stream_id),
        )


@plugin.listener(hikari.StartedEvent)
async def on_started(event: hikari.StartedEvent) -> None:
    run = runtime
    if run is not None and run.passive_task is None:
        await run.sync_execution_ownership()
        run.passive_task = asyncio.create_task(_passive_ticker())
        run.recovery_task = asyncio.create_task(_recover_channels(run))
        run.control_task = asyncio.create_task(_control_loop(run))
        run.idle_compaction_task = asyncio.create_task(_idle_compaction_ticker())
        # The loop reads commands only while this process acts; stopping
        # also ends a blocked read. A command already running finishes.
        leadership.on_stop(run.control_task.cancel)


@plugin.command
@lightbulb.command("proactive", "Proactive chat bot for this channel (moderators only)")
@lightbulb.implements(lightbulb.SlashCommandGroup)
async def proactive_group(ctx: lightbulb.Context) -> None:
    pass


NOT_A_FORUM_POST_MESSAGE = (
    "whole_forum only works inside a forum post: it switches the post's "
    "whole forum."
)


async def _set_enabled(
    ctx: lightbulb.Context, enabled: bool, *, whole_forum: bool = False
) -> None:
    if await deny_without_moderator_permissions(ctx, MODERATOR_DENIAL_MESSAGE):
        return
    run = _runtime()
    service = run.settings_service()
    if service is None:
        await ctx.respond(
            "Proactive settings service is unavailable.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return
    channel_id = str(ctx.channel_id)
    if whole_forum:
        forum_id = await forum_parents(run.bot).forum_for(channel_id)
        if forum_id is None:
            await ctx.respond(
                NOT_A_FORUM_POST_MESSAGE, flags=hikari.MessageFlag.EPHEMERAL
            )
            return
        await service.set_enabled(
            str(ctx.guild_id), forum_id, enabled, is_forum=True
        )
        # No wake: the agent meets each post when someone writes in it.
        await ctx.respond(
            f"Proactive bot is now **{'on' if enabled else 'off'}** for this "
            "whole forum. A post switched on or off on its own keeps its "
            "own setting.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return
    # Without whole_forum, a post gets a row of its own, which wins over
    # its forum's (so /proactive off turns off just this post).
    was_enabled = (await service.get_settings(str(ctx.guild_id), channel_id)).enabled
    await service.set_enabled(str(ctx.guild_id), channel_id, enabled)
    if enabled and not was_enabled:
        await _wake_for_enabled_channel(run, str(ctx.guild_id), channel_id)
    await ctx.respond(
        f"Proactive bot is now **{'on' if enabled else 'off'}** in this channel.",
        flags=hikari.MessageFlag.EPHEMERAL,
    )


def _whole_forum_option(command):
    return lightbulb.option(
        "whole_forum",
        "Inside a forum post: apply to the post's whole forum",
        type=bool,
        required=False,
        default=False,
    )(command)


@proactive_group.child
@_whole_forum_option
@lightbulb.command("on", "Enable the proactive bot in this channel")
@lightbulb.implements(lightbulb.SlashSubCommand)
async def proactive_on(ctx: lightbulb.Context) -> None:
    await _set_enabled(ctx, True, whole_forum=bool(ctx.options.whole_forum))


@proactive_group.child
@_whole_forum_option
@lightbulb.command("off", "Disable the proactive bot in this channel")
@lightbulb.implements(lightbulb.SlashSubCommand)
async def proactive_off(ctx: lightbulb.Context) -> None:
    await _set_enabled(ctx, False, whole_forum=bool(ctx.options.whole_forum))


NEW_POSTS_NOT_IN_A_POST_MESSAGE = (
    "Run this inside one of the forum's posts: it sets how the whole "
    "forum's new posts reach the assistant."
)


@proactive_group.child
@lightbulb.option(
    "send",
    "On: each new post goes straight to the assistant. Off: the watcher "
    "decides first",
    type=bool,
    required=True,
)
@lightbulb.command(
    "new_posts",
    "Inside a forum post: send the forum's new posts straight to the assistant",
)
@lightbulb.implements(lightbulb.SlashSubCommand)
async def proactive_new_posts(ctx: lightbulb.Context) -> None:
    if await deny_without_moderator_permissions(ctx, MODERATOR_DENIAL_MESSAGE):
        return
    run = _runtime()
    service = run.settings_service()
    if service is None:
        await ctx.respond(
            "Proactive settings service is unavailable.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return
    forum_id = await forum_parents(run.bot).forum_for(str(ctx.channel_id))
    if forum_id is None:
        await ctx.respond(
            NEW_POSTS_NOT_IN_A_POST_MESSAGE, flags=hikari.MessageFlag.EPHEMERAL
        )
        return
    send = bool(ctx.options.send)
    settings = await service.set_new_posts_to_agent(
        str(ctx.guild_id), forum_id, send
    )
    if send:
        reply = (
            "New posts in this forum now go **straight to the assistant**, "
            "without the watcher deciding first. Replies in a post still go "
            "through the watcher."
        )
    else:
        reply = (
            "New posts in this forum now go through the **watcher** first, "
            "like every other message."
        )
    if not settings.enabled:
        reply += (
            "\n-# The proactive bot is off for this forum, so this only "
            "applies once it's on (`/proactive on whole_forum:True`)."
        )
    await ctx.respond(reply, flags=hikari.MessageFlag.EPHEMERAL)


@proactive_group.child
@lightbulb.command("status", "Show the proactive bot's status for this channel")
@lightbulb.implements(lightbulb.SlashSubCommand)
async def proactive_status(ctx: lightbulb.Context) -> None:
    if await deny_without_moderator_permissions(ctx, MODERATOR_DENIAL_MESSAGE):
        return
    service = _runtime().settings_service()
    if service is None:
        await ctx.respond(
            "Proactive settings service is unavailable.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return
    effective = await _effective_settings(
        _runtime(), service, str(ctx.guild_id), str(ctx.channel_id)
    )
    settings = effective.settings
    store = InstructionStore.from_stored(
        OPERATING_POLICY_BRIEF, settings.watch_addendum
    )
    if store.entries:
        instructions = "\n".join(
            f"• `{e.instruction_id}` (expires {e.expires_at:%H:%M} UTC): {e.text}"
            for e in store.entries
        )
    else:
        instructions = "(none set)"
    state = _runtime().channel_states.get(ctx.channel_id)
    mode = (
        "active"
        if settings.enabled
        and state is not None
        and time.monotonic() < state.active_until
        else "passive"
    )
    parent_kind = "forum" if effective.parent_is_forum else "channel"
    thread_kind = "post" if effective.parent_is_forum else "thread"
    inherited = (
        f" (from this {thread_kind}'s {parent_kind} <#{effective.parent_id}>)"
        if effective.parent_id is not None
        else ""
    )
    if effective.held:
        inherited = (
            f" (its {parent_kind} <#{effective.parent_id}> is on, but the "
            f"agent running this server can't answer "
            f"{'forum posts' if effective.parent_is_forum else 'threads'} yet)"
        )
    new_posts = ""
    if effective.forum_id is not None and getattr(
        settings, "new_posts_to_agent", False
    ):
        new_posts = "New posts in this forum go straight to the assistant.\n"
    await ctx.respond(
        f"Proactive bot: **{'on' if settings.enabled else 'off'}**{inherited} "
        f"(monitoring: {mode})\n"
        f"{new_posts}"
        f"Watch instructions:\n{instructions[:1500]}",
        flags=hikari.MessageFlag.EPHEMERAL,
    )


def load(bot: lightbulb.BotApp) -> None:
    global runtime
    runtime = ProactiveRuntime(bot)
    bot.add_plugin(plugin)


def unload(bot: lightbulb.BotApp) -> None:
    global runtime
    if runtime is not None:
        if runtime.passive_task is not None:
            runtime.passive_task.cancel()
        if runtime.recovery_task is not None:
            runtime.recovery_task.cancel()
        if runtime.control_task is not None:
            runtime.control_task.cancel()
        for state in runtime.channel_states.values():
            if state.timer is not None:
                state.timer.cancel()
            for producer_task in state.producer_tasks:
                producer_task.cancel()
        for state in runtime.guild_states.values():
            if state.consumer_task is not None:
                state.consumer_task.cancel()
    runtime = None
    bot.remove_plugin(plugin)
