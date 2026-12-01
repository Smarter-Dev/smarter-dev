"""Tests for a jam's launch: its tags at the start, and its launch message."""

from __future__ import annotations

import asyncio
from datetime import datetime
from datetime import timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from smarter_dev.web.discord_admin_client import DiscordAdminError
from smarter_dev.web.jams import launch
from smarter_dev.web.jams import store
from smarter_dev.web.models import JAM_MESSAGE_LAUNCH
from smarter_dev.web.models import Jam
from smarter_dev.web.models import JamMessage
from tests.web.jam_helpers import GUILD
from tests.web.jam_helpers import START
from tests.web.jam_helpers import FakeDiscord
from tests.web.jam_helpers import discord_error
from tests.web.jam_helpers import make_jam
from tests.web.jam_helpers import make_message
from tests.web.jam_helpers import make_setup

_CLIENT = "smarter_dev.web.jams.launch.get_admin_discord_client"
_OTHER_GUILD = "222222222222222222"
_END = START + timedelta(days=33)
_MINUTE = timedelta(minutes=1)


class _CountingDiscord(FakeDiscord):
    """A guild that counts how many setup runs read it."""

    def __init__(self) -> None:
        super().__init__()
        self.runs = 0

    async def get_guild_channels(self, guild_id: str):
        self.runs += 1
        # Lets a second request run here, as a real network call would.
        await asyncio.sleep(0)
        return await super().get_guild_channels(guild_id)

    async def set_forum_tags(self, channel_id, tags, *, reason):
        await asyncio.sleep(0)
        return await super().set_forum_tags(channel_id, tags, reason=reason)


@pytest.fixture
def discord():
    guild = _CountingDiscord()
    with patch(_CLIENT, return_value=guild):
        yield guild


async def _seed(
    db_session, *, message: str | None = None, launched_at=None, **overrides
) -> Jam:
    """A jam, with a launch message written before any launch if one is given."""
    jam = make_jam(**overrides)
    db_session.add(jam)
    await db_session.commit()
    if message is not None:
        async with store.guild_lock(db_session, jam.guild_id):
            assert await launch.save_launch_message(db_session, jam, message) is None
    if launched_at is not None:
        jam.launched_at = launched_at
        await db_session.commit()
    return jam


async def _fresh(db_session, jam: Jam) -> Jam:
    await db_session.refresh(jam)
    return jam


async def _launch_message(db_session, jam: Jam) -> JamMessage | None:
    return await launch.get_launch_message(db_session, jam.id)


def _tag_names(discord: FakeDiscord) -> list[str]:
    return sorted(tag["name"] for tags in discord.tags.values() for tag in tags)


def _when(moment: datetime | None) -> datetime | None:
    return None if moment is None else store.as_utc(moment)


# -- where a jam is with its launch -------------------------------------------


@pytest.mark.parametrize(
    ("jam", "now", "state"),
    [
        ({}, START - timedelta(seconds=1), launch.WAITING),
        ({}, START, launch.DUE),
        ({"launch_error": "No."}, START + _MINUTE, launch.FAILED),
        ({}, _END, launch.DUE),
        ({}, _END + timedelta(seconds=1), launch.MISSED),
        ({"launch_error": "No."}, _END + timedelta(seconds=1), launch.MISSED),
        ({"launched_at": START}, START + _MINUTE, launch.LAUNCHED),
        ({"launched_at": START}, _END + timedelta(days=9), launch.LAUNCHED),
    ],
)
def test_launch_state(jam, now, state):
    assert launch.launch_state(make_jam(**jam), now) == state


# -- the automatic launch -----------------------------------------------------


async def test_nothing_is_launched_before_the_start(db_session, discord):
    jam = await _seed(db_session, message="We are open!")

    outcomes = await launch.launch_due_jams(db_session, START - timedelta(seconds=1))

    assert outcomes == []
    assert discord.runs == 0 and discord.calls == []
    assert (await _fresh(db_session, jam)).launched_at is None
    assert await store.claim_due_messages(db_session, START - _MINUTE) == []


async def test_a_jam_is_launched_at_its_start_with_everything_it_needs(
    db_session, discord
):
    jam = await _seed(db_session)

    outcomes = await launch.launch_due_jams(db_session, START)

    assert outcomes == [launch.LaunchOutcome(jam_id=jam.id, guild_id=GUILD, error=None)]
    assert outcomes[0].ok
    jam = await _fresh(db_session, jam)
    assert _when(jam.launched_at) == START
    assert _when(jam.launch_tried_at) == START
    assert jam.launch_error is None
    # The shared pieces were missing too, so the launch made them.
    assert len(discord.created("create_guild_channel")) == 4
    assert len(discord.created("create_guild_role")) == 1
    assert _tag_names(discord) == ["2026", "Holiday Jam"]
    assert jam.showcase_tag_id and jam.year_tag_id


async def test_a_launch_runs_once(db_session, discord):
    jam = await _seed(db_session, message="We are open!")

    await launch.launch_due_jams(db_session, START)
    calls = list(discord.calls)
    for later in (START + timedelta(seconds=30), START + _MINUTE, START + 5 * _MINUTE):
        assert await launch.launch_due_jams(db_session, later) == []

    assert discord.runs == 1
    assert discord.calls == calls
    assert _when((await _fresh(db_session, jam)).launched_at) == START
    assert len(await store.claim_due_messages(db_session, START + 5 * _MINUTE)) == 1
    assert await store.claim_due_messages(db_session, START + 6 * _MINUTE) == []


async def test_a_launch_with_existing_pieces_creates_nothing(db_session, discord):
    """A jam made before launches existed already has its tags."""
    jam = await _seed(db_session)
    await launch.set_up_jam(db_session, jam, START - timedelta(days=3))
    jam = await _fresh(db_session, jam)
    tags = (jam.showcase_tag_id, jam.year_tag_id)
    assert all(tags) and jam.launched_at is None and jam.launch_tried_at is None
    calls = list(discord.calls)

    [outcome] = await launch.launch_due_jams(db_session, START)

    assert outcome.ok
    assert discord.calls == calls
    jam = await _fresh(db_session, jam)
    assert (jam.showcase_tag_id, jam.year_tag_id) == tags
    assert _when(jam.launched_at) == START


async def test_a_failed_launch_keeps_its_reason_and_holds_the_message(
    db_session, discord
):
    jam = await _seed(db_session, message="We are open!")
    discord.fail["set_forum_tags"] = discord_error(500)

    [outcome] = await launch.launch_due_jams(db_session, START)

    assert not outcome.ok
    assert "tag" in outcome.error
    jam = await _fresh(db_session, jam)
    assert jam.launched_at is None
    assert jam.launch_error == outcome.error
    assert _when(jam.launch_tried_at) == START
    assert launch.launch_state(jam, START + timedelta(seconds=5)) == launch.FAILED
    # Held: the message is due by its send time, and still not handed out.
    assert await store.claim_due_messages(db_session, START + _MINUTE) == []
    message = await _launch_message(db_session, jam)
    assert (message.status, message.error) == ("pending", None)


async def test_a_failed_launch_is_tried_again_each_minute_until_it_works(
    db_session, discord
):
    jam = await _seed(db_session, message="We are open!")
    discord.fail["set_forum_tags"] = discord_error(500)
    await launch.launch_due_jams(db_session, START)

    # Asked again within the minute: left alone.
    assert await launch.launch_due_jams(db_session, START + timedelta(seconds=30)) == []
    assert discord.runs == 1

    [second] = await launch.launch_due_jams(db_session, START + _MINUTE)
    assert not second.ok and discord.runs == 2
    assert await store.claim_due_messages(db_session, START + _MINUTE) == []

    del discord.fail["set_forum_tags"]
    worked = START + 2 * _MINUTE
    [third] = await launch.launch_due_jams(db_session, worked)

    assert third.ok and discord.runs == 3
    jam = await _fresh(db_session, jam)
    assert _when(jam.launched_at) == worked
    assert jam.launch_error is None
    # The shared pieces made by the first try were not made again.
    assert len(discord.created("create_guild_channel")) == 4
    assert len(discord.created("create_guild_role")) == 1
    [outgoing] = await store.claim_due_messages(db_session, worked)
    assert outgoing.content == "We are open!"
    assert await store.claim_due_messages(db_session, worked + _MINUTE) == []
    assert await launch.launch_due_jams(db_session, worked + 5 * _MINUTE) == []


async def test_a_launch_that_took_longer_than_the_send_limit_still_posts_the_message(
    db_session, discord
):
    jam = await _seed(db_session, message="We are open!")
    other = make_message(jam, content="Scheduled for the start")
    db_session.add(other)
    await db_session.commit()
    discord.fail["get_guild_channels"] = discord_error(503)
    await launch.launch_due_jams(db_session, START)
    late = START + store.MAX_SEND_DELAY + timedelta(hours=1)
    del discord.fail["get_guild_channels"]

    [outcome] = await launch.launch_due_jams(db_session, late)

    assert outcome.ok
    message = await _launch_message(db_session, jam)
    assert _when(message.send_at) == late
    # A minute later the bot claims: the launch message is posted, and it
    # pings the role.
    [outgoing] = await store.claim_due_messages(db_session, late + _MINUTE)
    assert outgoing.id == message.id
    assert outgoing.role_id is not None
    # An ordinary message scheduled for the start is too late, as before.
    await db_session.refresh(other)
    assert other.status == "failed"
    assert "6 hours" in other.error


async def test_a_jam_whose_start_is_already_past_launches_on_the_next_poll(
    db_session, discord
):
    now = START + timedelta(days=2)
    jam = await _seed(db_session, message="We are open!")

    [outcome] = await launch.launch_due_jams(db_session, now)

    assert outcome.ok
    assert _when((await _fresh(db_session, jam)).launched_at) == now
    [outgoing] = await store.claim_due_messages(db_session, now)
    assert outgoing.content == "We are open!"


async def test_a_jam_that_is_over_is_not_launched_by_itself(db_session, discord):
    jam = await _seed(db_session, message="We are open!")
    after = _END + timedelta(days=1)

    assert await launch.launch_due_jams(db_session, after) == []

    assert discord.runs == 0
    assert (await _fresh(db_session, jam)).launched_at is None
    assert await store.claim_due_messages(db_session, after) == []


async def test_finish_setup_on_a_jam_that_is_over_does_not_announce_it(
    db_session, discord
):
    jam = await _seed(db_session, message="We are open!")
    after = _END + timedelta(days=1)

    report = await launch.set_up_jam(db_session, jam, after)

    assert report.ok
    assert _when((await _fresh(db_session, jam)).launched_at) == after
    assert await store.claim_due_messages(db_session, after) == []
    message = await _launch_message(db_session, jam)
    assert message.status == "failed"
    assert "6 hours" in message.error


async def test_a_launched_jam_is_never_launched_or_announced_again(db_session, discord):
    """What the migration leaves for a jam that had started: launched, no message."""
    running = await _seed(db_session, launched_at=START)
    over = await _seed(
        db_session,
        guild_id=_OTHER_GUILD,
        starts_at=START - timedelta(days=90),
        submissions_close_at=START - timedelta(days=60),
        launched_at=START - timedelta(days=90),
    )

    for now in (START + _MINUTE, START + timedelta(days=5)):
        assert await launch.launch_due_jams(db_session, now) == []
        assert await store.claim_due_messages(db_session, now) == []

    assert discord.runs == 0 and discord.calls == []
    assert _when((await _fresh(db_session, running)).launched_at) == START
    assert (await _fresh(db_session, over)).launch_tried_at is None


async def test_one_jam_that_fails_does_not_stop_the_next(db_session, discord):
    first = await _seed(db_session, starts_at=START - timedelta(hours=1))
    second = await _seed(db_session, guild_id=_OTHER_GUILD)
    real = launch.run_jam_setup

    async def broken_for_the_first(client, setup, jam=None, **options):
        if jam.id == first.id:
            raise RuntimeError("boom")
        return await real(client, setup, jam, **options)

    with patch.object(launch, "run_jam_setup", broken_for_the_first):
        outcomes = await launch.launch_due_jams(db_session, START)

    assert [(outcome.jam_id, outcome.ok) for outcome in outcomes] == [
        (first.id, False),
        (second.id, True),
    ]
    first = await _fresh(db_session, first)
    assert first.launched_at is None
    assert "unexpected error" in first.launch_error
    assert _when(first.launch_tried_at) == START
    assert _when((await _fresh(db_session, second)).launched_at) == START
    # It waits its minute like any failed try, then is tried again.
    assert await launch.launch_due_jams(db_session, START + timedelta(seconds=20)) == []
    [again] = await launch.launch_due_jams(db_session, START + _MINUTE)
    assert again.ok and again.jam_id == first.id


async def test_a_launch_without_a_bot_token_fails_with_that_reason(db_session):
    jam = await _seed(db_session)

    with patch(_CLIENT, side_effect=DiscordAdminError("no token")):
        [outcome] = await launch.launch_due_jams(db_session, START)

    assert outcome.error == "The Discord bot token is not configured."
    jam = await _fresh(db_session, jam)
    assert jam.launched_at is None
    assert jam.launch_error == outcome.error


# -- one launch at a time -----------------------------------------------------


async def test_two_polls_at_once_launch_a_jam_once(db_session, test_engine, discord):
    jam = await _seed(db_session, message="We are open!")

    async with AsyncSession(test_engine, expire_on_commit=False) as other:
        results = await asyncio.gather(
            launch.launch_due_jams(db_session, START),
            launch.launch_due_jams(other, START + timedelta(seconds=1)),
        )

    assert sorted(len(outcomes) for outcomes in results) == [0, 1]
    assert discord.runs == 1
    assert len(discord.created("set_forum_tags")) == 1
    assert _tag_names(discord) == ["2026", "Holiday Jam"]
    assert len(await store.claim_due_messages(db_session, START + _MINUTE)) == 1
    assert await store.claim_due_messages(db_session, START + 2 * _MINUTE) == []
    rows = await db_session.execute(
        select(JamMessage).where(JamMessage.jam_id == jam.id)
    )
    assert len(list(rows.scalars())) == 1


async def test_a_poll_and_finish_setup_at_once_launch_a_jam_once(
    db_session, test_engine, discord
):
    jam = await _seed(db_session, message="We are open!")
    pressed = START + timedelta(seconds=2)

    async with AsyncSession(test_engine, expire_on_commit=False) as other:
        by_hand = await other.get(Jam, jam.id)
        outcomes, report = await asyncio.gather(
            launch.launch_due_jams(db_session, START),
            launch.set_up_jam(other, by_hand, pressed),
        )

    assert report.ok
    # Whichever ran second found the tags there and made nothing.
    assert len(discord.created("set_forum_tags")) == 1
    assert len(discord.created("create_guild_channel")) == 4
    assert _tag_names(discord) == ["2026", "Holiday Jam"]
    launched_at = _when((await _fresh(db_session, jam)).launched_at)
    assert launched_at in (START, pressed)
    assert len(outcomes) == (1 if launched_at == START else 0)
    message = await _launch_message(db_session, jam)
    assert _when(message.send_at) == launched_at
    assert len(await store.claim_due_messages(db_session, pressed)) == 1
    assert await store.claim_due_messages(db_session, pressed + _MINUTE) == []


async def test_a_poll_that_arrives_after_another_launched_the_jam_does_nothing(
    db_session, discord
):
    """The check made again under the lock, with the jam as it is by then."""
    jam = await _seed(db_session)
    stale = START + timedelta(seconds=5)
    await launch.set_up_jam(db_session, jam, START)
    assert discord.runs == 1

    assert await launch.set_up_jam(db_session, jam, stale, only_if_due=True) is None

    assert discord.runs == 1
    assert _when((await _fresh(db_session, jam)).launched_at) == START


# -- "Finish setup" -----------------------------------------------------------


async def test_finish_setup_before_the_start_makes_the_tags_and_launches_nothing(
    db_session, discord
):
    jam = await _seed(db_session, message="We are open!")
    early = START - timedelta(days=2)

    report = await launch.set_up_jam(db_session, jam, early)

    assert report.ok
    assert _tag_names(discord) == ["2026", "Holiday Jam"]
    jam = await _fresh(db_session, jam)
    assert (jam.launched_at, jam.launch_tried_at, jam.launch_error) == (None,) * 3
    message = await _launch_message(db_session, jam)
    assert _when(message.send_at) == START
    assert await store.claim_due_messages(db_session, START - _MINUTE) == []


async def test_finish_setup_after_the_start_is_the_launch(db_session, discord):
    jam = await _seed(db_session, message="We are open!")
    discord.fail["set_forum_tags"] = discord_error(403)
    await launch.launch_due_jams(db_session, START)
    del discord.fail["set_forum_tags"]
    pressed = START + timedelta(seconds=20)

    report = await launch.set_up_jam(db_session, jam, pressed)

    assert report.ok
    jam = await _fresh(db_session, jam)
    assert _when(jam.launched_at) == pressed
    assert jam.launch_error is None
    assert len(await store.claim_due_messages(db_session, pressed)) == 1
    assert await launch.launch_due_jams(db_session, START + _MINUTE) == []


async def test_finish_setup_that_fails_after_the_start_keeps_the_reason(
    db_session, discord
):
    jam = await _seed(db_session)
    discord.fail["set_forum_tags"] = discord_error(403)

    report = await launch.set_up_jam(db_session, jam, START + _MINUTE)

    assert not report.ok
    jam = await _fresh(db_session, jam)
    assert jam.launched_at is None
    assert jam.launch_error
    assert launch.launch_state(jam, START + _MINUTE) == launch.FAILED


async def test_finish_setup_on_a_launched_jam_changes_no_launch(db_session, discord):
    jam = await _seed(db_session, launched_at=START)
    db_session.add(
        make_message(
            jam,
            kind=JAM_MESSAGE_LAUNCH,
            mention_role=True,
            status="sent",
            sent_at=START,
        )
    )
    await db_session.commit()

    report = await launch.set_up_jam(db_session, jam, START + timedelta(days=3))

    assert report.ok
    jam = await _fresh(db_session, jam)
    assert _when(jam.launched_at) == START
    assert jam.launch_tried_at is None
    message = await _launch_message(db_session, jam)
    assert message.status == "sent"
    assert _when(message.send_at) == START


# -- the button for the shared pieces -----------------------------------------


async def test_the_shared_pieces_are_made_without_a_jam(db_session, discord):
    report = await launch.set_up_shared(db_session, GUILD)

    assert report.ok
    assert len(discord.created("create_guild_channel")) == 4
    assert len(discord.created("create_guild_role")) == 1
    assert discord.created("set_forum_tags") == []
    setup = await store.get_setup(db_session, GUILD)
    assert all(
        (
            setup.category_id,
            setup.news_channel_id,
            setup.chat_channel_id,
            setup.showcase_channel_id,
            setup.role_id,
        )
    )


async def test_pressing_the_button_again_makes_nothing(db_session, discord):
    await launch.set_up_shared(db_session, GUILD)
    calls = list(discord.calls)

    report = await launch.set_up_shared(db_session, GUILD)

    assert report.ok
    assert discord.calls == calls
    assert report.created == []


async def test_the_button_makes_only_what_is_missing(db_session, discord):
    await launch.set_up_shared(db_session, GUILD)
    setup = await store.get_setup(db_session, GUILD)
    kept = (setup.category_id, setup.news_channel_id, setup.role_id)
    discord.channels = [
        channel for channel in discord.channels if channel.id != setup.chat_channel_id
    ]
    discord.calls.clear()

    report = await launch.set_up_shared(db_session, GUILD)

    assert report.ok
    [(_, payload, _)] = discord.created("create_guild_channel")
    assert payload["name"] == "jam-chat"
    assert discord.created("create_guild_role") == []
    await db_session.refresh(setup)
    assert (setup.category_id, setup.news_channel_id, setup.role_id) == kept


async def test_a_failed_button_press_reports_it_and_keeps_what_was_made(
    db_session, discord
):
    discord.fail["create_guild_channel:jam-chat"] = discord_error(403)

    report = await launch.set_up_shared(db_session, GUILD)

    assert not report.ok
    assert any("jam-chat" in error for error in report.errors)
    setup = await store.get_setup(db_session, GUILD)
    assert setup.news_channel_id and setup.role_id
    assert setup.chat_channel_id is None
    del discord.fail["create_guild_channel:jam-chat"]

    report = await launch.set_up_shared(db_session, GUILD)

    assert report.ok
    names = [channel.name for channel in discord.channels]
    assert len(names) == len(set(names)) == 4


async def test_two_button_presses_at_once_make_everything_once(
    db_session, test_engine, discord
):
    async with AsyncSession(test_engine, expire_on_commit=False) as other:
        reports = await asyncio.gather(
            launch.set_up_shared(db_session, GUILD),
            launch.set_up_shared(other, GUILD),
        )

    assert all(report.ok for report in reports)
    assert len(discord.created("create_guild_channel")) == 4
    assert len(discord.created("create_guild_role")) == 1


async def test_the_button_without_a_bot_token_says_so(db_session):
    with patch(_CLIENT, side_effect=DiscordAdminError("no token")):
        report = await launch.set_up_shared(db_session, GUILD)

    assert report.errors == ["The Discord bot token is not configured."]
    assert await store.get_setup(db_session, GUILD) is None


# -- the launch message -------------------------------------------------------


async def _save(db_session, jam: Jam, content: str, now=None) -> str | None:
    async with store.guild_lock(db_session, jam.guild_id):
        return await launch.save_launch_message(db_session, jam, content, now)


async def test_a_launch_message_is_a_news_post_that_pings_at_the_start(db_session):
    jam = await _seed(db_session)

    assert await _save(db_session, jam, "We are open!") is None

    message = await _launch_message(db_session, jam)
    assert message.kind == JAM_MESSAGE_LAUNCH
    assert (message.channel_key, message.mention_role) == ("news", True)
    assert (message.content, message.status) == ("We are open!", "pending")
    assert _when(message.send_at) == START


async def test_no_text_means_no_launch_message(db_session):
    jam = await _seed(db_session)

    assert await _save(db_session, jam, "") is None
    assert await _launch_message(db_session, jam) is None

    await _save(db_session, jam, "We are open!")
    assert await _save(db_session, jam, "") is None
    assert await _launch_message(db_session, jam) is None


async def test_saving_again_changes_the_one_message(db_session):
    jam = await _seed(db_session, message="We are open!")

    assert await _save(db_session, jam, "Now open!") is None

    rows = await db_session.execute(select(JamMessage))
    [message] = rows.scalars()
    assert message.content == "Now open!"


async def test_the_launch_message_follows_the_start_until_the_launch(
    db_session, discord
):
    jam = await _seed(db_session, message="We are open!")
    later = START + timedelta(days=3)
    jam.starts_at = later
    await db_session.commit()

    assert await _save(db_session, jam, "We are open!") is None

    message = await _launch_message(db_session, jam)
    assert _when(message.send_at) == later
    # Nothing happens at the old start.
    assert await launch.launch_due_jams(db_session, START + _MINUTE) == []
    assert await store.claim_due_messages(db_session, START + _MINUTE) == []
    assert discord.runs == 0
    # It launches and posts at the new one.
    [outcome] = await launch.launch_due_jams(db_session, later)
    assert outcome.ok
    [outgoing] = await store.claim_due_messages(db_session, later)
    assert outgoing.id == message.id
    assert await store.claim_due_messages(db_session, later + _MINUTE) == []


async def test_a_start_moved_earlier_moves_the_message_too(db_session, discord):
    jam = await _seed(db_session, message="We are open!")
    earlier = START - timedelta(days=3)
    jam.starts_at = earlier
    await db_session.commit()
    await _save(db_session, jam, "We are open!")

    await launch.launch_due_jams(db_session, earlier)

    assert len(await store.claim_due_messages(db_session, earlier)) == 1


async def test_a_launch_message_is_not_claimed_until_the_jam_is_launched(db_session):
    jam = await _seed(db_session, message="We are open!")
    db_session.add(make_setup())
    scheduled = make_message(jam, content="Scheduled")
    db_session.add(scheduled)
    await db_session.commit()

    outgoing = await store.claim_due_messages(db_session, START + _MINUTE)

    assert [message.id for message in outgoing] == [scheduled.id]
    jam.launched_at = START + _MINUTE
    await db_session.commit()
    [launched] = await store.claim_due_messages(db_session, START + 2 * _MINUTE)
    assert launched.content == "We are open!"


async def test_a_posted_launch_message_cannot_be_changed_or_removed(db_session):
    jam = await _seed(db_session, message="We are open!", launched_at=START)
    message = await _launch_message(db_session, jam)
    message.status = "sent"
    await db_session.commit()

    assert await _save(db_session, jam, "We are open!") is None
    assert await _save(db_session, jam, "Something else") == launch.ALREADY_SENT
    assert await _save(db_session, jam, "") == launch.ALREADY_SENT

    message = await _launch_message(db_session, jam)
    assert (message.content, message.status) == ("We are open!", "sent")
    assert not launch.launch_message_is_editable(jam, message)


async def test_a_message_being_posted_is_not_changed_either(db_session):
    jam = await _seed(db_session, message="We are open!", launched_at=START)
    db_session.add(make_setup())
    await db_session.commit()
    assert len(await store.claim_due_messages(db_session, START + _MINUTE)) == 1

    assert await _save(db_session, jam, "") == launch.ALREADY_SENT

    assert (await _launch_message(db_session, jam)).status == "sending"


async def test_a_jam_launched_without_a_message_takes_none_afterwards(db_session):
    jam = await _seed(db_session, launched_at=START)

    assert await _save(db_session, jam, "") is None
    assert await _save(db_session, jam, "Late news") == launch.ALREADY_LAUNCHED

    assert await _launch_message(db_session, jam) is None
    assert not launch.launch_message_is_editable(jam, None)


async def test_a_failed_launch_message_is_queued_again_when_its_text_changes(
    db_session,
):
    jam = await _seed(db_session, message="We are open!", launched_at=START)
    db_session.add(make_setup())
    message = await _launch_message(db_session, jam)
    message.status = "failed"
    message.error = "Discord said no."
    await db_session.commit()
    now = START + timedelta(days=1)

    assert launch.launch_message_is_editable(jam, message)
    assert await _save(db_session, jam, "We are open! (fixed)", now) is None

    message = await _launch_message(db_session, jam)
    assert (message.status, message.error) == ("pending", None)
    assert _when(message.send_at) == now
    [outgoing] = await store.claim_due_messages(db_session, now)
    assert outgoing.content == "We are open! (fixed)"


async def test_the_launch_message_can_change_while_the_launch_is_failing(
    db_session, discord
):
    jam = await _seed(db_session, message="We are open!")
    discord.fail["set_forum_tags"] = discord_error(500)
    await launch.launch_due_jams(db_session, START)

    assert await _save(db_session, jam, "Open, a little late!") is None

    del discord.fail["set_forum_tags"]
    await launch.launch_due_jams(db_session, START + _MINUTE)
    [outgoing] = await store.claim_due_messages(db_session, START + _MINUTE)
    assert outgoing.content == "Open, a little late!"


async def test_a_jam_has_one_launch_message(db_session):
    jam = await _seed(db_session)

    assert launch.launch_message_is_editable(jam, None)
    for text in ("One", "Two", "Three"):
        await _save(db_session, jam, text)

    rows = await db_session.execute(
        select(JamMessage).where(JamMessage.kind == JAM_MESSAGE_LAUNCH)
    )
    assert [message.content for message in rows.scalars()] == ["Three"]


# -- follow-ups: a deleted jam, a late failure note, jams that are over ----------

NOW = START + timedelta(hours=1)


async def test_setup_of_a_jam_deleted_meanwhile_says_it_is_gone(db_session, discord):
    jam = await _seed(db_session, starts_at=NOW - timedelta(minutes=1))
    await db_session.execute(
        delete(Jam).where(Jam.id == jam.id).execution_options(synchronize_session=False)
    )
    await db_session.commit()

    with pytest.raises(launch.JamGone):
        await launch.set_up_jam(db_session, jam, NOW)

    assert discord.calls == []
    # The lock was let go: the next setup for the guild runs.
    assert (await launch.set_up_shared(db_session, GUILD)).ok


async def test_an_unexpected_failure_does_not_overwrite_a_later_try(db_session):
    later = NOW + timedelta(seconds=5)
    jam = await _seed(
        db_session,
        starts_at=NOW - timedelta(minutes=1),
        launch_tried_at=later,
        launch_error="Could not create the tags.",
    )

    await launch._record_unexpected(db_session, jam.id, GUILD, NOW)

    jam = await _fresh(db_session, jam)
    assert jam.launch_error == "Could not create the tags."
    assert _when(jam.launch_tried_at) == later


async def test_an_unexpected_failure_is_noted_over_an_older_try(db_session):
    jam = await _seed(
        db_session,
        starts_at=NOW - timedelta(minutes=10),
        launch_tried_at=NOW - timedelta(minutes=2),
        launch_error="Could not create the tags.",
    )

    await launch._record_unexpected(db_session, jam.id, GUILD, NOW)

    jam = await _fresh(db_session, jam)
    assert jam.launch_error == launch._UNEXPECTED
    assert _when(jam.launch_tried_at) == NOW


async def test_a_jam_that_ended_unlaunched_is_not_read_by_the_poll(db_session, discord):
    await _seed(
        db_session,
        starts_at=NOW - timedelta(days=40),
        submissions_close_at=NOW - timedelta(days=10),
        voting_ends_at=NOW - timedelta(days=3),
    )
    seen = []
    real = launch._launch

    async def spy(session, jam_id, now):
        seen.append(jam_id)
        return await real(session, jam_id, now)

    with patch.object(launch, "_launch", new=spy):
        assert await launch.launch_due_jams(db_session, NOW) == []

    assert seen == []


async def test_a_jam_still_in_its_voting_is_read_by_the_poll(db_session, discord):
    jam = await _seed(
        db_session,
        starts_at=NOW - timedelta(days=40),
        submissions_close_at=NOW - timedelta(days=10),
        voting_ends_at=NOW + timedelta(days=3),
    )

    [outcome] = await launch.launch_due_jams(db_session, NOW)

    assert outcome.ok and outcome.jam_id == jam.id


# -- the showcase forum opens at the launch ------------------------------------

_SEND = 1 << 11
_CLOSED = {"id": GUILD, "type": 0, "allow": "0", "deny": str(_SEND)}
_OPEN = {"id": GUILD, "type": 0, "allow": "0", "deny": "0"}


async def _closed_forum(db_session, discord) -> str:
    """Make the shared pieces, then close the showcase forum as an admin would."""
    assert (await launch.set_up_shared(db_session, GUILD)).ok
    setup = await store.get_or_create_setup(db_session, GUILD)
    forum_id = setup.showcase_channel_id
    await db_session.commit()
    discord.overwrites[forum_id] = [dict(_CLOSED)]
    return forum_id


async def test_the_launch_opens_the_showcase_forum(db_session, discord):
    forum_id = await _closed_forum(db_session, discord)
    jam = await _seed(db_session, message="We are open!")

    [outcome] = await launch.launch_due_jams(db_session, START)

    assert outcome.ok
    assert discord.overwrites[forum_id] == [_OPEN]
    assert _when((await _fresh(db_session, jam)).launched_at) == START


async def test_a_forum_that_cannot_be_opened_holds_the_launch_and_is_retried(
    db_session, discord
):
    forum_id = await _closed_forum(db_session, discord)
    jam = await _seed(db_session, message="We are open!")
    discord.fail["set_channel_overwrite"] = discord_error(403)

    [outcome] = await launch.launch_due_jams(db_session, START)

    assert "Manage Permissions" in outcome.error
    jam = await _fresh(db_session, jam)
    assert jam.launched_at is None and jam.launch_error == outcome.error
    assert discord.overwrites[forum_id] == [_CLOSED]
    assert await store.claim_due_messages(db_session, START + _MINUTE) == []

    del discord.fail["set_channel_overwrite"]
    [outcome] = await launch.launch_due_jams(db_session, START + _MINUTE)

    assert outcome.ok
    assert discord.overwrites[forum_id] == [_OPEN]
    assert len(await store.claim_due_messages(db_session, START + _MINUTE)) == 1


async def test_finish_setup_before_the_start_leaves_the_forum_closed(
    db_session, discord
):
    forum_id = await _closed_forum(db_session, discord)
    jam = await _seed(db_session)

    report = await launch.set_up_jam(db_session, jam, START - timedelta(days=2))

    assert report.ok
    assert discord.overwrites[forum_id] == [_CLOSED]


async def test_finish_setup_on_a_launched_jam_opens_a_forum_closed_again(
    db_session, discord
):
    forum_id = await _closed_forum(db_session, discord)
    jam = await _seed(db_session)
    await launch.launch_due_jams(db_session, START)
    discord.overwrites[forum_id] = [dict(_CLOSED)]

    report = await launch.set_up_jam(db_session, jam, START + timedelta(days=1))

    assert report.ok
    assert discord.overwrites[forum_id] == [_OPEN]


async def test_setup_after_submissions_close_leaves_the_forum_closed(
    db_session, discord
):
    forum_id = await _closed_forum(db_session, discord)
    jam = await _seed(db_session, voting_ends_at=_END + timedelta(days=7))

    report = await launch.set_up_jam(db_session, jam, _END + timedelta(seconds=1))

    assert report.ok
    assert _when((await _fresh(db_session, jam)).launched_at) is not None
    assert discord.overwrites[forum_id] == [_CLOSED]


async def test_the_forum_opens_up_to_the_moment_submissions_close(db_session, discord):
    forum_id = await _closed_forum(db_session, discord)
    jam = await _seed(db_session)

    assert (await launch.set_up_jam(db_session, jam, _END)).ok

    assert discord.overwrites[forum_id] == [_OPEN]


# -- the showcase forum closes when no jam is taking entries -------------------

_AFTER = _END + timedelta(seconds=1)
_RETRY = launch.CLOSE_RETRY_EVERY


async def _open_forum(db_session, discord) -> str:
    """Make the shared pieces; the showcase forum is open, as after a launch."""
    assert (await launch.set_up_shared(db_session, GUILD)).ok
    setup = await store.get_or_create_setup(db_session, GUILD)
    forum_id = setup.showcase_channel_id
    await db_session.commit()
    discord.calls.clear()
    return forum_id


def _writes(discord: FakeDiscord) -> int:
    return len(discord.created("set_channel_overwrite"))


async def test_the_forum_closes_when_the_jam_stops_taking_entries(db_session, discord):
    forum_id = await _open_forum(db_session, discord)
    jam = await _seed(db_session, launched_at=START)

    assert await launch.close_idle_showcases(db_session, _END) == []
    assert discord.calls == []

    [outcome] = await launch.close_idle_showcases(db_session, _AFTER)

    assert outcome == launch.ShowcaseOutcome(guild_id=GUILD, changed=True, error=None)
    assert discord.overwrites[forum_id] == [_CLOSED]
    jam = await _fresh(db_session, jam)
    assert _when(jam.showcase_closed_at) == _AFTER
    assert _when(jam.showcase_close_tried_at) == _AFTER


async def test_the_forum_is_closed_once_and_not_on_every_poll(db_session, discord):
    forum_id = await _open_forum(db_session, discord)
    await _seed(db_session, launched_at=START)
    await launch.close_idle_showcases(db_session, _AFTER)
    # An administrator opens it again by hand; that is theirs to decide.
    discord.overwrites[forum_id] = [dict(_OPEN)]
    discord.calls.clear()

    for later in (_MINUTE, _RETRY, timedelta(days=30)):
        assert await launch.close_idle_showcases(db_session, _AFTER + later) == []

    assert discord.calls == []
    assert discord.overwrites[forum_id] == [_OPEN]


async def test_a_forum_already_closed_is_noted_without_a_write(db_session, discord):
    forum_id = await _closed_forum(db_session, discord)
    discord.calls.clear()
    jam = await _seed(db_session, launched_at=START)
    discord.overwrites[forum_id] = [dict(_CLOSED)]

    [outcome] = await launch.close_idle_showcases(db_session, _AFTER)

    assert outcome.ok and not outcome.changed
    assert _writes(discord) == 0
    assert _when((await _fresh(db_session, jam)).showcase_closed_at) == _AFTER
    assert await launch.close_idle_showcases(db_session, _AFTER + _RETRY) == []


@pytest.mark.parametrize("second_launched", [True, False])
async def test_the_forum_stays_open_while_another_jam_takes_entries(
    db_session, discord, second_launched
):
    forum_id = await _open_forum(db_session, discord)
    first = await _seed(db_session, launched_at=START)
    # Starts before the first closes and closes a week after it. A jam that
    # has started keeps the forum open even before its launch has worked.
    second = await _seed(
        db_session,
        name="Second Jam",
        tag_name="Second Jam",
        starts_at=_END - timedelta(days=1),
        submissions_close_at=_END + timedelta(days=7),
        launched_at=_END - timedelta(days=1) if second_launched else None,
    )

    assert await launch.close_idle_showcases(db_session, _AFTER) == []
    assert await launch.close_idle_showcases(db_session, _AFTER + _RETRY) == []
    assert discord.calls == []
    assert (await _fresh(db_session, first)).showcase_closed_at is None

    last = _END + timedelta(days=7, seconds=1)
    [outcome] = await launch.close_idle_showcases(db_session, last)

    assert outcome.changed
    assert discord.overwrites[forum_id] == [_CLOSED]
    assert _writes(discord) == 1
    assert _when((await _fresh(db_session, first)).showcase_closed_at) == last
    closed_at = _when((await _fresh(db_session, second)).showcase_closed_at)
    assert closed_at == (last if second_launched else None)
    assert await launch.close_idle_showcases(db_session, last + _RETRY) == []


async def test_a_jam_found_taking_entries_under_the_lock_keeps_the_forum_open(
    db_session, discord
):
    """The check made again under the lock, as with a launch."""
    await _open_forum(db_session, discord)
    await _seed(db_session, launched_at=START)
    await _seed(
        db_session,
        name="Second Jam",
        tag_name="Second Jam",
        starts_at=_END,
        submissions_close_at=_END + timedelta(days=7),
    )

    assert await launch._close_showcase(db_session, GUILD, _AFTER) is None

    assert discord.calls == []


async def test_a_guild_whose_jam_never_launched_is_left_alone(db_session, discord):
    forum_id = await _open_forum(db_session, discord)
    jam = await _seed(db_session)

    assert await launch.close_idle_showcases(db_session, _AFTER) == []
    assert await launch._close_showcase(db_session, GUILD, _AFTER) is None

    assert discord.calls == []
    assert discord.overwrites.get(forum_id, []) == []
    assert (await _fresh(db_session, jam)).showcase_close_tried_at is None


@pytest.mark.parametrize("with_setup", [True, False])
async def test_nothing_is_asked_of_discord_for_a_forum_that_does_not_exist(
    db_session, discord, with_setup
):
    if with_setup:
        db_session.add(make_setup(showcase_channel_id=None))
    jam = await _seed(db_session, launched_at=START)

    [outcome] = await launch.close_idle_showcases(db_session, _AFTER)

    assert outcome.ok and not outcome.changed
    assert discord.calls == [] and discord.runs == 0
    assert _when((await _fresh(db_session, jam)).showcase_closed_at) == _AFTER
    assert await launch.close_idle_showcases(db_session, _AFTER + _RETRY) == []


async def test_a_close_that_fails_is_tried_again_later_until_it_works(
    db_session, discord, caplog
):
    forum_id = await _open_forum(db_session, discord)
    jam = await _seed(db_session, launched_at=START)
    discord.fail["set_channel_overwrite"] = discord_error(403)

    [outcome] = await launch.close_idle_showcases(db_session, _AFTER)

    assert not outcome.ok and not outcome.changed
    assert "Manage Permissions and Create Posts" in outcome.error
    assert outcome.error in caplog.text
    jam = await _fresh(db_session, jam)
    assert jam.showcase_closed_at is None
    assert _when(jam.showcase_close_tried_at) == _AFTER
    assert discord.overwrites.get(forum_id, []) == []

    # Not on every poll.
    discord.fail.clear()
    almost = _AFTER + _RETRY - timedelta(seconds=1)
    assert await launch.close_idle_showcases(db_session, almost) == []
    assert discord.overwrites.get(forum_id, []) == []

    [outcome] = await launch.close_idle_showcases(db_session, _AFTER + _RETRY)

    assert outcome.ok and outcome.changed
    assert discord.overwrites[forum_id] == [_CLOSED]
    assert _when((await _fresh(db_session, jam)).showcase_closed_at) == _AFTER + _RETRY


async def test_a_close_without_a_bot_token_fails_with_that_reason(db_session, discord):
    await _open_forum(db_session, discord)
    jam = await _seed(db_session, launched_at=START)

    with patch(_CLIENT, side_effect=DiscordAdminError("no token")):
        [outcome] = await launch.close_idle_showcases(db_session, _AFTER)

    assert outcome.error == "The Discord bot token is not configured."
    assert (await _fresh(db_session, jam)).showcase_closed_at is None


async def test_one_guild_that_breaks_does_not_stop_the_next(db_session, discord):
    await _open_forum(db_session, discord)
    assert (await launch.set_up_shared(db_session, _OTHER_GUILD)).ok
    mine = await _seed(db_session, launched_at=START)
    theirs = await _seed(db_session, guild_id=_OTHER_GUILD, launched_at=START)
    real = launch.close_showcase

    async def broken_for_the_first(client, setup):
        if setup.guild_id == GUILD:
            raise RuntimeError("boom")
        return await real(client, setup)

    with patch.object(launch, "close_showcase", broken_for_the_first):
        outcomes = await launch.close_idle_showcases(db_session, _AFTER)

    assert [(o.guild_id, o.ok, o.changed) for o in outcomes] == [
        (GUILD, False, False),
        (_OTHER_GUILD, True, True),
    ]
    assert "unexpected error" in outcomes[0].error
    mine, theirs = await _fresh(db_session, mine), await _fresh(db_session, theirs)
    # The broken one waits its turn like any failed try.
    assert mine.showcase_closed_at is None
    assert _when(mine.showcase_close_tried_at) == _AFTER
    assert _when(theirs.showcase_closed_at) == _AFTER


async def test_a_database_failure_while_closing_is_survived(db_session, discord):
    await _open_forum(db_session, discord)
    jam = await _seed(db_session, launched_at=START)

    with patch.object(launch.store, "get_setup", side_effect=RuntimeError("boom")):
        assert await launch.close_idle_showcases(db_session, _AFTER) == []
    with patch.object(launch, "_guilds_to_close", side_effect=RuntimeError("boom")):
        assert await launch.close_idle_showcases(db_session, _AFTER) == []

    assert (await _fresh(db_session, jam)).showcase_closed_at is None
    # The session still works, and the next poll closes the forum.
    [outcome] = await launch.close_idle_showcases(db_session, _AFTER)
    assert outcome.changed


async def test_two_polls_at_once_close_the_forum_once(db_session, test_engine, discord):
    forum_id = await _open_forum(db_session, discord)
    await _seed(db_session, launched_at=START)

    async with AsyncSession(test_engine, expire_on_commit=False) as other:
        results = await asyncio.gather(
            launch.close_idle_showcases(db_session, _AFTER),
            launch.close_idle_showcases(other, _AFTER + timedelta(seconds=1)),
        )

    assert sorted(len(outcomes) for outcomes in results) == [0, 1]
    assert _writes(discord) == 1
    assert discord.overwrites[forum_id] == [_CLOSED]


async def test_a_jam_whose_deadline_is_moved_later_closes_the_forum_again(
    db_session, discord
):
    forum_id = await _open_forum(db_session, discord)
    jam = await _seed(db_session, launched_at=START)
    await launch.close_idle_showcases(db_session, _AFTER)
    # The deadline moves a week on and the forum is opened for it.
    jam.submissions_close_at = _END + timedelta(days=7)
    await db_session.commit()
    discord.overwrites[forum_id] = [dict(_OPEN)]

    assert await launch.close_idle_showcases(db_session, _AFTER + _MINUTE) == []
    assert (await _fresh(db_session, jam)).showcase_closed_at is None
    assert discord.overwrites[forum_id] == [_OPEN]

    last = _END + timedelta(days=7, seconds=1)
    [outcome] = await launch.close_idle_showcases(db_session, last)

    assert outcome.changed
    assert discord.overwrites[forum_id] == [_CLOSED]


async def test_a_launch_opens_the_forum_the_last_jam_closed(db_session, discord):
    forum_id = await _open_forum(db_session, discord)
    await _seed(db_session, launched_at=START)
    await launch.close_idle_showcases(db_session, _AFTER)
    start = _END + timedelta(days=30)
    await _seed(
        db_session,
        name="Next Jam",
        tag_name="Next Jam",
        starts_at=start,
        submissions_close_at=start + timedelta(days=7),
    )

    [outcome] = await launch.launch_due_jams(db_session, start)
    closes = await launch.close_idle_showcases(db_session, start)

    assert outcome.ok and closes == []
    assert discord.overwrites[forum_id] == [_OPEN]
