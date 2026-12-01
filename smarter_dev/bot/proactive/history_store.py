"""Redis persistence for the proactive agent's cross-wake history.

Mirrors ChatMemory.write_history (the chat bot's working-history store):
the full pydantic-ai message list, JSON-dumped under a per-channel key on
the same Redis the chat memory uses. History keys never expire — the
rolling context IS the agent's extended memory, bounded in size by the
100k-token compaction and in age by two sweeps (``plugins.proactive``).
Idle: every guild-history write stamps the guild in ``IDLE_INDEX_KEY``
(score = epoch seconds of the write), and once a guild's score is older than
the idle window the sweep folds the history to its memory note alone. Age: the
guild's ``AGE_INDEX_KEY`` score is the epoch second the oldest verbatim
message entered the history, read from the messages' own timestamps at every
write (a purge's rewrite included, so it cannot move the clock; a restart
cannot lose it), and the sweep folds a history whose oldest message is near
the 24-hour bound however recently it was written.

A write the wake makes right after its own compaction (note + kept tail,
nothing newer) also flags the guild in ``FRESH_SET_KEY``; any other write
clears it. The index and flag are written before the history, so a failure
between them can only make the sweep act sooner (or with a model call where
it needed none), never leave a history unswept.
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from datetime import timedelta

import pydantic
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter

from smarter_dev.bot.privacy.gate import blank_proactive_messages

CURSOR_TTL_SECONDS = int(timedelta(days=7).total_seconds())
KEY_PREFIX = "proactive"
# Outside the ``proactive:guild-history:*`` pattern the purge scans.
IDLE_INDEX_KEY = f"{KEY_PREFIX}:guild-history-idle"
FRESH_SET_KEY = f"{KEY_PREFIX}:guild-history-fresh"
AGE_INDEX_KEY = f"{KEY_PREFIX}:guild-history-age"
# What a compaction's note opens with (``proactive.agent.MEMORY_NOTE_PREFIX``;
# a test keeps the two equal).
NOTE_PREFIX = "[COMPACTION MEMORY NOTE"


def _decode(value) -> str:
    return value.decode() if isinstance(value, bytes) else value


class HistoryUnreadable(ValueError):
    """Stored history bytes that do not parse. Content-free on purpose."""


def _parse(raw) -> list[ModelMessage]:
    if not raw:
        return []
    try:
        return list(ModelMessagesTypeAdapter.validate_json(raw))
    except (pydantic.ValidationError, ValueError) as error:
        # Never chain the validation error: its text quotes the stored input.
        raise HistoryUnreadable(type(error).__name__) from None


def _as_bytes(value) -> bytes | None:
    if value is None:
        return None
    return value.encode() if isinstance(value, str) else value


def _payload(messages: list[ModelMessage]) -> bytes:
    """The stored form of a history: anyone on the blocked-users list (opted
    out while it was being kept) leaves only the placeholder (#100). A
    purge's rewrites store their own checked output as is."""
    return ModelMessagesTypeAdapter.dump_json(blank_proactive_messages(messages))


def _timestamps(value) -> list[float]:
    """Every ``timestamp`` a serialized message carries, as epoch seconds."""
    found: list[float] = []
    if isinstance(value, dict):
        stamp = value.get("timestamp")
        if isinstance(stamp, str):
            try:
                parsed = datetime.fromisoformat(stamp)
            except ValueError:
                pass
            else:
                found.append(parsed.timestamp())
        for key, child in value.items():
            if key != "timestamp":
                found += _timestamps(child)
    elif isinstance(value, list):
        for child in value:
            found += _timestamps(child)
    return found


def _is_note_message(message) -> bool:
    parts = message.get("parts") if isinstance(message, dict) else None
    return (
        isinstance(parts, list)
        and bool(parts)
        and isinstance(parts[0], dict)
        and parts[0].get("part_kind") == "user-prompt"
        and isinstance(parts[0].get("content"), str)
        and parts[0]["content"].startswith(NOTE_PREFIX)
    )


def oldest_verbatim_at(payload: bytes | str | list | None) -> float | None:
    """Epoch seconds the oldest verbatim message entered a stored history.

    Read from the messages' own timestamps, so there is no bookkeeping to
    lose: a kept tail keeps the times it had. The memory note pair at the head
    is the agent's own summary, not verbatim. None when nothing else is left,
    no message is dated, or the bytes do not parse.
    """
    if isinstance(payload, list):
        history = payload
    else:
        try:
            history = json.loads(payload) if payload else []
        except ValueError:
            return None
    if not isinstance(history, list):
        return None
    start = 2 if history and _is_note_message(history[0]) else 0
    for message in history[start:]:
        stamps = _timestamps(message)
        if stamps:
            return min(stamps)
    return None


class ProactiveHistoryStore:
    """Agent history and recovery cursors on the shared chat-memory Redis."""

    def __init__(self, redis_client):
        self._redis = redis_client

    @staticmethod
    def _history_key(channel_id: int) -> str:
        return f"{KEY_PREFIX}:{channel_id}:history"

    @staticmethod
    def _guild_history_key(guild_id: int) -> str:
        return f"{KEY_PREFIX}:guild-history:{guild_id}"

    async def read(self, channel_id: int) -> list[ModelMessage]:
        """The stored history; [] when absent. Raises ``HistoryUnreadable``
        when the bytes do not parse: unreadable is not empty, and the caller
        must not write over it (it may be memory a purge still has to see)."""
        return _parse(await self._redis.get(self._history_key(channel_id)))

    async def read_raw(self, channel_id: int) -> bytes | None:
        """The stored bytes, unparsed (a purge must tell unreadable from
        empty, and never discard either)."""
        return _as_bytes(await self._redis.get(self._history_key(channel_id)))

    async def read_guild_raw(self, guild_id: int) -> bytes | None:
        return _as_bytes(await self._redis.get(self._guild_history_key(guild_id)))

    async def write(self, channel_id: int, messages: list[ModelMessage]) -> None:
        payload = _payload(messages)
        await self._redis.set(self._history_key(channel_id), payload)

    async def rewrite(self, channel_id: int, messages: list[ModelMessage]) -> None:
        """Replace a legacy channel history only while it still exists, so a
        purge that read it before the sweep deleted it cannot bring it back."""
        payload = ModelMessagesTypeAdapter.dump_json(messages)
        await self._redis.set(self._history_key(channel_id), payload, xx=True)

    async def read_guild(self, guild_id: int) -> list[ModelMessage]:
        """Like ``read``: [] when absent, ``HistoryUnreadable`` when the
        stored bytes do not parse."""
        return _parse(await self._redis.get(self._guild_history_key(guild_id)))

    async def write_guild(
        self,
        guild_id: int,
        messages: list[ModelMessage],
        *,
        freshly_compacted: bool = False,
        keep_clock: bool = False,
    ) -> None:
        """Store the guild history and restart its idle clock.

        ``freshly_compacted`` marks a history that is exactly a compaction's
        output (note + kept tail); any write without it clears the mark.
        ``keep_clock`` (a privacy purge's rewrite) leaves the idle clock and
        the mark as they were: a purge is not activity, and must not extend
        how long the rest of the history stays verbatim.
        """
        member = str(guild_id)
        if keep_clock:
            # A purge's rewrite: its own checked output, stored as it is.
            payload = ModelMessagesTypeAdapter.dump_json(messages)
            await self._index_age(guild_id, payload)
            await self._redis.zadd(IDLE_INDEX_KEY, {member: time.time()}, nx=True)
            await self._redis.set(self._guild_history_key(guild_id), payload)
            return
        payload = _payload(messages)
        await self._index_age(guild_id, payload)
        await self._redis.zadd(IDLE_INDEX_KEY, {member: time.time()})
        if freshly_compacted:
            await self._redis.sadd(FRESH_SET_KEY, member)
        else:
            await self._redis.srem(FRESH_SET_KEY, member)
        await self._redis.set(self._guild_history_key(guild_id), payload)

    async def write_guild_idle_compacted(
        self, guild_id: int, messages: list[ModelMessage]
    ) -> None:
        """Store the idle sweep's summary-only history. It holds nothing
        verbatim, so the guild leaves both indexes until its next write."""
        payload = _payload(messages)
        await self._redis.set(self._guild_history_key(guild_id), payload)
        await self.forget_idle(guild_id)
        await self.set_age(guild_id, None)

    async def delete_guild(self, guild_id: int) -> None:
        """Drop the guild history and its idle and age state."""
        await self._redis.delete(self._guild_history_key(guild_id))
        await self.forget_idle(guild_id)
        await self.set_age(guild_id, None)

    async def forget_idle(self, guild_id: int) -> None:
        member = str(guild_id)
        await self._redis.srem(FRESH_SET_KEY, member)
        await self._redis.zrem(IDLE_INDEX_KEY, member)

    async def _index_age(self, guild_id: int, payload: bytes) -> None:
        """Set the guild's verbatim-age entry from the bytes about to be
        stored. Before the history, like the idle index: a failure between
        them can only make the sweep look sooner, and the sweep reads the
        stored history before it acts."""
        await self.set_age(guild_id, oldest_verbatim_at(payload))

    async def set_age(self, guild_id: int, oldest: float | None) -> None:
        member = str(guild_id)
        if oldest is None:
            await self._redis.zrem(AGE_INDEX_KEY, member)
        else:
            await self._redis.zadd(AGE_INDEX_KEY, {member: oldest})

    async def aged_guild_ids(self, *, oldest_before: float) -> list[int]:
        """Guilds whose oldest verbatim message entered before the cutoff."""
        members = await self._redis.zrangebyscore(
            AGE_INDEX_KEY, "-inf", oldest_before
        )
        return [int(_decode(member)) for member in members]

    async def guild_age(self, guild_id: int) -> float | None:
        return await self._redis.zscore(AGE_INDEX_KEY, str(guild_id))

    async def idle_guild_ids(self, *, written_before: float) -> list[int]:
        """Guilds whose history was last written before ``written_before``."""
        members = await self._redis.zrangebyscore(
            IDLE_INDEX_KEY, "-inf", written_before
        )
        return [int(_decode(member)) for member in members]

    async def guild_idle_state(self, guild_id: int) -> tuple[float | None, bool]:
        """(epoch of the last write or None if unindexed, fresh flag)."""
        member = str(guild_id)
        written_at = await self._redis.zscore(IDLE_INDEX_KEY, member)
        fresh = bool(await self._redis.sismember(FRESH_SET_KEY, member))
        return written_at, fresh

    async def index_unindexed_guild_histories(self, *, now: float) -> int:
        """Start the idle clock, at ``now``, for guild histories written
        before the index existed (or by anything that skipped it)."""
        added = 0
        async for key in self._redis.scan_iter(
            match=f"{KEY_PREFIX}:guild-history:*"
        ):
            guild_id = _decode(key).rsplit(":", 1)[-1]
            if guild_id.isdigit():
                added += await self._redis.zadd(
                    IDLE_INDEX_KEY, {guild_id: now}, nx=True
                )
        return added

    async def index_guild_ages(self) -> int:
        """Index the verbatim age of every guild history the age index does
        not hold (written before it existed, or lost with Redis's state)."""
        added = 0
        async for key in self._redis.scan_iter(
            match=f"{KEY_PREFIX}:guild-history:*"
        ):
            guild_id = _decode(key).rsplit(":", 1)[-1]
            if not guild_id.isdigit():
                continue
            if await self._redis.zscore(AGE_INDEX_KEY, guild_id) is not None:
                continue
            oldest = oldest_verbatim_at(await self._redis.get(key))
            if oldest is not None:
                await self.set_age(int(guild_id), oldest)
                added += 1
        return added

    async def delete_legacy_channel_histories(self) -> int:
        """Delete every per-channel ``proactive:{channel}:history`` key.

        Nothing has written them since the history moved to one key per
        guild, and they carry verbatim text with no age bound. The pattern
        also matches the worker's ``proactive:v1:{guild:g}:history``; only a
        numeric middle part (a channel id) is deleted."""
        deleted = 0
        async for key in self._redis.scan_iter(match=f"{KEY_PREFIX}:*:history"):
            parts = _decode(key).split(":")
            if len(parts) == 3 and parts[1].isdigit():
                deleted += await self._redis.delete(key)
        return deleted

    async def clear(self, channel_id: int) -> None:
        await self._redis.delete(self._history_key(channel_id))

    # -- active-ingest window (survives restarts) --

    @staticmethod
    def _active_until_key(channel_id: int) -> str:
        return f"{KEY_PREFIX}:{channel_id}:active-until"

    async def read_active_until(self, channel_id: int) -> float | None:
        """Wall-clock epoch when the channel's active window ends."""
        raw = await self._redis.get(self._active_until_key(channel_id))
        if not raw:
            return None
        try:
            return float(_decode(raw))
        except ValueError:
            return None

    async def write_active_until(
        self, channel_id: int, *, until_epoch: float, ttl_seconds: int
    ) -> None:
        await self._redis.set(
            self._active_until_key(channel_id),
            str(until_epoch),
            ex=ttl_seconds,
        )

    # -- last-processed cursor (restart recovery) --

    @staticmethod
    def _cursor_key(channel_id: int) -> str:
        return f"{KEY_PREFIX}:{channel_id}:cursor"

    async def read_cursor(self, channel_id: int) -> dict | None:
        raw = await self._redis.get(self._cursor_key(channel_id))
        if not raw:
            return None
        try:
            return json.loads(_decode(raw))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None

    async def write_cursor(
        self, channel_id: int, *, guild_id: str, last_message_id: str
    ) -> None:
        await self._redis.set(
            self._cursor_key(channel_id),
            json.dumps({"guild_id": guild_id, "last_message_id": last_message_id}),
            ex=CURSOR_TTL_SECONDS,
        )

    # -- engaged messages (restart recovery) --
    #
    # A mention or reply wakes the agent at once, but the watcher reviews it,
    # and moves the cursor, only with its batch, minutes later. Restart
    # recovery skips the ids recorded here so it never replays a message the
    # agent was already woken for. The cursor itself cannot jump to such a
    # message: earlier ones in the batch are still unreviewed.

    @staticmethod
    def _engaged_key(channel_id: int) -> str:
        return f"{KEY_PREFIX}:{channel_id}:engaged"

    async def mark_engaged(
        self, channel_id: int, message_id: str, *, ttl_seconds: int
    ) -> None:
        key = self._engaged_key(channel_id)
        now = time.time()
        await self._redis.zadd(key, {message_id: now})
        await self._redis.zremrangebyscore(key, "-inf", now - ttl_seconds)
        await self._redis.expire(key, ttl_seconds)

    async def engaged_ids(self, channel_id: int, *, since: float) -> set[str]:
        """Ids recorded by ``mark_engaged`` at or after epoch ``since``."""
        members = await self._redis.zrangebyscore(
            self._engaged_key(channel_id), since, "+inf"
        )
        return {_decode(member) for member in members}

    async def cursor_channel_ids(self) -> list[int]:
        """Channels with a stored cursor — the restart-recovery scan set."""
        channel_ids = []
        async for key in self._redis.scan_iter(
            match=f"{KEY_PREFIX}:*:cursor"
        ):
            middle = _decode(key).split(":")[1]
            if middle.isdigit():
                channel_ids.append(int(middle))
        return sorted(channel_ids)
