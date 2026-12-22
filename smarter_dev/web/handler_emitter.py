"""Discord REST emitter for the worker tier.

The handler runtime runs in the agent-worker process, which has no gateway
connection — so it emits to Discord over the REST API with the bot token. This
is the *only* way a handler reaches a channel; the sandboxed script can call it
solely through the metered external functions in
:mod:`smarter_dev.web.handler_runtime`.

Kept deliberately small: send a message, edit a bot-authored message, add a
reaction, rename a channel. A member's channel handler posts as Qubit where the
chat bot does (``sends_as_qubit``); reads, and everything an admin handler does,
stay on the existing bot. Request plumbing lives in
:mod:`smarter_dev.web.discord_rest`, shared with ``AdminActor``.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from typing import ClassVar
from urllib.parse import quote

import httpx

from smarter_dev.shared.guild_event_log import (
    BOT_DM_KIND,
    BOT_MESSAGE_KIND,
    bot_message_event,
)
from smarter_dev.shared.qubit import usable_token
from smarter_dev.web.discord_rest import DiscordBotClient, DiscordRestError
from smarter_dev.web.guild_event_recorder import record_guild_event

logger = logging.getLogger(__name__)

_MESSAGE_MAX = 2000
# Discord's hard channel-name length limit; a longer rename is rejected by REST.
_CHANNEL_NAME_MAX = 100
# Discord message flag: suppress auto-generated link-preview embeds. Handler
# output is often a list of links (e.g. a news digest); without this each URL
# explodes into a large preview card, flooding the channel.
_SUPPRESS_EMBEDS = 1 << 2

# A user's DM channel id never changes, so the open is cached bot-wide (below)
# for a week rather than re-paid per fire.
DM_CHANNEL_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60
# Discord's "You are opening direct messages too fast." rail: a transient
# throttle on the open, not a closed door.
_DM_OPEN_THROTTLED_CODE = 40003
# How long to wait before the single retry of a throttled DM-channel open.
DM_OPEN_RETRY_DELAY_SECONDS = 1.0

# Module-level indirection so tests can swap in a recorder and never sleep.
_sleep = asyncio.sleep


def dm_channel_cache_key(user_id: str) -> str:
    """Redis key holding a user's opened DM channel id."""
    return f"hdm:chan:{user_id}"


def _decoded(value: Any) -> str:
    """A Redis value as text; clients hand back bytes or str by config."""
    return value.decode() if isinstance(value, bytes) else str(value)


def _is_dm_open_throttle(error: DiscordRestError) -> bool:
    """True for Discord's transient "opening DMs too fast" 400 (code 40003)."""
    return error.status_code == 400 and error.error_code == _DM_OPEN_THROTTLED_CODE


def _allowed_mentions(ping_role_id: str | None = None) -> dict:
    """Mention rail applied to every content-posting emit.

    Discord's default parses EVERYTHING, so an un-suppressed send that echoes
    user content could ping ``@everyone``/``@here`` or any role. Parsing only
    ``users`` keeps a moderation handler able to ping the offending user by id
    while stripping mass pings. An explicit ``ping_role_id`` (admin escalation
    only) re-adds exactly that one role.
    """
    if ping_role_id is not None:
        return {"parse": ["users"], "roles": [str(ping_role_id)]}
    return {"parse": ["users"]}

# Merged active + recently-archived thread list is capped so a script can't
# fan a single read into an unbounded page of threads.
_THREAD_LIST_MAX = 50
# Discord channel ``type`` values that identify a thread (announcement,
# public, private). Anything else is a regular channel with no parent thread.
_THREAD_CHANNEL_TYPES = (10, 11, 12)
# Discord channel ``type`` for a standalone public thread created via
# POST /channels/{id}/threads (no starter message).
_PUBLIC_THREAD_TYPE = 11
_PRIVATE_THREAD_TYPE = 12

# Discord's ``GET /guilds/{id}/members`` returns at most 1000 rows per page,
# paged by an ``after`` snowflake cursor. The role filter has no server-side
# support, so get_role_members pages the full membership and filters host-side.
_MEMBER_PAGE_LIMIT = 1000
# Hard cap on get_role_members matches (spec E5). Holding-role populations are
# small, so this is a rail against a runaway read, not a real constraint.
_ROLE_MEMBERS_MAX = 200
# A Discord snowflake encodes its creation time in the high bits (ms since the
# Discord epoch), so a member's account-creation time needs no extra REST call.
_DISCORD_EPOCH_MS = 1420070400000


def _snowflake_created_at(snowflake_id: str) -> str | None:
    """ISO-8601 UTC account-creation time from a Discord snowflake, None if bad."""
    try:
        ms = (int(snowflake_id) >> 22) + _DISCORD_EPOCH_MS
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def _role_member_summary(member: dict) -> dict:
    """Flatten a raw Discord guild-member object into the get_role_members shape.

    ``display_name`` mirrors the gateway contexts' precedence (guild nick, then
    the account's global display name, then the raw username). ``has_custom_avatar``
    is true when the member set either a per-guild or account avatar.
    """
    user = member.get("user") or {}
    user_id = str(user.get("id", ""))
    return {
        "member_id": user_id,
        "display_name": (
            member.get("nick") or user.get("global_name") or user.get("username")
        ),
        "username": user.get("username"),
        "joined_at": member.get("joined_at"),
        "account_created_at": _snowflake_created_at(user_id),
        "has_custom_avatar": bool(user.get("avatar") or member.get("avatar")),
        "pending": bool(member.get("pending", False)),
    }


class DiscordEmitError(DiscordRestError):
    """A Discord REST emit failed."""


def _thread_summary(thread: dict, tag_names_by_id: dict[str, str]) -> dict:
    """Flatten a raw Discord thread object into the scripting-surface shape."""
    metadata = thread.get("thread_metadata") or {}
    applied_tag_ids = thread.get("applied_tags") or []
    return {
        "thread_id": str(thread.get("id", "")),
        "name": thread.get("name", ""),
        "created_at": metadata.get("create_timestamp", ""),
        "archived": bool(metadata.get("archived", False)),
        "locked": bool(metadata.get("locked", False)),
        "owner_id": str(thread.get("owner_id", "")),
        "message_count": int(thread.get("message_count", 0)),
        "applied_tag_names": [
            tag_names_by_id[str(tag_id)]
            for tag_id in applied_tag_ids
            if str(tag_id) in tag_names_by_id
        ],
    }


@dataclass(kw_only=True)
class DiscordEmitter(DiscordBotClient):
    """Minimal bot-token REST emitter used by handler executions."""

    # The active-threads endpoint is guild-scoped, so the emitter carries the
    # fire's guild. Defaulted so existing callers that only send messages /
    # reactions keep constructing with ``bot_token`` alone; ``list_threads``
    # requires the runtime to pass the real guild id.
    guild_id: str = ""
    # Optional redis.asyncio client backing the bot-wide DM-channel cache (see
    # ``_resolve_dm_channel``). Defaulted to None so message-only constructions
    # (scripts/announce.py, tests) keep working with no cache at all.
    redis: Any | None = None
    # Whether messages, reactions, threads and forum posts go out as Qubit.
    sends_as_qubit: bool = False
    # Threads only a moderator may post in. Qubit is none, so they stay with
    # the existing bot.
    _moderator_threads: set[str] = field(default_factory=set)
    # Per-fire cache of user_id -> opened DM channel id, so repeated relay
    # replies to one user (send_dm) open the channel once. One emitter is built
    # per fire in admin_handlers_jobs, so this is naturally fire-scoped; the
    # Redis layer below spans fires.
    _dm_channel_cache: dict[str, str] = field(default_factory=dict)

    user_agent: ClassVar[str] = "SmarterDev-Handlers/1.0"
    error_type: ClassVar[type[DiscordRestError]] = DiscordEmitError

    async def _emit(
        self,
        method: str,
        endpoint: str,
        *,
        channel_id: str,
        needs_moderator: bool = False,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send something members see: as Qubit when this emitter does.

        A failed Qubit send is logged at ERROR and raised, never sent by the
        existing bot instead. A 404 is not logged: the target is gone, which
        says nothing about Qubit. Never the message text or Discord's words.
        """
        if (
            not self.sends_as_qubit
            or needs_moderator
            or channel_id in self._moderator_threads
        ):
            return await self._request(method, endpoint, **kwargs)
        try:
            token = usable_token()
            if token is None:
                raise DiscordEmitError("Qubit has no usable token")
            return await self._request(
                method, endpoint, headers={"Authorization": f"Bot {token}"}, **kwargs
            )
        except Exception as error:
            status = getattr(error, "status_code", None)
            if status != 404:
                logger.error(
                    "Qubit send failed feature=handler channel=%s status=%s error=%s",
                    channel_id,
                    status,
                    type(error).__name__,
                )
            raise

    async def create_message(
        self,
        channel_id: str,
        content: str,
        ping_role_id: str | None = None,
        tolerate_missing_target: bool = False,
    ) -> str | bool:
        """Post a message to a channel; return the new message id.

        Link-preview embeds are suppressed so a handler that posts URLs doesn't
        flood the channel with large preview cards. Mass mentions are suppressed
        by default (only user mentions parse); ``ping_role_id`` re-allows exactly
        one role, for admin mod-escalation sends.

        ``tolerate_missing_target`` is set by the runtime ONLY for an explicit
        cross-channel/thread target (a channel the script chose, e.g. a DM-relay
        forum post): a 403 (lost access) or 404 (deleted channel/thread) then
        returns ``False`` — an *expected* outcome the relay script branches to ❌
        on — instead of raising, mirroring ``send_dm``. It defaults False so a
        home-channel send (the handler's own vanished channel is an
        infrastructure failure) still raises. Any other status always raises.
        """
        payload = {
            "content": content[:_MESSAGE_MAX],
            "flags": _SUPPRESS_EMBEDS,
            "allowed_mentions": _allowed_mentions(ping_role_id),
        }
        try:
            response = await self._emit(
                "POST",
                f"/channels/{channel_id}/messages",
                channel_id=channel_id,
                json=payload,
            )
        except DiscordEmitError as error:
            if tolerate_missing_target and error.status_code in (403, 404):
                return False
            raise
        await self._remember_send(
            summary=content, kind=BOT_MESSAGE_KIND, channel_id=channel_id
        )
        return str(response.json().get("id", ""))

    async def send_dm(self, user_id: str, content: str) -> str | bool:
        """DM a user; return the new message id, or ``False`` on a closed door.

        Resolves (opening if needed) the user's DM channel via
        ``POST /users/@me/channels`` — cached per fire and, when this emitter
        has a ``redis``, bot-wide (see ``_resolve_dm_channel``) — then posts
        with the same truncation, embed suppression, and mention rail as
        ``create_message``.

        Returns ``False`` on 403 (DMs closed / no mutual guild), 404 (unknown
        user), or a DM-channel open that Discord throttled twice (code 40003,
        retried once by ``_open_dm_channel``): these are *expected* outcomes
        the relay script branches to ❌ on, not infrastructure failures. A DM is
        best-effort by contract, and a throttled open means concurrent fires
        raced for the same user — the sending fire must not fail for it, least
        of all after its public side effects already landed. Everything else,
        including any other 400, raises (fail fast).
        """
        try:
            channel_id = await self._resolve_dm_channel(user_id)
            payload = {
                "content": content[:_MESSAGE_MAX],
                "flags": _SUPPRESS_EMBEDS,
                "allowed_mentions": _allowed_mentions(),
            }
            response = await self._request(
                "POST", f"/channels/{channel_id}/messages", json=payload
            )
        except DiscordEmitError as error:
            if error.status_code in (403, 404) or _is_dm_open_throttle(error):
                return False
            raise
        # The purpose of the DM, never its body: the bot may recall that it wrote
        # to someone, not what it said to them privately.
        await self._remember_send(
            summary=f"a handler message to user {user_id}",
            kind=BOT_DM_KIND,
            target_user_id=str(user_id),
        )
        return str(response.json().get("id", ""))

    async def _remember_send(
        self,
        *,
        summary: str,
        kind: str,
        channel_id: str | None = None,
        target_user_id: str | None = None,
    ) -> None:
        """Note a delivered handler send in the guild's short-term event log.

        The chat agent reads that log to own what its account did this hour, so
        a handler's message is as much "something the bot said" as one of its
        own replies. A no-op for an emitter built without a guild (the
        message-only construction): an event with no guild has nowhere to live.
        """
        if not self.guild_id:
            return
        await record_guild_event(
            bot_message_event(
                guild_id=self.guild_id,
                summary=summary,
                kind=kind,
                channel_id=channel_id,
                source="handler",
                target_user_id=target_user_id,
            )
        )

    async def _resolve_dm_channel(self, user_id: str) -> str:
        """The user's DM channel id: per-fire dict, then Redis, then an open.

        The Redis layer is bot-wide on purpose. A DM channel id is stable per
        user forever, yet a per-fire-only cache re-opens it on every single
        fire — which is what tripped Discord's open-DM throttle (400 / code
        40003) when two fires of one handler DM'd the same user ~100 ms apart.
        Caching the id across fires for :data:`DM_CHANNEL_CACHE_TTL_SECONDS`
        means the second fire never issues the open at all. With ``redis``
        unset this behaves exactly as before: per-fire caching only.
        """
        cached = self._dm_channel_cache.get(user_id)
        if cached is not None:
            return cached
        stored = await self._stored_dm_channel(user_id)
        if stored is not None:
            self._dm_channel_cache[user_id] = stored
            return stored
        channel_id = await self._open_dm_channel(user_id)
        if self.redis is not None:
            await self.redis.set(
                dm_channel_cache_key(user_id),
                channel_id,
                ex=DM_CHANNEL_CACHE_TTL_SECONDS,
            )
        self._dm_channel_cache[user_id] = channel_id
        return channel_id

    async def _stored_dm_channel(self, user_id: str) -> str | None:
        """The bot-wide cached DM channel id, or ``None`` without one/redis."""
        if self.redis is None:
            return None
        stored = await self.redis.get(dm_channel_cache_key(user_id))
        return _decoded(stored) if stored else None

    async def _open_dm_channel(self, user_id: str) -> str:
        """Open the user's DM channel, riding out one throttle refusal.

        Code 40003 is Discord rate-limiting DM opens rather than refusing this
        user, so it is retried exactly once after
        :data:`DM_OPEN_RETRY_DELAY_SECONDS`. A throttle almost always means a
        concurrent fire is opening the same channel, so the bot-wide cache is
        re-checked after the wait: if that fire has since stored the id, the
        retry never touches Discord. A second 40003 propagates and ``send_dm``
        turns it into a best-effort ``False``.
        """
        try:
            return await self._post_dm_open(user_id)
        except DiscordEmitError as error:
            if not _is_dm_open_throttle(error):
                raise
        await _sleep(DM_OPEN_RETRY_DELAY_SECONDS)
        stored = await self._stored_dm_channel(user_id)
        if stored is not None:
            return stored
        return await self._post_dm_open(user_id)

    async def _post_dm_open(self, user_id: str) -> str:
        response = await self._request(
            "POST", "/users/@me/channels", json={"recipient_id": user_id}
        )
        return str(response.json().get("id", ""))

    async def edit_message(
        self, channel_id: str, message_id: str, content: str
    ) -> str:
        """Edit a bot-authored message in place; return the message id.

        Discord REST only permits editing the bot's OWN messages, so
        bot-authored-only is enforced by the API (403 otherwise) — no ownership
        bookkeeping needed on our side. The same embed- and mention-suppression
        rails as ``create_message`` apply, so a maintained post can't start
        pinging when its content is re-rendered.
        """
        payload = {
            "content": content[:_MESSAGE_MAX],
            "flags": _SUPPRESS_EMBEDS,
            "allowed_mentions": _allowed_mentions(),
        }
        response = await self._request(
            "PATCH", f"/channels/{channel_id}/messages/{message_id}", json=payload
        )
        return str(response.json().get("id", ""))

    async def rename_channel(self, channel_id: str, name: str) -> bool:
        """Rename a channel; return True. Raises on any failure.

        ``PATCH /channels/{id}`` with ``{"name": name[:100]}`` (Discord's channel
        name limit). Discord hard-limits renames to 2 per 10 min per channel and
        missing MANAGE_CHANNELS surfaces as a REST error — both error the fire
        loudly rather than silently no-op.
        """
        await self._request(
            "PATCH", f"/channels/{channel_id}", json={"name": name[:_CHANNEL_NAME_MAX]}
        )
        return True

    async def add_reaction(self, channel_id: str, message_id: str, emoji: str) -> bool:
        """React to a message. ``emoji`` is ``name:id`` for custom, else unicode.

        Returns ``False`` on 403/404 (message or channel gone, or reactions
        blocked) — a reaction is a best-effort signal, and its target vanishing
        mid-fire is an expected outcome, not an infrastructure failure (same
        contract as ``send_dm``). Everything else raises (fail fast).
        """
        cleaned = emoji.strip().lstrip("<").rstrip(">")
        encoded = quote(cleaned, safe="")
        try:
            await self._emit(
                "PUT",
                f"/channels/{channel_id}/messages/{message_id}/reactions/{encoded}/@me",
                channel_id=channel_id,
            )
        except DiscordEmitError as error:
            if error.status_code in (403, 404):
                return False
            raise
        return True

    async def list_threads(self, channel_id: str, limit: int = 50) -> list[dict]:
        """Active + recently-archived threads/posts of ``channel_id``.

        The guild active-threads list is filtered to this parent channel and
        merged (active first) with the channel's public archived threads under
        a hard 50-entry cap. Forum tag ids are resolved to names via the
        parent channel's ``available_tags`` only when a listed thread carries
        tags. A 404 (gone channel) is an informational empty read; any other
        failure raises.
        """
        try:
            active_response = await self._request(
                "GET", f"/guilds/{self.guild_id}/threads/active"
            )
            archived_response = await self._request(
                "GET",
                f"/channels/{channel_id}/threads/archived/public",
                params={"limit": limit},
            )
        except DiscordEmitError as error:
            if error.status_code == 404:
                return []
            raise
        active_threads = [
            thread
            for thread in active_response.json().get("threads", [])
            if str(thread.get("parent_id", "")) == channel_id
        ]
        archived_threads = archived_response.json().get("threads", [])
        merged = (active_threads + archived_threads)[:_THREAD_LIST_MAX]
        tag_names_by_id = await self._forum_tag_names(channel_id, merged)
        return [_thread_summary(thread, tag_names_by_id) for thread in merged]

    async def _forum_tag_names(
        self, channel_id: str, threads: list[dict]
    ) -> dict[str, str]:
        """Map available forum tag id -> name, or ``{}`` when no thread has tags."""
        if not any(thread.get("applied_tags") for thread in threads):
            return {}
        channel = await self._request("GET", f"/channels/{channel_id}")
        return {
            str(tag["id"]): tag.get("name", "")
            for tag in channel.json().get("available_tags", [])
        }

    async def create_thread(
        self, channel_id: str, name: str, message_id: str | None = None
    ) -> str:
        """Create a thread; return its id. Raises on any failure.

        With ``message_id`` the thread hangs off that message; without it a
        standalone public thread is created.
        """
        if message_id is not None:
            endpoint = f"/channels/{channel_id}/messages/{message_id}/threads"
            payload: dict = {"name": name}
        else:
            endpoint = f"/channels/{channel_id}/threads"
            payload = {"name": name, "type": _PUBLIC_THREAD_TYPE}
        response = await self._emit(
            "POST", endpoint, channel_id=channel_id, json=payload
        )
        return str(response.json().get("id", ""))

    async def create_post(
        self,
        channel_id: str,
        title: str,
        content: str,
        tag_names: list[str] | None = None,
    ) -> str:
        """Create a forum post; return its thread id. Raises on any failure.

        ``tag_names`` are resolved against the forum's ``available_tags``; an
        unknown name raises ``ValueError`` listing the valid names (fail fast).
        """
        payload: dict = {
            "name": title,
            "message": {"content": content, "allowed_mentions": _allowed_mentions()},
        }
        needs_moderator = False
        if tag_names:
            channel = await self._request("GET", f"/channels/{channel_id}")
            available = channel.json().get("available_tags", [])
            id_by_name = {tag.get("name", ""): str(tag["id"]) for tag in available}
            # A "moderated" tag is one only a moderator may apply.
            needs_moderator = any(
                tag.get("moderated") and tag.get("name", "") in tag_names
                for tag in available
            )
            unknown = [name for name in tag_names if name not in id_by_name]
            if unknown:
                valid = ", ".join(sorted(id_by_name)) or "(none)"
                raise ValueError(
                    f"unknown forum tag(s): {', '.join(unknown)}. valid tags: {valid}"
                )
            payload["applied_tags"] = [id_by_name[name] for name in tag_names]
        response = await self._emit(
            "POST",
            f"/channels/{channel_id}/threads",
            channel_id=channel_id,
            needs_moderator=needs_moderator,
            json=payload,
        )
        return str(response.json().get("id", ""))

    async def get_guild_member_count(self) -> int:
        """Approximate total member count of this fire's guild.

        ``GET /guilds/{guild_id}?with_counts=true`` -> ``approximate_member_count``
        (Discord's lazily-updated figure, fine for a coarse ``1.2k`` display). No
        gateway intent or member cache needed. A REST error propagates and errors
        the fire — never a silent 0.
        """
        response = await self._request(
            "GET", f"/guilds/{self.guild_id}", params={"with_counts": "true"}
        )
        return int(response.json()["approximate_member_count"])

    async def get_role_members(self, role_id: str) -> list[dict]:
        """Members currently holding ``role_id`` in this fire's guild.

        Discord's member-list endpoint has no server-side role filter, so this
        pages ``GET /guilds/{gid}/members`` (1000/page, ``after`` cursor on the
        last user id) and filters by role host-side, stopping at the first
        ``_ROLE_MEMBERS_MAX`` matches (spec E5 hard cap) or when a page comes
        back empty (the membership is exhausted). Each match is flattened to the
        ``_role_member_summary`` shape. A REST error propagates and errors the
        fire (never a silent partial list).
        """
        role = str(role_id)
        matches: list[dict] = []
        after = "0"
        while len(matches) < _ROLE_MEMBERS_MAX:
            response = await self._request(
                "GET",
                f"/guilds/{self.guild_id}/members",
                params={"limit": _MEMBER_PAGE_LIMIT, "after": after},
            )
            page = response.json()
            if not page:
                break
            for member in page:
                if role in [str(rid) for rid in member.get("roles", [])]:
                    matches.append(_role_member_summary(member))
                    if len(matches) >= _ROLE_MEMBERS_MAX:
                        break
            last_id = str((page[-1].get("user") or {}).get("id", ""))
            # Guard against a non-advancing cursor so a malformed page can't loop.
            if not last_id or last_id == after:
                break
            after = last_id
        return matches

    async def get_channel_guild_id(self, channel_id: str) -> str | None:
        """Guild id that owns ``channel_id``, or ``None`` when gone/not a guild
        channel.

        Supports the admin ``list_threads`` guild-scope rail: a guild-wide admin
        handler (empty ``channel_ids``) may only read a channel that belongs to
        its own guild, so a foreign-guild channel id can't leak archived threads.
        A 404 (gone channel) returns ``None``; any other failure raises.
        """
        try:
            response = await self._request("GET", f"/channels/{channel_id}")
        except DiscordEmitError as error:
            if error.status_code == 404:
                return None
            raise
        guild_id = response.json().get("guild_id")
        return str(guild_id) if guild_id else None

    async def get_thread_parent_id(self, thread_id: str) -> str | None:
        """Parent channel id of ``thread_id`` when it is a thread, else ``None``.

        Supports the runtime's home-channel-thread send check, which runs before
        every send to a thread, and notes a locked or private one for ``_emit``:
        Discord lets only moderators post there. A 404 (gone
        channel) returns ``None``; a non-thread channel returns ``None``; any
        other failure raises.
        """
        try:
            response = await self._request("GET", f"/channels/{thread_id}")
        except DiscordEmitError as error:
            if error.status_code == 404:
                return None
            raise
        channel = response.json()
        if channel.get("type") not in _THREAD_CHANNEL_TYPES:
            return None
        locked = (channel.get("thread_metadata") or {}).get("locked")
        if locked or channel.get("type") == _PRIVATE_THREAD_TYPE:
            self._moderator_threads.add(thread_id)
        parent_id = channel.get("parent_id")
        return str(parent_id) if parent_id else None
