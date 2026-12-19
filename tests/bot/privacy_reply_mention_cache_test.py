"""The "replies and mentions only" setting in the bot's block-list cache and
the bot-API client: who is hidden, which of their messages still reach a
model, and the immediate restriction from ``/privacy``."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from smarter_dev.bot.privacy.blocked_users import BlockedUsersCache
from smarter_dev.bot.privacy.blocked_users import first_snowflake
from smarter_dev.bot.privacy.blocked_users import redact_blocked_mentions
from smarter_dev.bot.services.privacy_service import MalformedBlockedUsersResponse
from smarter_dev.bot.services.privacy_service import OptOut
from smarter_dev.bot.services.privacy_service import PrivacyApiService
from smarter_dev.bot.services.privacy_service import parse_blocked_users

KAI = "111111111111111111"
NIA = "222222222222222222"
SWITCHED_AT = datetime(2026, 6, 1, tzinfo=UTC)
BEFORE_SWITCH = str(first_snowflake(SWITCHED_AT) - 1)
AFTER_SWITCH = str(first_snowflake(SWITCHED_AT) + 1)


def _selective_cache() -> BlockedUsersCache:
    cache = BlockedUsersCache()
    cache.load(1, [], directed_only_user_ids=[KAI])
    return cache


def test_a_selective_members_plain_message_is_hidden_and_a_directed_one_is_not():
    cache = _selective_cache()

    assert cache.is_blocked(KAI, AFTER_SWITCH)
    assert not cache.is_blocked(KAI, AFTER_SWITCH, directed=True)
    # A live event with no id yet follows the same rule.
    assert cache.is_blocked(KAI)
    assert not cache.is_blocked(KAI, directed=True)
    # Someone with no setting is unaffected either way.
    assert not cache.is_blocked(NIA, AFTER_SWITCH)


def test_widening_shows_only_later_plain_messages():
    cache = BlockedUsersCache()
    cache.load(2, [], all_from={KAI: SWITCHED_AT})

    assert cache.is_blocked(KAI, BEFORE_SWITCH)
    assert not cache.is_blocked(KAI, BEFORE_SWITCH, directed=True)
    assert not cache.is_blocked(KAI, AFTER_SWITCH)
    # A live event is newer than the switch.
    assert not cache.is_blocked(KAI)
    # An id that is not a number cannot be placed after the switch.
    assert cache.is_blocked(KAI, "not-an-id")
    assert not cache.is_blocked(KAI, "not-an-id", directed=True)


def test_full_blocks_and_opt_in_cutoffs_override_a_directed_message():
    cache = BlockedUsersCache()
    cache.load(
        3,
        [NIA],
        read_from={KAI: SWITCHED_AT},
        directed_only_user_ids=[KAI],
    )

    assert cache.is_blocked(NIA, AFTER_SWITCH, directed=True)
    # Written before they opted back in: hidden even though it was directed.
    assert cache.is_blocked(KAI, BEFORE_SWITCH, directed=True)
    assert not cache.is_blocked(KAI, AFTER_SWITCH, directed=True)


def test_a_cold_cache_hides_directed_messages_too():
    cache = BlockedUsersCache()

    assert cache.is_blocked(KAI, AFTER_SWITCH, directed=True)
    assert cache.is_opted_out(KAI)


def test_only_a_full_block_hides_a_members_identity():
    cache = _selective_cache()
    cache.load(1, [NIA], directed_only_user_ids=[KAI])

    assert not cache.is_opted_out(KAI)
    assert cache.is_opted_out(NIA)
    assert cache.blocked_ids() == frozenset({NIA})
    # A selective member's id stays in other text, so their allowed messages
    # keep their author.
    assert redact_blocked_mentions(f"<@{KAI}> <@{NIA}>", cache) == (
        f"<@{KAI}> @[blocked user]"
    )


def test_restrict_now_hides_plain_messages_until_the_list_catches_up():
    cache = BlockedUsersCache()
    cache.load(4, [])

    cache.restrict_now(KAI, 5)

    assert cache.is_blocked(KAI, AFTER_SWITCH)
    assert not cache.is_blocked(KAI, AFTER_SWITCH, directed=True)
    assert not cache.is_opted_out(KAI)
    # A fetch already in flight (older revision) does not lift it.
    cache.load(4, [])
    assert cache.is_blocked(KAI, AFTER_SWITCH)
    # The list that carries the change takes over.
    cache.load(5, [], directed_only_user_ids=[KAI])
    assert cache.is_blocked(KAI, AFTER_SWITCH)
    # A later widening, fetched, is honoured: the restriction was pruned.
    cache.load(6, [], all_from={KAI: SWITCHED_AT})
    assert not cache.is_blocked(KAI, AFTER_SWITCH)


def test_block_now_overrides_a_pending_restriction():
    cache = BlockedUsersCache()
    cache.load(1, [])
    cache.restrict_now(KAI, 2)
    cache.block_now(KAI, 3)

    assert cache.is_blocked(KAI, AFTER_SWITCH, directed=True)
    assert cache.is_opted_out(KAI)


def test_parse_maps_the_new_fields_and_defaults_them_empty():
    snapshot = parse_blocked_users(
        {
            "revision": 2,
            "user_ids": [NIA],
            "read_from": {},
            "directed_only_user_ids": [KAI],
            "all_from": {NIA: "2026-06-01T00:00:00Z"},
        }
    )
    assert snapshot.directed_only_user_ids == frozenset({KAI})
    assert snapshot.all_from == {NIA: first_snowflake(SWITCHED_AT)}

    legacy = parse_blocked_users({"revision": 2, "user_ids": []})
    assert legacy.directed_only_user_ids == frozenset()
    assert legacy.all_from == {}

    with pytest.raises(MalformedBlockedUsersResponse) as error:
        parse_blocked_users(
            {"revision": 2, "user_ids": [], "directed_only_user_ids": ["kai"]}
        )
    assert "kai" not in str(error.value)


def _client(payload: dict) -> SimpleNamespace:
    response = SimpleNamespace(json=lambda: payload)
    return SimpleNamespace(
        get=AsyncMock(return_value=response),
        post=AsyncMock(return_value=response),
        put=AsyncMock(return_value=response),
    )


async def test_the_service_asks_for_the_second_visibility_version():
    client = _client({"revision": 1, "user_ids": [], "directed_only_user_ids": [KAI]})

    snapshot = await PrivacyApiService(client).fetch_blocked_users()

    client.get.assert_awaited_once_with(
        "/privacy/blocked-users", params={"visibility_version": 2}
    )
    assert snapshot.directed_only_user_ids == frozenset({KAI})


async def test_the_service_sets_and_reads_the_visibility():
    client = _client(
        {
            "opted_out": False,
            "source": None,
            "revision": 3,
            "visibility": "replies_and_mentions",
        }
    )
    service = PrivacyApiService(client)

    state = await service.set_visibility(KAI, "replies_and_mentions")

    client.put.assert_awaited_once_with(
        "/privacy/visibility",
        json_data={"discord_user_id": KAI, "visibility": "replies_and_mentions"},
    )
    assert state == OptOut(False, None, revision=3, visibility="replies_and_mentions")
    assert (await service.get_opt_out(KAI)).visibility == "replies_and_mentions"


async def test_an_older_server_without_visibility_reads_from_the_opt_out():
    service = PrivacyApiService(
        _client({"opted_out": True, "source": "purge", "revision": 1})
    )
    assert (await service.get_opt_out(KAI)).visibility == "opted_out"

    service = PrivacyApiService(
        _client({"opted_out": False, "source": None, "revision": 1})
    )
    assert (await service.get_opt_out(KAI)).visibility == "all"
