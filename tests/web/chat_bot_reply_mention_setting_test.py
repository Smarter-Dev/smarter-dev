"""The "replies and mentions only" setting on the block list.

Real SQLite tables. Synthetic members only: ``kai`` (111…) changes settings,
``nia`` (222…) is purged.

A member has one of three settings: every message read (the default),
replies and mentions only, or opted out. Old readers of the list (no
``visibility_version=2``) must stay safe: they see a member on replies and
mentions only as blocked, and the later of the two cutoffs.
"""

from __future__ import annotations

from datetime import UTC
from datetime import datetime

import pytest
from litestar.di import Provide
from litestar.plugins.pydantic import PydanticPlugin
from litestar.testing import create_test_client

from smarter_dev.shared.database import async_sessionmaker
from smarter_dev.web.api_native import privacy as privacy_module
from smarter_dev.web.api_native.privacy import PrivacyController
from smarter_dev.web.chat_bot_opt_out import VISIBILITY_ALL
from smarter_dev.web.chat_bot_opt_out import VISIBILITY_OPTED_OUT
from smarter_dev.web.chat_bot_opt_out import VISIBILITY_REPLIES_AND_MENTIONS
from smarter_dev.web.chat_bot_opt_out import opt_in
from smarter_dev.web.chat_bot_opt_out import opt_out
from smarter_dev.web.chat_bot_opt_out import read_opt_out
from smarter_dev.web.chat_bot_opt_out import set_visibility
from smarter_dev.web.chat_bot_purge import add_blocked_user
from smarter_dev.web.chat_bot_purge import read_blocked_users

_KAI = "111111111111111111"
_NIA = "222222222222222222"
_FIRST = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
_SECOND = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)


async def _v2(db_session):
    return await read_blocked_users(db_session, visibility_version=2)


async def _v1(db_session):
    return await read_blocked_users(db_session)


async def test_everyone_starts_with_every_message_read(db_session):
    state = await read_opt_out(db_session, _KAI)

    assert state.visibility == VISIBILITY_ALL
    assert (state.opted_out, state.source) == (False, None)
    listing = await _v2(db_session)
    assert listing.directed_only_user_ids == [] and listing.all_from == {}


async def test_choosing_replies_and_mentions_lists_the_member_for_new_readers_only(
    db_session,
):
    state = await set_visibility(db_session, _KAI, VISIBILITY_REPLIES_AND_MENTIONS)

    assert state.visibility == VISIBILITY_REPLIES_AND_MENTIONS
    assert (state.opted_out, state.source, state.revision) == (False, None, 1)
    new_reader = await _v2(db_session)
    assert new_reader.user_ids == []
    assert new_reader.directed_only_user_ids == [_KAI]
    assert new_reader.read_from == {} and new_reader.all_from == {}
    # An old reader cannot tell a mention from an aside, so it blocks them.
    old_reader = await _v1(db_session)
    assert old_reader.user_ids == [_KAI]
    assert old_reader.directed_only_user_ids == [] and old_reader.all_from == {}


async def test_going_back_to_every_message_keeps_older_ordinary_messages_hidden(
    db_session,
):
    await set_visibility(db_session, _KAI, VISIBILITY_REPLIES_AND_MENTIONS)

    state = await set_visibility(db_session, _KAI, VISIBILITY_ALL, now=_FIRST)

    assert (state.visibility, state.revision) == (VISIBILITY_ALL, 2)
    new_reader = await _v2(db_session)
    assert new_reader.directed_only_user_ids == []
    assert new_reader.all_from == {_KAI: _FIRST}
    assert new_reader.read_from == {}
    # An old reader gets the stricter cutoff: nothing of theirs before it.
    old_reader = await _v1(db_session)
    assert old_reader.user_ids == [] and old_reader.read_from == {_KAI: _FIRST}


async def test_leaving_an_opt_out_for_replies_and_mentions_keeps_the_opt_in_cutoff(
    db_session,
):
    await opt_out(db_session, _KAI)

    state = await set_visibility(
        db_session, _KAI, VISIBILITY_REPLIES_AND_MENTIONS, now=_FIRST
    )

    assert (state.visibility, state.opted_out) == (VISIBILITY_REPLIES_AND_MENTIONS, False)
    new_reader = await _v2(db_session)
    assert new_reader.user_ids == []
    assert new_reader.directed_only_user_ids == [_KAI]
    assert new_reader.read_from == {_KAI: _FIRST}
    assert (await _v1(db_session)).user_ids == [_KAI]


async def test_an_old_reader_gets_the_later_of_the_two_cutoffs(db_session):
    await opt_out(db_session, _KAI)
    await set_visibility(db_session, _KAI, VISIBILITY_REPLIES_AND_MENTIONS, now=_FIRST)

    await set_visibility(db_session, _KAI, VISIBILITY_ALL, now=_SECOND)

    new_reader = await _v2(db_session)
    assert new_reader.read_from == {_KAI: _FIRST}
    assert new_reader.all_from == {_KAI: _SECOND}
    assert (await _v1(db_session)).read_from == {_KAI: _SECOND}


async def test_tightening_again_drops_the_every_message_cutoff(db_session):
    await set_visibility(db_session, _KAI, VISIBILITY_REPLIES_AND_MENTIONS)
    await set_visibility(db_session, _KAI, VISIBILITY_ALL, now=_FIRST)

    await set_visibility(db_session, _KAI, VISIBILITY_REPLIES_AND_MENTIONS)

    new_reader = await _v2(db_session)
    assert new_reader.directed_only_user_ids == [_KAI]
    assert new_reader.all_from == {}


async def test_opting_out_overrides_replies_and_mentions(db_session):
    await set_visibility(db_session, _KAI, VISIBILITY_REPLIES_AND_MENTIONS)

    state = await set_visibility(db_session, _KAI, VISIBILITY_OPTED_OUT)

    assert (state.visibility, state.opted_out, state.source) == (
        VISIBILITY_OPTED_OUT,
        True,
        "opt_out",
    )
    new_reader = await _v2(db_session)
    assert new_reader.user_ids == [_KAI]
    assert new_reader.directed_only_user_ids == [] and new_reader.all_from == {}


async def test_the_old_opt_out_route_also_clears_the_setting(db_session):
    await set_visibility(db_session, _KAI, VISIBILITY_REPLIES_AND_MENTIONS)
    await opt_out(db_session, _KAI)
    await opt_in(db_session, _KAI, now=_FIRST)

    new_reader = await _v2(db_session)
    assert new_reader.directed_only_user_ids == []
    assert new_reader.read_from == {_KAI: _FIRST}
    assert (await read_opt_out(db_session, _KAI)).visibility == VISIBILITY_ALL


async def test_a_deletion_cannot_be_undone_by_any_setting(db_session):
    await add_blocked_user(db_session, _NIA)

    for visibility in (VISIBILITY_ALL, VISIBILITY_REPLIES_AND_MENTIONS):
        state = await set_visibility(db_session, _NIA, visibility)
        assert (state.visibility, state.source, state.revision) == (
            VISIBILITY_OPTED_OUT,
            "purge",
            1,
        )
    new_reader = await _v2(db_session)
    assert new_reader.user_ids == [_NIA]
    assert new_reader.directed_only_user_ids == []


async def test_a_deletion_of_someone_on_replies_and_mentions_drops_the_setting(
    db_session,
):
    await set_visibility(db_session, _NIA, VISIBILITY_REPLIES_AND_MENTIONS)

    await add_blocked_user(db_session, _NIA)

    new_reader = await _v2(db_session)
    assert new_reader.user_ids == [_NIA]
    assert new_reader.directed_only_user_ids == []


async def test_choosing_the_current_setting_again_changes_nothing(db_session):
    await set_visibility(db_session, _KAI, VISIBILITY_REPLIES_AND_MENTIONS)
    assert (
        await set_visibility(db_session, _KAI, VISIBILITY_REPLIES_AND_MENTIONS)
    ).revision == 1
    assert (await set_visibility(db_session, _NIA, VISIBILITY_ALL)).revision == 1


async def test_an_unknown_setting_is_refused(db_session):
    with pytest.raises(ValueError, match="visibility"):
        await set_visibility(db_session, _KAI, "everything")


@pytest.fixture
def unguarded_client(test_engine, db_session):
    maker = async_sessionmaker(test_engine, expire_on_commit=False)

    async def session():
        async with maker() as db:
            yield db

    original = list(privacy_module.BOT_API_GUARDS)
    privacy_module.BOT_API_GUARDS.clear()
    try:
        with create_test_client(
            route_handlers=[PrivacyController],
            plugins=[PydanticPlugin()],
            dependencies={"db_session": Provide(session)},
        ) as client:
            yield client
    finally:
        privacy_module.BOT_API_GUARDS.extend(original)


def test_the_api_sets_the_setting_and_serves_both_list_versions(unguarded_client):
    client = unguarded_client
    changed = client.put(
        "/api/privacy/visibility",
        json={"discord_user_id": _KAI, "visibility": VISIBILITY_REPLIES_AND_MENTIONS},
    )
    assert changed.status_code == 200
    assert changed.json() == {
        "opted_out": False,
        "source": None,
        "revision": 1,
        "visibility": VISIBILITY_REPLIES_AND_MENTIONS,
    }

    new_reader = client.get("/api/privacy/blocked-users?visibility_version=2").json()
    assert new_reader == {
        "revision": 1,
        "user_ids": [],
        "read_from": {},
        "directed_only_user_ids": [_KAI],
        "all_from": {},
    }
    # The old response keeps exactly its old shape.
    assert client.get("/api/privacy/blocked-users").json() == {
        "revision": 1,
        "user_ids": [_KAI],
        "read_from": {},
    }


@pytest.mark.parametrize(
    "body",
    [
        {"discord_user_id": _KAI, "visibility": "everything"},
        {"discord_user_id": "not-an-id", "visibility": VISIBILITY_ALL},
        {"discord_user_id": _KAI},
    ],
    ids=["unknown-setting", "bad-id", "missing-setting"],
)
def test_the_api_refuses_a_malformed_setting(unguarded_client, body):
    assert unguarded_client.put("/api/privacy/visibility", json=body).status_code == 422
    assert unguarded_client.get(
        "/api/privacy/blocked-users?visibility_version=2"
    ).json()["revision"] == 0


@pytest.mark.parametrize("version", ["3", "0", "two"])
def test_the_api_refuses_an_unknown_list_version(unguarded_client, version):
    response = unguarded_client.get(
        f"/api/privacy/blocked-users?visibility_version={version}"
    )
    assert response.status_code in (400, 422)
