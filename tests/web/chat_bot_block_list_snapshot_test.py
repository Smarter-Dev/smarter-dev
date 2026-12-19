"""The block list is read as one consistent picture while a setting changes.

Real SQLite tables. Synthetic member ``kai`` (111…) is on "replies and
mentions only" and then opts out or is deleted while a runtime reads the
list. The change lands just before the reader's Nth database call: it plays
the part of another transaction committing between two of the reader's
statements, which READ COMMITTED lets every later statement see.

Neither the state before nor the state after lets anyone read kai's ordinary
messages, so no interleaving may produce a list that does.
"""

from __future__ import annotations

from collections.abc import Awaitable
from collections.abc import Callable

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from smarter_dev.web.chat_bot_opt_out import VISIBILITY_REPLIES_AND_MENTIONS
from smarter_dev.web.chat_bot_opt_out import opt_out
from smarter_dev.web.chat_bot_opt_out import set_visibility
from smarter_dev.web.chat_bot_purge import add_blocked_user
from smarter_dev.web.chat_bot_purge import read_blocked_users

_KAI = "111111111111111111"
_DATABASE_CALLS = ("execute", "scalar", "scalars", "get")
# More points than the reader makes calls: the later ones land after it.
_LANDING_POINTS = range(1, 7)


async def _opt_out(session: AsyncSession) -> None:
    await opt_out(session, _KAI)


async def _purge(session: AsyncSession) -> None:
    await add_blocked_user(session, _KAI)


def _land_change_before_call(
    monkeypatch, session: AsyncSession, landing_point: int, change
) -> None:
    calls_seen = 0
    landed = False

    def wrap(original: Callable[..., Awaitable]) -> Callable[..., Awaitable]:
        async def call(*args, **kwargs):
            nonlocal calls_seen, landed
            if not landed:
                calls_seen += 1
                if calls_seen == landing_point:
                    landed = True
                    await change(session)
            return await original(*args, **kwargs)

        return call

    for name in _DATABASE_CALLS:
        monkeypatch.setattr(session, name, wrap(getattr(session, name)))


@pytest.mark.parametrize("change", [_opt_out, _purge], ids=["opt-out", "purge"])
@pytest.mark.parametrize("visibility_version", [1, 2])
@pytest.mark.parametrize("landing_point", _LANDING_POINTS)
async def test_a_change_mid_read_never_leaves_the_member_unrestricted(
    db_session, monkeypatch, change, visibility_version, landing_point
):
    await set_visibility(db_session, _KAI, VISIBILITY_REPLIES_AND_MENTIONS)
    _land_change_before_call(monkeypatch, db_session, landing_point, change)

    listing = await read_blocked_users(
        db_session, visibility_version=visibility_version
    )

    restricted = set(listing.user_ids) | set(listing.directed_only_user_ids)
    assert _KAI in restricted


async def test_the_list_is_read_in_one_statement(db_session, monkeypatch):
    await set_visibility(db_session, _KAI, VISIBILITY_REPLIES_AND_MENTIONS)
    calls: list[str] = []
    for name in _DATABASE_CALLS:
        original = getattr(db_session, name)

        def record(original=original, name=name):
            async def call(*args, **kwargs):
                calls.append(name)
                return await original(*args, **kwargs)

            return call

        monkeypatch.setattr(db_session, name, record())

    listing = await read_blocked_users(db_session, visibility_version=2)

    assert len(calls) == 1
    assert (listing.revision, listing.directed_only_user_ids) == (1, [_KAI])
