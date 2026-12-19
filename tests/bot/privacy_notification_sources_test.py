"""``source_message_ids`` on the wire: every message a watcher summary was
written from, so the agent worker can check each one against members'
privacy choices before its model reads the summary.

Sent only with ``PROACTIVE_SEND_SOURCE_MESSAGE_IDS`` on, since a worker
that predates the field rejects an envelope carrying it.
"""

from __future__ import annotations

import json
from datetime import UTC
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jsonschema
import pytest
from pydantic import ValidationError

from smarter_dev.bot.plugins import proactive
from smarter_dev.bot.proactive.contracts import MAX_SOURCE_MESSAGE_IDS
from smarter_dev.bot.proactive.contracts import WITHHELD_SUMMARY
from smarter_dev.bot.proactive.contracts import NotificationEnvelope
from smarter_dev.bot.proactive.message_privacy import MessageFacts
from smarter_dev.bot.proactive.notifications import mention_notification
from smarter_dev.bot.proactive.notifications import new_post_notification
from smarter_dev.bot.proactive.notifications import watcher_summary_notification
from smarter_dev.bot.proactive.types import ChannelMessage

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((ROOT / "contracts/proactive/v1/notification.schema.json").read_text())
T0 = datetime(2026, 10, 3, 12, 0, tzinfo=UTC)
KAI = "111111111111111111"
GUILD = "123"
CHANNEL = "456"


def _message(message_id: str, *, addressed: bool = False) -> ChannelMessage:
    return ChannelMessage(
        id=message_id,
        timestamp=T0,
        author_id=KAI,
        author_name="kai",
        author_display="kai",
        is_bot=False,
        content="what does this flag do?",
        reply_to_id=None,
        mention_user_ids=(),
        mention_everyone=False,
        attachment_count=0,
        sticker_count=0,
        message_type=0,
        addressed_to_bot=addressed,
    )


def _summary(source_ids: list[str]):
    return watcher_summary_notification(
        summary="kai asks about a flag",
        message_ids=source_ids[-1:],
        wake=True,
        created_at=T0,
        channel_id=CHANNEL,
        channel_name="general",
        sources=tuple(MessageFacts(message_id, KAI, False) for message_id in source_ids),
    )


def _wire(envelope: NotificationEnvelope) -> dict:
    return json.loads(envelope.model_dump_json())


def test_sources_stay_off_the_wire_unless_the_setting_is_on():
    envelope = NotificationEnvelope.from_notification(_summary(["10", "11"]), guild_id=GUILD)

    assert "source_message_ids" not in _wire(envelope)
    jsonschema.validate(_wire(envelope), SCHEMA)


def test_a_watcher_summary_names_every_message_it_was_written_from():
    envelope = NotificationEnvelope.from_notification(
        _summary(["10", "11", "12"]), guild_id=GUILD, send_source_message_ids=True
    )

    assert _wire(envelope)["source_message_ids"] == ["10", "11", "12"]
    assert envelope.body.startswith("Watcher summary: kai asks about a flag")
    jsonschema.validate(_wire(envelope), SCHEMA)


def test_a_forum_openers_only_source_is_the_opener():
    opener = new_post_notification(_message("77"), channel_id=CHANNEL, channel_name="help")

    envelope = NotificationEnvelope.from_notification(
        opener, guild_id=GUILD, send_source_message_ids=True
    )

    assert _wire(envelope)["source_message_ids"] == ["77"]


def test_a_mention_carries_no_sources():
    mention = mention_notification(
        _message("13", addressed=True), channel_id=CHANNEL, channel_name="general"
    )

    envelope = NotificationEnvelope.from_notification(
        mention, guild_id=GUILD, send_source_message_ids=True
    )

    assert "source_message_ids" not in _wire(envelope)


def test_a_summary_with_unknown_sources_carries_none():
    unsourced = watcher_summary_notification(
        summary="kai asks about a flag",
        message_ids=["12"],
        wake=True,
        created_at=T0,
        channel_id=CHANNEL,
        channel_name="general",
    )

    envelope = NotificationEnvelope.from_notification(
        unsourced, guild_id=GUILD, send_source_message_ids=True
    )

    assert "source_message_ids" not in _wire(envelope)


def test_a_summary_with_too_many_sources_is_withheld_without_them():
    too_many = [str(1000 + offset) for offset in range(MAX_SOURCE_MESSAGE_IDS + 1)]

    envelope = NotificationEnvelope.from_notification(
        _summary(too_many), guild_id=GUILD, send_source_message_ids=True
    )

    assert "source_message_ids" not in _wire(envelope)
    assert envelope.body == WITHHELD_SUMMARY
    assert "kai asks" not in _wire(envelope)["body"]


@pytest.mark.parametrize(
    "sources",
    [
        ["10", "10"],
        ["not-a-snowflake"],
        [str(offset) for offset in range(MAX_SOURCE_MESSAGE_IDS + 1)],
    ],
)
def test_the_envelope_rejects_malformed_sources(sources):
    envelope = _wire(
        NotificationEnvelope.from_notification(_summary(["10"]), guild_id=GUILD)
    )

    with pytest.raises(ValidationError):
        NotificationEnvelope.model_validate({**envelope, "source_message_ids": sources})


def test_sources_survive_a_round_trip():
    envelope = NotificationEnvelope.from_notification(
        _summary(["10", "11"]), guild_id=GUILD, send_source_message_ids=True
    )

    parsed = NotificationEnvelope.model_validate_json(envelope.model_dump_json())

    assert parsed.source_message_ids == ("10", "11")


@pytest.mark.parametrize("setting", ["1", None])
async def test_the_runtime_sends_sources_only_with_the_setting_on(monkeypatch, setting):
    monkeypatch.setenv(proactive.EXTERNAL_GUILDS_ENV_VAR, GUILD)
    if setting is None:
        monkeypatch.delenv(proactive.SEND_SOURCE_MESSAGE_IDS_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(proactive.SEND_SOURCE_MESSAGE_IDS_ENV_VAR, setting)
    run = proactive.ProactiveRuntime(SimpleNamespace(), start_consumers=False)
    published = []
    run.redis_notification_queue = lambda: SimpleNamespace(
        set_execution_owner=AsyncMock(),
        publish=AsyncMock(side_effect=lambda envelope, **_: published.append(envelope)),
        publish_shadow=AsyncMock(side_effect=published.append),
    )
    run._inherits_from_parent = AsyncMock(return_value=False)

    await run.enqueue_notification(GUILD, _summary(["10", "11"]))

    [envelope] = published
    sent = _wire(envelope)
    if setting is None:
        assert "source_message_ids" not in sent
    else:
        assert sent["source_message_ids"] == ["10", "11"]
