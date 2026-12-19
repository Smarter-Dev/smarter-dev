"""The ``/privacy`` control's three choices: all messages, replies and
mentions only, and opted out. Each change applies in this process the moment
the web app confirms it when it narrows what the bot reads; widening waits
for the next list fetch, so it never exposes anything early. A deletion's
opt-out stays locked. Synthetic users only: kai and nia."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import MagicMock

import hikari
import pytest

from smarter_dev.bot.privacy import opt_out
from smarter_dev.bot.privacy.blocked_users import get_blocked_users
from smarter_dev.bot.services.privacy_service import VISIBILITY_ALL
from smarter_dev.bot.services.privacy_service import VISIBILITY_OPTED_OUT
from smarter_dev.bot.services.privacy_service import VISIBILITY_REPLIES_AND_MENTIONS
from smarter_dev.bot.services.privacy_service import OptOut
from smarter_dev.bot.services.privacy_service import PrivacyApiService

KAI = 111111111111111111
NIA = 222222222222222222
KAI_ASIDE_ID = 1555912300953600012

ALL = OptOut(False, None, revision=7, visibility=VISIBILITY_ALL)
SELECTIVE = OptOut(False, None, revision=7, visibility=VISIBILITY_REPLIES_AND_MENTIONS)
OPTED_OUT = OptOut(True, "opt_out", revision=7, visibility=VISIBILITY_OPTED_OUT)
DELETED = OptOut(True, "purge", revision=7, visibility=VISIBILITY_OPTED_OUT)


def _click(custom_id: str, user_id: int):
    interaction = MagicMock(spec=hikari.ComponentInteraction)
    interaction.custom_id = custom_id
    interaction.user = SimpleNamespace(id=user_id)
    interaction.create_initial_response = AsyncMock()
    interaction.edit_initial_response = AsyncMock()
    return SimpleNamespace(interaction=interaction)


def _service(state: OptOut):
    return SimpleNamespace(
        get_opt_out=AsyncMock(return_value=state),
        set_opt_out=AsyncMock(return_value=state),
        set_visibility=AsyncMock(return_value=state),
    )


def _buttons(components) -> list[tuple[str, str]]:
    return [(b.custom_id, b.label) for row in components for b in row.components]


async def _shown(event) -> tuple[str, list[tuple[str, str]]]:
    edit = event.interaction.edit_initial_response.await_args
    return edit.args[0], _buttons(edit.kwargs["components"])


@pytest.mark.parametrize(
    ("state", "heading", "offered"),
    [
        (
            ALL,
            opt_out.READS_ALL,
            [
                (f"ai_opt_out:replies:{KAI}", opt_out.REPLIES_AND_MENTIONS_LABEL),
                (f"ai_opt_out:set:{KAI}", opt_out.OPT_OUT_LABEL),
            ],
        ),
        (
            SELECTIVE,
            opt_out.READS_REPLIES_AND_MENTIONS,
            [
                (f"ai_opt_out:all:{KAI}", opt_out.ALL_LABEL),
                (f"ai_opt_out:set:{KAI}", opt_out.OPT_OUT_LABEL),
            ],
        ),
        (
            OPTED_OUT,
            opt_out.OPTED_OUT,
            [
                (f"ai_opt_out:all:{KAI}", opt_out.ALL_LABEL),
                (f"ai_opt_out:replies:{KAI}", opt_out.REPLIES_AND_MENTIONS_LABEL),
            ],
        ),
    ],
    ids=["all", "replies-and-mentions", "opted-out"],
)
async def test_open_shows_the_setting_and_the_two_other_choices(state, heading, offered):
    event = _click(opt_out.custom_id(opt_out.OPEN, KAI), KAI)

    await opt_out.handle_interaction(event, _service(state))

    content, buttons = await _shown(event)
    assert heading in content
    assert opt_out.EXPLANATION in content
    assert buttons == offered


async def test_a_deletion_stays_locked_with_no_choices():
    event = _click(opt_out.custom_id(opt_out.OPEN, KAI), KAI)

    await opt_out.handle_interaction(event, _service(DELETED))

    content, buttons = await _shown(event)
    assert opt_out.OPTED_OUT_BY_DELETION in content
    assert buttons == []


@pytest.mark.parametrize(
    ("action", "visibility", "state"),
    [
        (opt_out.ALL, VISIBILITY_ALL, ALL),
        (opt_out.REPLIES_AND_MENTIONS, VISIBILITY_REPLIES_AND_MENTIONS, SELECTIVE),
        (opt_out.SET, VISIBILITY_OPTED_OUT, OPTED_OUT),
        (opt_out.CLEAR, VISIBILITY_ALL, ALL),
    ],
    ids=["all", "replies-and-mentions", "opt-out", "older-opt-back-in-button"],
)
async def test_each_choice_sets_the_clicking_persons_setting(action, visibility, state):
    service = _service(state)
    event = _click(opt_out.custom_id(action, KAI), KAI)

    await opt_out.handle_interaction(event, service)

    service.set_visibility.assert_awaited_once_with(str(KAI), visibility)
    assert (
        event.interaction.create_initial_response.await_args.args[0]
        == hikari.ResponseType.DEFERRED_MESSAGE_UPDATE
    )


@pytest.mark.parametrize(
    "action", [opt_out.ALL, opt_out.REPLIES_AND_MENTIONS, opt_out.SET, opt_out.CLEAR]
)
async def test_nobody_else_can_change_the_setting(action):
    service = _service(ALL)
    event = _click(opt_out.custom_id(action, KAI), NIA)

    await opt_out.handle_interaction(event, service)

    service.set_visibility.assert_not_awaited()
    assert event.interaction.create_initial_response.await_args.args[1] == opt_out.NOT_YOURS


async def test_choosing_replies_and_mentions_restricts_at_once():
    cache = get_blocked_users()
    cache.load(6, [])
    event = _click(opt_out.custom_id(opt_out.REPLIES_AND_MENTIONS, KAI), KAI)

    await opt_out.handle_interaction(event, _service(SELECTIVE))

    assert not cache.is_opted_out(KAI)
    assert cache.is_blocked(KAI, KAI_ASIDE_ID)
    assert not cache.is_blocked(KAI, KAI_ASIDE_ID, directed=True)


async def test_opting_out_blocks_at_once():
    cache = get_blocked_users()
    cache.load(6, [])
    event = _click(opt_out.custom_id(opt_out.SET, KAI), KAI)

    await opt_out.handle_interaction(event, _service(OPTED_OUT))

    assert cache.is_opted_out(KAI)
    assert cache.is_blocked(KAI, KAI_ASIDE_ID, directed=True)


async def test_widening_waits_for_the_next_list():
    cache = get_blocked_users()
    cache.load(6, [], directed_only_user_ids=[KAI])
    event = _click(opt_out.custom_id(opt_out.ALL, KAI), KAI)

    await opt_out.handle_interaction(event, _service(ALL))

    assert cache.is_blocked(KAI, KAI_ASIDE_ID)


async def test_a_deleted_person_choosing_is_still_shown_the_lock():
    cache = get_blocked_users()
    cache.load(6, [])
    event = _click(opt_out.custom_id(opt_out.ALL, KAI), KAI)

    await opt_out.handle_interaction(event, _service(DELETED))

    content, buttons = await _shown(event)
    assert opt_out.OPTED_OUT_BY_DELETION in content
    assert buttons == []
    assert cache.is_opted_out(KAI)


async def test_the_service_sends_the_setting_in_the_body():
    response = SimpleNamespace(
        json=lambda: {
            "opted_out": False,
            "source": None,
            "revision": 8,
            "visibility": VISIBILITY_REPLIES_AND_MENTIONS,
        }
    )
    api = SimpleNamespace(put=AsyncMock(return_value=response))

    state = await PrivacyApiService(api).set_visibility(
        str(KAI), VISIBILITY_REPLIES_AND_MENTIONS
    )

    assert state == OptOut(False, None, revision=8, visibility=VISIBILITY_REPLIES_AND_MENTIONS)
    api.put.assert_awaited_once_with(
        "/privacy/visibility",
        json_data={"discord_user_id": str(KAI), "visibility": VISIBILITY_REPLIES_AND_MENTIONS},
    )
