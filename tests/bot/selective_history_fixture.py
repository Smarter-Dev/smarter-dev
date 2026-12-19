"""A guild history the embedded proactive agent saved, for the agent worker
to import (smarter-dev #2, worker #4).

One wake of the real agent, through the real consumer and the real save
path (``ProactiveHistoryStore.write_guild``), over kai's mixed history from
``privacy_reply_mention_proactive_test``: the wake brief, channel history,
two lookups, a skim and a mid-wake notification read. kai allowed every
message when it was saved; a reader that applies "replies and mentions
only" must keep exactly kai's @mention and no-ping reply.

Regenerate the committed files with::

    uv run --all-groups python -m tests.bot.selective_history_fixture
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fakeredis import FakeAsyncRedis
from pydantic_ai.messages import ModelMessage

from smarter_dev.bot.privacy.blocked_users import get_blocked_users
from smarter_dev.bot.privacy.gate import checked_ledgered_text
from smarter_dev.bot.proactive import adapter
from smarter_dev.bot.proactive.agent import AgentDeps
from smarter_dev.bot.proactive.agent import KimiAgentRunner
from smarter_dev.bot.proactive.agent import build_kimi_agent
from smarter_dev.bot.proactive.environment import ChannelEnvironment
from smarter_dev.bot.proactive.environment import InstructionStore
from smarter_dev.bot.proactive.history_store import ProactiveHistoryStore
from smarter_dev.bot.proactive.message_privacy import LEDGER_KEY
from smarter_dev.bot.proactive.notifications import NotificationQueue
from smarter_dev.bot.proactive.notifications import render_ledgered_notifications
from smarter_dev.bot.proactive.notifications import watcher_summary_notification
from smarter_dev.bot.proactive.types import ActivationContext
from tests.bot.privacy_reply_mention_proactive_test import BOT
from tests.bot.privacy_reply_mention_proactive_test import CHANNEL
from tests.bot.privacy_reply_mention_proactive_test import HISTORY_CALL
from tests.bot.privacy_reply_mention_proactive_test import KAI
from tests.bot.privacy_reply_mention_proactive_test import KAI_FOLLOW_UP_MESSAGE
from tests.bot.privacy_reply_mention_proactive_test import KAI_TO_NIA_MESSAGE
from tests.bot.privacy_reply_mention_proactive_test import LOOKUP_ASIDE_CALL
from tests.bot.privacy_reply_mention_proactive_test import LOOKUP_MENTION_CALL
from tests.bot.privacy_reply_mention_proactive_test import NIA
from tests.bot.privacy_reply_mention_proactive_test import SKIM_CALL
from tests.bot.privacy_reply_mention_proactive_test import SKIM_SUMMARY
from tests.bot.privacy_reply_mention_proactive_test import T0
from tests.bot.privacy_reply_mention_proactive_test import WINDOW
from tests.bot.privacy_reply_mention_proactive_test import _brief_notifications
from tests.bot.privacy_reply_mention_proactive_test import _tool_calls_model

GUILD = "333333333333333333"
FIXTURES = Path(__file__).parent / "fixtures"
SAVED = FIXTURES / "embedded_guild_history_mixed.json"
MISSING_LEDGER = FIXTURES / "embedded_guild_history_mixed_missing_ledger.json"
MALFORMED_LEDGER = FIXTURES / "embedded_guild_history_mixed_malformed_ledger.json"
FACTS = FIXTURES / "embedded_guild_history_mixed_facts.json"
READ_NOTIFICATIONS_CALL = ("read_notifications", {})


def _mid_wake_summary():
    """A watcher summary that queued while the agent worked, written from
    kai's reply to nia and kai's plain follow-up."""
    return watcher_summary_notification(
        summary="kai keeps talking with nia about the private benchmark",
        message_ids=[KAI_FOLLOW_UP_MESSAGE.id],
        sources=(*KAI_TO_NIA_MESSAGE.privacy_facts(), *KAI_FOLLOW_UP_MESSAGE.privacy_facts()),
        wake=True,
        created_at=T0 + timedelta(seconds=35),
        channel_id=CHANNEL,
        channel_name="general",
    )


async def record_mixed_history() -> list[ModelMessage]:
    """The agent's history after one wake over kai's mixed history."""
    get_blocked_users().load(1, [])
    queue = NotificationQueue()
    for notification in _brief_notifications():
        queue.push(notification)
    mid_wake = [_mid_wake_summary()]

    def drain_notifications():
        # As the guild consumer drains: checked as read.
        drained = list(mid_wake)
        mid_wake.clear()
        if not drained:
            return "No new notifications."
        return checked_ledgered_text(render_ledgered_notifications(drained, 0))

    def deps_factory(**kwargs) -> AgentDeps:
        return AgentDeps(drain_notifications=drain_notifications, **kwargs)

    runner = KimiAgentRunner(
        agent=build_kimi_agent(
            _tool_calls_model(
                HISTORY_CALL,
                LOOKUP_ASIDE_CALL,
                LOOKUP_MENTION_CALL,
                SKIM_CALL,
                READ_NOTIFICATIONS_CALL,
            ),
            system_prompt="be helpful",
        ),
        summarize=AsyncMock(return_value="note"),
    )
    consumer = adapter.AgentConsumer(
        agent_runner=runner,
        skim=SimpleNamespace(skim=AsyncMock(return_value=(SKIM_SUMMARY, {}))),
        skim_model_id="skim-model",
        agent_model_id="agent-model",
        notification_queue=queue,
        instruction_stores={CHANNEL: InstructionStore(seed="SEED")},
        enabled_channels={CHANNEL: "general"},
        channel_envs={CHANNEL: ChannelEnvironment(visible=list(WINDOW), bot_user_id=BOT)},
        deps_factory=deps_factory,
    )
    await consumer.consume(
        ActivationContext(
            channel_name="general",
            guild_name="Smarter Dev",
            bot_user_id=BOT,
            activated_at=T0 + timedelta(seconds=40),
            history=list(WINDOW),
            new_messages=[],
            channel_id=CHANNEL,
        )
    )
    return runner.history


async def saved_guild_history(messages: list[ModelMessage]) -> str:
    """Exactly what the embedded bot stores under its guild-history key."""
    redis = FakeAsyncRedis()
    await ProactiveHistoryStore(redis).write_guild(int(GUILD), messages)
    return (await redis.get(f"proactive:guild-history:{GUILD}")).decode()


def without_ledgers(saved: str) -> str:
    """The saved history as a bot from before the ledger would have stored it."""
    return json.dumps(_map_ledgers(json.loads(saved), lambda ledger: None))


def with_malformed_ledgers(saved: str) -> str:
    """Every ledger one segment short of its text."""

    def short(ledger: dict) -> dict:
        return {**ledger, "segments": ledger["segments"][:-1]}

    return json.dumps(_map_ledgers(json.loads(saved), short))


def _map_ledgers(messages: list[dict], change) -> list[dict]:
    def changed(metadata):
        if not isinstance(metadata, dict) or LEDGER_KEY not in metadata:
            return metadata
        ledger = change(metadata[LEDGER_KEY])
        kept = {key: value for key, value in metadata.items() if key != LEDGER_KEY}
        if ledger is not None:
            kept[LEDGER_KEY] = ledger
        return kept or None

    return [
        {
            **message,
            "metadata": changed(message.get("metadata")),
            "parts": [
                {**part, "metadata": changed(part["metadata"])} if "metadata" in part else part
                for part in message["parts"]
            ],
        }
        for message in messages
    ]


def fixture_facts() -> dict:
    """What the worker needs alongside the saved history."""
    kept_ids = {message.id for message in WINDOW if message.author_id != KAI or message.addressed_to_bot}
    return {
        "guild_id": GUILD,
        "redis_key": f"proactive:guild-history:{GUILD}",
        "bot_user_id": BOT,
        "selective_member_id": KAI,
        "other_member_id": NIA,
        "channel_id": CHANNEL,
        "blocked_list_for_the_check": {
            "visibility_version": 2,
            "user_ids": [],
            "directed_only_user_ids": [KAI],
        },
        "messages": [
            {
                "id": message.id,
                "channel_id": CHANNEL,
                "author_id": message.author_id,
                "content": message.content,
                "attachments": [attachment.url for attachment in message.attachments],
                "addressed_to_bot": message.addressed_to_bot,
                "visible_while_selective": message.id in kept_ids,
            }
            for message in WINDOW
        ],
    }


async def write_fixtures() -> None:
    saved = await saved_guild_history(await record_mixed_history())
    FIXTURES.mkdir(exist_ok=True)
    SAVED.write_text(saved)
    MISSING_LEDGER.write_text(without_ledgers(saved))
    MALFORMED_LEDGER.write_text(with_malformed_ledgers(saved))
    FACTS.write_text(json.dumps(fixture_facts(), indent=2) + "\n")


if __name__ == "__main__":
    asyncio.run(write_fixtures())
