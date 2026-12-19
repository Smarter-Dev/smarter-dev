"""Mention and reply notifications name their channel's stable id next to
its name, so the agent worker can check where a message came from even
when the brief's privacy metadata is lost."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime

from smarter_dev.bot.proactive.notifications import mention_notification
from smarter_dev.bot.proactive.notifications import mode_change_notification
from smarter_dev.bot.proactive.notifications import render_notifications
from smarter_dev.bot.proactive.notifications import reply_notification
from smarter_dev.bot.proactive.types import ChannelMessage

T0 = datetime(2026, 10, 3, 12, 0, tzinfo=UTC)
CHANNEL_ID = "456456456456456456"


def _message() -> ChannelMessage:
    return ChannelMessage(
        id="789",
        timestamp=T0,
        author_id="111",
        author_name="kai",
        author_display="kai",
        is_bot=False,
        content="@bot what does this flag do?",
        reply_to_id=None,
        mention_user_ids=(),
        mention_everyone=False,
        attachment_count=0,
        sticker_count=0,
        message_type=0,
        addressed_to_bot=True,
    )


def test_a_mention_header_names_the_channel_and_its_id():
    item = mention_notification(_message(), CHANNEL_ID, "python-help")

    rendered = render_notifications([item])

    assert (
        f"[#python-help] [channel_id={CHANNEL_ID}] [2026-10-03T12:00:00Z, mention]"
        in rendered
    )


def test_a_reply_header_names_the_channel_and_its_id():
    item = reply_notification(_message(), None, CHANNEL_ID, "python-help")

    rendered = render_notifications([item])

    assert (
        f"[#python-help] [channel_id={CHANNEL_ID}] [2026-10-03T12:00:00Z, reply_to_bot]"
        in rendered
    )


def test_a_mention_without_a_channel_name_shows_the_id_once():
    item = mention_notification(_message(), CHANNEL_ID, "")

    rendered = render_notifications([item])

    assert f"[#{CHANNEL_ID}] [2026-10-03T12:00:00Z, mention]" in rendered
    assert "channel_id=" not in rendered


def test_other_notification_headers_are_unchanged():
    item = mode_change_notification(
        mode="active", cause="mention", until=None, created_at=T0,
        channel_id=CHANNEL_ID, channel_name="python-help",
    )

    rendered = render_notifications([item])

    assert "[#python-help] [2026-10-03T12:00:00Z, mode_change]" in rendered
    assert "channel_id=" not in rendered
