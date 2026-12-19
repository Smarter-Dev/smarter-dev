"""One person's opt-out from the AI assistant (#92), on the purge's block list.

Opting out puts the person on the block list with ``source='opt_out'``: both
runtimes then read their messages as ``[BLOCKED BY USER]`` from their next
refresh (60 seconds), exactly as for a purged user. It deletes nothing the
assistant already holds; that is a deletion request.

Opting back in removes only an ``opt_out`` row and records the moment in
:class:`~smarter_dev.web.models.ChatBotOptIn`, so it applies to new messages
only: the runtimes keep hiding the person's messages written before then. A
``purge`` row is never removed here; a deleted user stays opted out.

A third setting sits between the two: "replies and mentions only"
(:class:`~smarter_dev.web.models.ChatBotReplyMentionSetting`). The runtimes
then read only the person's messages that @mention the bot or reply to one of
its messages. Leaving an opt-out for it keeps the opt-in cutoff; leaving it for
every message records ``all_from``, so the person's other messages written
before then stay hidden. Widening a setting never shows a hidden message.

Every change bumps the block list's revision. Only the Discord user id,
a flag and timestamps are stored, never a reason.
"""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from smarter_dev.web.chat_bot_purge import BLOCK_SOURCE_PURGE
from smarter_dev.web.chat_bot_purge import _insert
from smarter_dev.web.chat_bot_purge import add_blocked_user
from smarter_dev.web.chat_bot_purge import block_list_revision
from smarter_dev.web.chat_bot_purge import bump_block_list_revision
from smarter_dev.web.models import ChatBotBlockedUser
from smarter_dev.web.models import ChatBotOptIn
from smarter_dev.web.models import ChatBotReplyMentionSetting

BLOCK_SOURCE_OPT_OUT = "opt_out"
VISIBILITY_ALL = "all"
VISIBILITY_REPLIES_AND_MENTIONS = "replies_and_mentions"
VISIBILITY_OPTED_OUT = "opted_out"
VISIBILITIES = (VISIBILITY_ALL, VISIBILITY_REPLIES_AND_MENTIONS, VISIBILITY_OPTED_OUT)
Visibility = Literal["all", "replies_and_mentions", "opted_out"]


class OptOutState(BaseModel):
    """What ``/privacy`` shows: whether the person is opted out, and why.

    ``source`` is ``opt_out`` when they can opt back in, ``purge`` when the
    opt-out comes from a deletion and stays, and None when not opted out.

    ``visibility`` is the person's setting: ``opted_out`` whenever they are
    on the block list, else ``replies_and_mentions`` or ``all``.
    """

    opted_out: bool
    source: Literal["opt_out", "purge"] | None
    revision: int
    visibility: Visibility = VISIBILITY_ALL


async def read_opt_out(session: AsyncSession, discord_user_id: str) -> OptOutState:
    source = await session.scalar(
        select(ChatBotBlockedUser.source).where(
            ChatBotBlockedUser.discord_user_id == discord_user_id
        )
    )
    revision = await block_list_revision(session)
    if source is None:
        replies_and_mentions_only = await _replies_and_mentions_only(
            session, discord_user_id
        )
        return OptOutState(
            opted_out=False,
            source=None,
            revision=revision,
            visibility=(
                VISIBILITY_REPLIES_AND_MENTIONS
                if replies_and_mentions_only
                else VISIBILITY_ALL
            ),
        )
    # Any other source keeps the person blocked for good, like a purge.
    kind = BLOCK_SOURCE_OPT_OUT if source == BLOCK_SOURCE_OPT_OUT else BLOCK_SOURCE_PURGE
    return OptOutState(
        opted_out=True, source=kind, revision=revision, visibility=VISIBILITY_OPTED_OUT
    )


async def _replies_and_mentions_only(session: AsyncSession, discord_user_id: str) -> bool:
    return bool(
        await session.scalar(
            select(ChatBotReplyMentionSetting.replies_and_mentions_only).where(
                ChatBotReplyMentionSetting.discord_user_id == discord_user_id
            )
        )
    )


async def opt_out(session: AsyncSession, discord_user_id: str) -> OptOutState:
    """Opt the person out; a no-op when they already are, for either reason."""
    await add_blocked_user(session, discord_user_id, source=BLOCK_SOURCE_OPT_OUT)
    return await read_opt_out(session, discord_user_id)


async def opt_in(
    session: AsyncSession, discord_user_id: str, *, now: datetime | None = None
) -> OptOutState:
    """Opt the person back in, for messages written from now on.

    Removes only an ``opt_out`` row. A purged person stays opted out and the
    returned state says so; someone not opted out is left as they are.
    """
    if await _leave_opt_out(session, discord_user_id, now or datetime.now(UTC)):
        await bump_block_list_revision(session)
    return await read_opt_out(session, discord_user_id)


async def set_visibility(
    session: AsyncSession,
    discord_user_id: str,
    visibility: str,
    *,
    now: datetime | None = None,
) -> OptOutState:
    """Set the person's setting; return their state after it.

    A deletion's block is never undone here: for a purged person every
    setting leaves them opted out. Choosing the setting they already have
    changes nothing, the revision included.
    """
    if visibility not in VISIBILITIES:
        raise ValueError(f"unknown visibility setting: {visibility!r}")
    if visibility == VISIBILITY_OPTED_OUT:
        return await opt_out(session, discord_user_id)
    before = await read_opt_out(session, discord_user_id)
    if before.source == BLOCK_SOURCE_PURGE or before.visibility == visibility:
        return before
    moment = now or datetime.now(UTC)
    await _leave_opt_out(session, discord_user_id, moment)
    if visibility == VISIBILITY_REPLIES_AND_MENTIONS:
        await _write_setting(
            session, discord_user_id, replies_and_mentions_only=True, all_from=None
        )
    elif before.visibility == VISIBILITY_REPLIES_AND_MENTIONS:
        # Widening: their other messages written so far stay hidden.
        await _write_setting(
            session, discord_user_id, replies_and_mentions_only=False, all_from=moment
        )
    await bump_block_list_revision(session)
    return await read_opt_out(session, discord_user_id)


async def _leave_opt_out(
    session: AsyncSession, discord_user_id: str, moment: datetime
) -> bool:
    """Remove an ``opt_out`` row and record the opt-in time; True if removed."""
    removed = await session.execute(
        delete(ChatBotBlockedUser).where(
            ChatBotBlockedUser.discord_user_id == discord_user_id,
            ChatBotBlockedUser.source == BLOCK_SOURCE_OPT_OUT,
        )
    )
    if not removed.rowcount:
        return False
    insert = _insert(session)
    await session.execute(
        insert(ChatBotOptIn)
        .values(discord_user_id=discord_user_id, read_from=moment)
        .on_conflict_do_update(
            index_elements=["discord_user_id"], set_={"read_from": moment}
        )
    )
    return True


async def _write_setting(
    session: AsyncSession,
    discord_user_id: str,
    *,
    replies_and_mentions_only: bool,
    all_from: datetime | None,
) -> None:
    insert = _insert(session)
    values = {
        "replies_and_mentions_only": replies_and_mentions_only,
        "all_from": all_from,
    }
    await session.execute(
        insert(ChatBotReplyMentionSetting)
        .values(discord_user_id=discord_user_id, **values)
        .on_conflict_do_update(index_elements=["discord_user_id"], set_=values)
    )
