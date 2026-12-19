"""The blocked-users list: whose Discord messages never reach a model.

The web app owns the list (``GET /api/privacy/blocked-users``); a privacy
purge adds its target first. Each bot process caches the list, refreshes it
every ``REFRESH_SECONDS`` and keeps the last list when a refresh fails.

Until a list has loaded once, nothing from Discord may reach the chat or
proactive model. ``is_blocked`` answers True for everyone in that state, so a
path that forgets to check ``loaded`` still feeds the model only
``[BLOCKED BY USER]``; the routing paths check ``loaded`` and skip or defer.

Once a list has loaded, the process keeps going on the last list it loaded
for as long as fetches fail (Zech's decision: "The bot should always keep
going. The only case where it couldn't load the list would be during a
broader failure."). Every refresh cycle, failed or not, renews
``privacy:v1:enforcing:bot:{host-pid}`` (EX ``ENFORCING_TTL_SECONDS``) with
the revision it actually holds, so the web's minimum over live processes
stays at the stale revision and a purge that needs a newer one waits. The
stale state is logged at most once a minute (age and revision only).

An opt-out from ``/privacy`` does not wait for the next fetch: the button's
handler calls :meth:`BlockedUsersCache.block_now`, which blocks the person in
this process at once and wakes the refresh loop (#100).

The list is shared by deletion and the opt-out from the AI assistant (#92).
Someone who opted back in is off the list, but the snapshot keeps the moment
they did: their messages written before it stay hidden, so passing the
message id to :meth:`BlockedUsersCache.is_blocked` matters wherever a
message (not a live event, which is always newer) is checked.

"Replies and mentions only" (#2) hides a member's messages except those
addressed to the bot: a real mention of its own id, or a reply to a message it
wrote. The caller says whether a message is addressed (``directed``); the
cache never guesses from text. Such a member is not hidden as a person: their
id and name stay in other text (:meth:`BlockedUsersCache.is_opted_out` is the
identity check). Someone who widens back to all messages has an ``all_from``
cutoff: their plain messages before it stay hidden.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import socket
import time
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from typing import Any

from smarter_dev.shared.member_tags import MEMBER_TAG
from smarter_dev.shared.privacy_purge import BLOCKED_PLACEHOLDER
from smarter_dev.shared.privacy_purge import ENFORCING_TTL_SECONDS
from smarter_dev.shared.privacy_purge import enforcing_key

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 60
# A Discord user mention; a fixed pattern, the ids come from the list.
_USER_MENTION = re.compile(r"<@!?([0-9]{15,22})>")
_BARE_ID = re.compile(r"(?<![0-9])([0-9]{15,22})(?![0-9])")
# Discord's epoch: a snowflake's top 42 bits are milliseconds since it.
DISCORD_EPOCH_MS = 1_420_070_400_000
ENFORCING_KEY = enforcing_key("bot")
PROCESS_ID = f"{socket.gethostname()}-{os.getpid()}"
__all__ = ["BLOCKED_PLACEHOLDER", "BlockedUsersCache", "get_blocked_users"]


def first_snowflake(moment: datetime) -> int:
    """The smallest Discord id a message created at ``moment`` can have."""
    milliseconds = int(moment.timestamp() * 1000) - DISCORD_EPOCH_MS
    return max(milliseconds, 0) << 22


@dataclass(frozen=True)
class BlockedUsersSnapshot:
    """One fetch of the list: its revision, the blocked Discord user ids, and
    for each person who opted back in the first message id they may be read
    from (#92)."""

    revision: int
    user_ids: frozenset[str]
    read_from: Mapping[str, int] = field(default_factory=dict)
    # "Replies and mentions only": only messages addressed to the bot reach
    # a model.
    directed_only_user_ids: frozenset[str] = frozenset()
    # Widened back to all messages: the first message id whose plain
    # messages may be read. Addressed messages before it stay readable.
    all_from: Mapping[str, int] = field(default_factory=dict)

    def __repr__(self) -> str:
        # The ids are the people who asked to be forgotten; never print them.
        return (
            f"BlockedUsersSnapshot(revision={self.revision}, "
            f"count={len(self.user_ids)})"
        )

    __str__ = __repr__


class BlockedUsersCache:
    """In-process cache of the blocked-users list.

    ``loaded`` means a list has loaded at least once. After that the last
    list stays in force however long fetches fail; only a process that has
    never loaded one counts everyone as blocked.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._snapshot: BlockedUsersSnapshot | None = None
        self._fetched_at: float | None = None
        self._loaded = asyncio.Event()
        # Opted out in this process and not yet in a fetched list: user id ->
        # the first list revision that must carry them (#100).
        self._pending: dict[str, int] = {}
        # Switched to "replies and mentions only" in this process and not yet
        # in a fetched list: user id -> the first revision that must carry it.
        self._pending_restrictions: dict[str, int] = {}
        self._refresh_requested = asyncio.Event()

    @property
    def loaded(self) -> bool:
        """Whether a list has loaded at least once in this process."""
        return self._snapshot is not None

    def age_seconds(self) -> float | None:
        """Seconds since the last successful fetch, or None before one."""
        return None if self._fetched_at is None else self._clock() - self._fetched_at

    @property
    def revision(self) -> int | None:
        return None if self._snapshot is None else self._snapshot.revision

    def is_blocked(
        self, user_id: Any, message_id: Any = None, *, directed: bool = False
    ) -> bool:
        """True when this user's messages (or this one, given its id) must
        not reach a model.

        Fails closed only on cold start: with no list ever loaded every
        author counts as blocked. With ``message_id``, a message written
        before its author opted back in counts as blocked too; an id that is
        not a number does as well. ``directed`` says the message is addressed
        to the bot (a real mention of its id, or a reply to its message); it
        is all a "replies and mentions only" member's message needs, and it
        never lifts a full block or an opt-in cutoff.
        """
        if self.is_opted_out(user_id):
            return True
        user = str(user_id)
        if _before(message_id, self._snapshot.read_from.get(user)):
            return True
        if directed:
            return False
        if user in self._snapshot.directed_only_user_ids:
            return True
        if user in self._pending_restrictions:
            return True
        return _before(message_id, self._snapshot.all_from.get(user))

    @property
    def has_restrictions(self) -> bool:
        """Whether any member's messages may be hidden at all; True before
        a list has loaded."""
        if self._snapshot is None:
            return True
        return bool(
            self._snapshot.user_ids
            or self._snapshot.read_from
            or self._snapshot.directed_only_user_ids
            or self._snapshot.all_from
            or self._pending
            or self._pending_restrictions
        )

    @property
    def has_selective_members(self) -> bool:
        """Whether any member's ordinary messages are hidden while their
        mentions and replies to the bot are not (on "replies and mentions
        only", or widened from it); True before a list has loaded. Text
        stored without a record of its messages cannot tell the two apart."""
        if self._snapshot is None:
            return True
        return bool(
            self._snapshot.directed_only_user_ids
            or self._snapshot.all_from
            or self._pending_restrictions
        )

    def is_opted_out(self, user_id: Any) -> bool:
        """True when this person is hidden as a person: blocked outright
        (opted out or deleted), or no list has loaded yet. Their id and name
        are redacted from other text. "Replies and mentions only" is not
        this; it hides messages, not the member."""
        if self._snapshot is None:
            return True
        user = str(user_id)
        return user in self._snapshot.user_ids or user in self._pending

    def blocked_ids(self) -> frozenset[str]:
        """Everyone blocked outright now (not the opt-in cutoffs). Empty before
        a list has loaded, when :meth:`is_blocked` already answers True."""
        if self._snapshot is None:
            return frozenset()
        return self._snapshot.user_ids | frozenset(self._pending)

    def block_now(self, user_id: Any, revision: int | None = None) -> None:
        """Block one person in this process at once, ahead of the next fetch.

        The opt-out button calls this the moment the web app confirms the
        change, so no turn answers them in the up to ``REFRESH_SECONDS`` before
        the list is fetched again (#100). ``revision`` is the list revision
        the change produced; the entry holds until a fetched list is at least
        that new, so a fetch already in flight cannot drop it. Without one it
        holds until the list moves past the revision held now.
        """
        if revision is None:
            revision = 0 if self._snapshot is None else self._snapshot.revision + 1
        user = str(user_id)
        self._pending[user] = max(revision, self._pending.get(user, 0))
        self.request_refresh()

    def restrict_now(self, user_id: Any, revision: int | None = None) -> None:
        """Switch one person to "replies and mentions only" in this process
        at once, ahead of the next fetch; ``revision`` works as in
        :meth:`block_now`."""
        if revision is None:
            revision = 0 if self._snapshot is None else self._snapshot.revision + 1
        user = str(user_id)
        self._pending_restrictions[user] = max(
            revision, self._pending_restrictions.get(user, 0)
        )
        self.request_refresh()

    def request_refresh(self) -> None:
        """Wake :func:`refresh_loop` to fetch now instead of at its next tick."""
        self._refresh_requested.set()

    async def wait_refresh_requested(self, timeout: float) -> None:
        """Return after ``timeout`` seconds, or sooner if a refresh is asked for."""
        try:
            await asyncio.wait_for(self._refresh_requested.wait(), timeout)
        except TimeoutError:
            pass
        self._refresh_requested.clear()

    def replace(self, snapshot: BlockedUsersSnapshot) -> None:
        self._pending = _still_pending(self._pending, snapshot.revision)
        self._pending_restrictions = _still_pending(
            self._pending_restrictions, snapshot.revision
        )
        self._snapshot = snapshot
        self._fetched_at = self._clock()
        self._loaded.set()

    def load(
        self,
        revision: int,
        user_ids: Iterable[Any],
        read_from: Mapping[Any, datetime] | None = None,
        *,
        directed_only_user_ids: Iterable[Any] = (),
        all_from: Mapping[Any, datetime] | None = None,
    ) -> None:
        """Install a list directly (startup wiring and tests)."""
        self.replace(
            BlockedUsersSnapshot(
                revision=revision,
                user_ids=frozenset(str(u) for u in user_ids),
                read_from=first_snowflakes(read_from or {}),
                directed_only_user_ids=frozenset(
                    str(u) for u in directed_only_user_ids
                ),
                all_from=first_snowflakes(all_from or {}),
            )
        )

    def reset(self) -> None:
        """Forget the list, back to the cold-start state (tests)."""
        self._snapshot = None
        self._fetched_at = None
        self._loaded = asyncio.Event()
        self._pending = {}
        self._pending_restrictions = {}
        self._refresh_requested = asyncio.Event()

    async def wait_loaded(self) -> None:
        await self._loaded.wait()


def first_snowflakes(moments: Mapping[Any, datetime]) -> dict[str, int]:
    """Each user's cutoff moment as the first message id written at it."""
    return {str(user): first_snowflake(moment) for user, moment in moments.items()}


def _before(message_id: Any, cutoff: int | None) -> bool:
    """Whether a message falls before ``cutoff``. A live event (no id) is
    newer than any cutoff; an id that is not a number cannot be placed and
    counts as before."""
    if cutoff is None or message_id is None:
        return False
    try:
        return int(message_id) < cutoff
    except (TypeError, ValueError):
        return True


def _still_pending(pending: Mapping[str, int], fetched_revision: int) -> dict[str, int]:
    """The in-process changes a list at ``fetched_revision`` does not carry yet."""
    return {
        user: revision
        for user, revision in pending.items()
        if fetched_revision < revision
    }


_blocked_users = BlockedUsersCache()


def get_blocked_users() -> BlockedUsersCache:
    """The process-wide blocked-users cache."""
    return _blocked_users


async def refresh_once(
    blocked: BlockedUsersCache,
    fetch: Callable[[], Awaitable[BlockedUsersSnapshot]],
    redis: Any | None,
) -> bool:
    """Fetch the list once; on failure keep the last one. Returns success."""
    try:
        snapshot = await fetch()
        blocked.replace(snapshot)
        ok = True
    except Exception as error:  # noqa: BLE001 — keep the last list, retry later
        ok = False
        _log_stale(blocked, type(error).__name__)
    if redis is not None and blocked.revision is not None:
        # Renewed every cycle with the revision actually held, fetched now or
        # not: the key expires only when this process (or Redis) is gone.
        try:
            await report_enforcing(redis, blocked.revision)
        except Exception as error:  # noqa: BLE001 — the keys just expire
            logger.warning(
                "could not publish %s (%s)", ENFORCING_KEY, type(error).__name__
            )
    return ok


STALE_LOG_INTERVAL_SECONDS = 60
_last_stale_log: dict[int, float] = {}


def _log_stale(blocked: BlockedUsersCache, error_type: str) -> None:
    """At most once a minute per cache: the age and revision only."""
    now = time.monotonic()
    last = _last_stale_log.get(id(blocked))
    if last is not None and now - last < STALE_LOG_INTERVAL_SECONDS:
        return
    _last_stale_log[id(blocked)] = now
    age = blocked.age_seconds()
    logger.warning(
        "blocked-users refresh failed (%s); keeping revision=%s age=%s s",
        error_type,
        blocked.revision,
        "n/a (never loaded)" if age is None else int(age),
    )


def consumer_key(process_id: str | None = None) -> str:
    """This process's purge-consumer heartbeat (read by the web page)."""
    return f"privacy:v1:consumer:bot:{process_id or PROCESS_ID}"


def process_key(process_id: str | None = None) -> str:
    """This process's own enforcing report."""
    return f"{ENFORCING_KEY}:{process_id or PROCESS_ID}"


async def report_enforcing(
    redis: Any, revision: int, *, process_id: str | None = None
) -> None:
    """Report this process, then publish the minimum over live processes.

    Every bot process (acting or standby, old or new during a deploy) reads
    the list; the purge job reads only ``privacy:v1:enforcing:bot``, so that
    key must never claim a revision a live process has not loaded. A process
    that stops fetching drops out when its key expires, the same moment it
    stops sending Discord input to the models.
    """
    await redis.set(process_key(process_id), str(revision), ex=ENFORCING_TTL_SECONDS)
    keys = [key async for key in redis.scan_iter(match=f"{ENFORCING_KEY}:*")]
    revisions = []
    for value in await redis.mget(keys) if keys else ():
        if value is None:
            continue
        try:
            revisions.append(int(value))
        except ValueError:
            continue
    if not revisions:
        revisions = [revision]
    await redis.set(ENFORCING_KEY, str(min(revisions)), ex=ENFORCING_TTL_SECONDS)


async def refresh_loop(
    blocked: BlockedUsersCache,
    fetch: Callable[[], Awaitable[BlockedUsersSnapshot]],
    redis: Any | None,
    *,
    interval: float = REFRESH_SECONDS,
) -> None:
    """Refresh the list every ``interval`` seconds, forever, and at once when
    :meth:`BlockedUsersCache.request_refresh` asks."""
    while True:
        await refresh_once(blocked, fetch, redis)
        await blocked.wait_refresh_requested(interval)


def redact_blocked_mentions(text: str, blocked: BlockedUsersCache) -> str:
    """Replace ``<@id>`` / ``<@!id>`` mentions of opted-out users in ``text``
    with ``@[blocked user]``, and any other blocked id with
    ``[blocked user]``.

    A bystander's message (or a code block, or a bot's own message) can carry
    a blocked user's id as mention syntax; it becomes ``@[blocked user]`` so
    neither the id nor (after mention resolution) the name reaches the model.
    A memory tag ``<id:username>`` (#104) of a blocked user goes whole, name
    included, as ``[blocked user]``; a tag with no id has nothing to match.
    """

    def tag(match: re.Match[str]) -> str:
        user_id = match.group("tag_id")
        return "[blocked user]" if user_id and blocked.is_opted_out(user_id) else match[0]

    def mention(match: re.Match[str]) -> str:
        return "@[blocked user]" if blocked.is_opted_out(match.group(1)) else match[0]

    def bare(match: re.Match[str]) -> str:
        return "[blocked user]" if blocked.is_opted_out(match.group(1)) else match[0]

    if "<" in text:
        text = MEMBER_TAG.sub(tag, text)
    if "<@" in text:
        text = _USER_MENTION.sub(mention, text)
    # Any other appearance of a blocked id as a digit run: a bare id, an
    # unclosed "<@id", "<@ id>", a profile URL.
    return _BARE_ID.sub(bare, text)
