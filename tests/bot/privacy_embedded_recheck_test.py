"""The embedded bot reads its saved guild history against the list held now.

The four saved samples (``tests/bot/fixtures/embedded_guild_history_mixed*``)
go through one real embedded wake: Redis read, the read-side check, the
model call and the write back. Text saved with a ledger keeps each message
the list allows. Text saved without one (or with one that does not describe
it) is rebuilt from Discord where Discord still has the message, with its
current author, content and addressedness; what Discord cannot confirm, and
every summary or quote nobody can trace to a message, stays withheld while
any member's messages may be hidden. Synthetic users only.
"""

from __future__ import annotations

import json
import time
from datetime import timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fakeredis.aioredis
import hikari
import pytest
from pydantic_ai.messages import ModelMessagesTypeAdapter
from pydantic_ai.messages import ModelRequest
from pydantic_ai.messages import ModelResponse
from pydantic_ai.messages import SystemPromptPart
from pydantic_ai.messages import TextPart
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.messages import UserPromptPart
from pydantic_ai.models.function import AgentInfo
from pydantic_ai.models.function import FunctionModel

from smarter_dev.bot.plugins import proactive
from smarter_dev.bot.privacy.blocked_users import get_blocked_users
from smarter_dev.bot.proactive.agent import KimiAgentRunner
from smarter_dev.bot.proactive.agent import build_kimi_agent
from smarter_dev.bot.proactive.history_store import IDLE_INDEX_KEY
from smarter_dev.bot.proactive.notifications import mention_notification
from smarter_dev.bot.proactive.notifications import render_ledgered_notifications
from smarter_dev.bot.proactive.types import ChannelMessage
from smarter_dev.bot.services.proactive_settings_service import EnabledProactiveChannel
from smarter_dev.bot.services.proactive_settings_service import ProactiveChannelSettings
from smarter_dev.shared.retention_policy import PROACTIVE_IDLE_WINDOW
from tests.bot.notification_format_variants import BRACKETED_LABEL
from tests.bot.notification_format_variants import BRACKETED_THREAD_LABEL
from tests.bot.notification_format_variants import MULTILINE_PREVIEW
from tests.bot.notification_format_variants import OLA
from tests.bot.notification_format_variants import OLD_NAMED_HEADER
from tests.bot.notification_format_variants import OLD_NUMERIC_HEADER
from tests.bot.notification_format_variants import (
    OWNER_RESTRICTED_TITLE_MALFORMED_LEDGER,
)
from tests.bot.notification_format_variants import OWNER_RESTRICTED_TITLE_MISSING_LEDGER
from tests.bot.notification_format_variants import OWNER_TITLED_SAVED_LABELS
from tests.bot.notification_format_variants import PREVIEW_SECOND_LINE
from tests.bot.notification_format_variants import THREAD_TITLE
from tests.bot.privacy_reply_mention_proactive_test import BOT
from tests.bot.privacy_reply_mention_proactive_test import BOT_ANSWER
from tests.bot.privacy_reply_mention_proactive_test import CHANNEL
from tests.bot.privacy_reply_mention_proactive_test import HIDDEN_WORDS
from tests.bot.privacy_reply_mention_proactive_test import KAI
from tests.bot.privacy_reply_mention_proactive_test import KAI_ASIDE
from tests.bot.privacy_reply_mention_proactive_test import KAI_ASIDE_MESSAGE
from tests.bot.privacy_reply_mention_proactive_test import KAI_MENTION
from tests.bot.privacy_reply_mention_proactive_test import KAI_MENTION_MESSAGE
from tests.bot.privacy_reply_mention_proactive_test import KAI_MENTION_SECOND_LINE
from tests.bot.privacy_reply_mention_proactive_test import KAI_NAME_MESSAGE
from tests.bot.privacy_reply_mention_proactive_test import KAI_NAME_ONLY
from tests.bot.privacy_reply_mention_proactive_test import KAI_NO_PING
from tests.bot.privacy_reply_mention_proactive_test import KAI_NO_PING_MESSAGE
from tests.bot.privacy_reply_mention_proactive_test import KAI_TO_NIA
from tests.bot.privacy_reply_mention_proactive_test import KAI_TO_NIA_MESSAGE
from tests.bot.privacy_reply_mention_proactive_test import KAI_TO_NIA_SECOND_LINE
from tests.bot.privacy_reply_mention_proactive_test import KEPT_WORDS
from tests.bot.privacy_reply_mention_proactive_test import NIA
from tests.bot.privacy_reply_mention_proactive_test import NIA_QUESTION
from tests.bot.privacy_reply_mention_proactive_test import NIA_TRIGGER
from tests.bot.privacy_reply_mention_proactive_test import NIA_WORDS
from tests.bot.privacy_reply_mention_proactive_test import SKIM_SUMMARY
from tests.bot.privacy_reply_mention_proactive_test import T0
from tests.bot.privacy_reply_mention_proactive_test import WINDOW
from tests.bot.selective_history_fixture import GUILD
from tests.bot.selective_history_fixture import MALFORMED_LEDGER
from tests.bot.selective_history_fixture import MISSING_LEDGER
from tests.bot.selective_history_fixture import SAVED
from tests.bot.selective_history_fixture import saved_guild_history

HISTORY_KEY = f"proactive:guild-history:{GUILD}"
# Words that only ever reached the history through a summary.
SUMMARY_WORDS = (SKIM_SUMMARY, "kai keeps talking with nia about the private benchmark")
EDITED_MENTION = "kai edited the mention to ask about tokio instead"
IMPERFECT_SAMPLES = {
    "missing-ledger": MISSING_LEDGER,
    "malformed-ledger": MALFORMED_LEDGER,
}
ALL_SAMPLES = {"ledgered": SAVED, **IMPERFECT_SAMPLES}
# The watcher summary in the saved wake brief.
BRIEF_SUMMARY = "kai and nia talk about the private benchmark"
_WATCH_INSTRUCTIONS_START = "\n\nYOUR WATCH INSTRUCTIONS BY CHANNEL:"


def _brief_only(sample: Path) -> str:
    """The saved wake without its tool calls: the brief's notifications are
    the only copy of kai's mention and no-ping reply."""
    saved = json.loads(sample.read_text())
    return json.dumps([saved[0], saved[-1]])


def _notification_read_only(sample: Path) -> str:
    """The saved wake with a brief that has no notifications and one
    notification read holding the brief's notifications: the read is the
    only copy of kai's mention and no-ping reply."""
    saved = json.loads(sample.read_text())
    brief_request, read_call, read_return, closing = (
        saved[0],
        saved[9],
        saved[10],
        saved[-1],
    )
    assert read_call["parts"][0]["tool_name"] == "read_notifications"
    system_part, brief_part = brief_request["parts"]
    quiet_request = {
        **brief_request,
        "metadata": None,
        "parts": [system_part, {**brief_part, "content": "No new notifications."}],
    }
    read_part = read_return["parts"][0]
    stamp_line = read_part["content"].split("\n", 1)[0]
    notifications = brief_part["content"].split(_WATCH_INSTRUCTIONS_START, 1)[0]
    only_read = {
        **read_return,
        "parts": [{**read_part, "content": f"{stamp_line}\n{notifications}"}],
    }
    return json.dumps([quiet_request, read_call, only_read, closing])


NOTIFICATION_ONLY = {
    **{
        f"brief-only-{name}": partial(_brief_only, sample)
        for name, sample in IMPERFECT_SAMPLES.items()
    },
    **{
        f"notification-read-only-{name}": partial(_notification_read_only, sample)
        for name, sample in IMPERFECT_SAMPLES.items()
    },
}
EVERY_HISTORY = {
    **{name: sample.read_text for name, sample in ALL_SAMPLES.items()},
    **NOTIFICATION_ONLY,
}


def _full_block() -> None:
    get_blocked_users().load(2, [KAI])


def _opted_back_in_after_the_messages() -> None:
    get_blocked_users().load(2, [], {KAI: T0 + timedelta(days=1)})


def _opted_back_in_before_the_messages() -> None:
    get_blocked_users().load(2, [], {KAI: T0 - timedelta(days=1)})


def _selective() -> None:
    get_blocked_users().load(2, [], directed_only_user_ids=[KAI])


# -- a Discord that still holds the window ------------------------------------


def _user(message: ChannelMessage) -> SimpleNamespace:
    return SimpleNamespace(
        id=int(message.author_id),
        username=message.author_name,
        global_name=message.author_display,
        is_bot=message.is_bot,
    )


_BY_ID = {message.id: message for message in WINDOW}


def _discord_message(
    message: ChannelMessage, content: str | None = None
) -> SimpleNamespace:
    """``message`` as hikari hands it over."""
    referenced = _BY_ID.get(message.reply_to_id) if message.reply_to_id else None
    return SimpleNamespace(
        id=int(message.id),
        created_at=message.timestamp,
        author=_user(message),
        member=None,
        content=message.content if content is None else content,
        type=message.message_type,
        referenced_message=_discord_message(referenced) if referenced else None,
        user_mentions_ids=tuple(int(user_id) for user_id in message.mention_user_ids),
        mentions_everyone=message.mention_everyone,
        attachments=[
            SimpleNamespace(
                url=item.url, filename=item.filename, media_type="image/png", size=1
            )
            for item in message.attachments
        ],
        stickers=[],
        reactions=[],
    )


class _Iterator:
    def __init__(self, messages):
        self._messages = list(messages)

    def limit(self, count):
        return _Iterator(self._messages[:count])

    def __aiter__(self):
        async def generate():
            for message in self._messages:
                yield message

        return generate()


OTHER_GUILD = "777777777777777777"
SECOND_GENERAL = "666666666666666666"


class _Discord:
    """Answers ``fetch_message`` from the window, with any edits, or fails
    every call when ``available`` is False. ``CHANNEL`` is #general in
    ``channel_guild``; ``second_general`` adds another #general to the
    guild."""

    def __init__(
        self,
        *,
        available: bool = True,
        edits: dict[str, str] | None = None,
        channel_guild: str = GUILD,
        second_general: bool = False,
    ):
        self.available = available
        self.edits = edits or {}
        self.channel_guild = channel_guild
        self.second_general = second_general
        self.fetched: list[tuple[int, int]] = []
        self.listed = 0

    def channel(self, channel_id) -> SimpleNamespace | None:
        if int(channel_id) != int(CHANNEL):
            return None
        return SimpleNamespace(
            id=int(CHANNEL),
            name="general",
            guild_id=int(self.channel_guild),
            type=hikari.ChannelType.GUILD_TEXT,
        )

    def guild_channels(self, guild_id) -> dict[int, SimpleNamespace]:
        self.listed += 1
        general = self.channel(CHANNEL)
        channels = {general.id: general} if str(guild_id) == self.channel_guild else {}
        if self.second_general:
            channels[int(SECOND_GENERAL)] = SimpleNamespace(
                id=int(SECOND_GENERAL),
                name="general",
                guild_id=int(guild_id),
                type=hikari.ChannelType.GUILD_TEXT,
            )
        return channels

    async def fetch_channel(self, channel_id):
        raise hikari.NotFoundError("", {}, b"")

    async def fetch_guild_channels(self, guild_id):
        if not self.available:
            raise hikari.ComponentStateConflictError("Discord is unreachable")
        return list(self.guild_channels(guild_id).values())

    async def fetch_message(self, channel_id, message_id):
        if not self.available:
            raise hikari.ComponentStateConflictError("Discord is unreachable")
        self.fetched.append((int(channel_id), int(message_id)))
        message = _BY_ID.get(str(message_id))
        if message is None or int(channel_id) != int(CHANNEL):
            raise hikari.NotFoundError("", {}, b"")
        return _discord_message(message, self.edits.get(str(message_id)))

    def fetch_messages(self, channel_id, before=None, after=None):
        return _Iterator([_discord_message(message) for message in reversed(WINDOW)])


class _Settings:
    async def get_settings(self, guild_id, channel_id, **kwargs):
        return ProactiveChannelSettings(
            guild_id=GUILD, channel_id=CHANNEL, enabled=True
        )

    async def list_enabled_channels(self, guild_id):
        return [EnabledProactiveChannel(channel_id=CHANNEL, watch_addendum="")]

    async def set_watch_addendum(self, guild_id, channel_id, addendum):
        return None

    async def record_wake_usage(self, *args, **kwargs):
        return None


def _bot(discord: _Discord, redis) -> SimpleNamespace:
    rest = SimpleNamespace(
        fetch_message=discord.fetch_message,
        fetch_messages=discord.fetch_messages,
        fetch_channel=discord.fetch_channel,
        fetch_guild_channels=discord.fetch_guild_channels,
        fetch_roles=AsyncMock(return_value=[]),
        fetch_member=AsyncMock(
            return_value=SimpleNamespace(nickname=None, role_ids=[])
        ),
        fetch_role=AsyncMock(return_value=None),
        create_message=AsyncMock(),
        add_reaction=AsyncMock(),
    )
    return SimpleNamespace(
        rest=rest,
        d={"proactive_settings_service": _Settings(), "chat_memory_redis": redis},
        get_me=lambda: SimpleNamespace(
            id=int(BOT), username="smarter-bot", is_bot=True
        ),
        cache=SimpleNamespace(
            get_guild_channel=discord.channel,
            get_thread=lambda channel_id: None,
            get_guild_channels_view_for_guild=lambda guild_id: {},
            get_guild=lambda guild_id: SimpleNamespace(name="Smarter Dev"),
            get_guilds_view=lambda: {int(GUILD): SimpleNamespace(id=int(GUILD))},
            get_message=lambda message_id: None,
        ),
    )


# -- one embedded wake over a saved history -----------------------------------


def _answers_quietly(messages, info: AgentInfo) -> ModelResponse:
    return ModelResponse(parts=[TextPart("quiet")])


async def _one_wake(
    monkeypatch,
    *,
    saved: str | None,
    bot: SimpleNamespace,
    queued: list,
    respond=_answers_quietly,
) -> SimpleNamespace:
    """One wake of the embedded agent over ``saved`` (None: no history yet)
    with ``queued`` waiting; what the model received and what the wake wrote
    back."""
    redis = bot.d["chat_memory_redis"]
    if saved is not None:
        await redis.set(HISTORY_KEY, saved)
    run = proactive.ProactiveRuntime(bot, start_consumers=False)
    run._agent_model_id = "test-agent"
    monkeypatch.setattr(proactive, "runtime", run)
    monkeypatch.setattr(run, "skim", lambda: SimpleNamespace())
    monkeypatch.setattr(proactive, "_schedule_producer", lambda state: None)
    model_inputs: list[str] = []

    def recorded(messages, info: AgentInfo) -> ModelResponse:
        model_inputs.append(ModelMessagesTypeAdapter.dump_json(messages).decode())
        return respond(messages, info)

    runner = KimiAgentRunner(
        agent=build_kimi_agent(FunctionModel(recorded), system_prompt="be helpful"),
        summarize=AsyncMock(return_value="note"),
    )
    run.agent_runner_for = lambda state: runner
    state = run.guild_state_for(int(GUILD))
    for notification in queued:
        state.queue.push(notification)

    await proactive._consume_guild_once(state)

    written = await redis.get(HISTORY_KEY)
    return SimpleNamespace(
        model_input="\n".join(model_inputs),
        saved=written.decode(),
        # Both, decoded the way a reader sees them (no JSON escapes).
        text=_decoded("\n".join(model_inputs)) + "\n" + _decoded(written.decode()),
    )


@pytest.fixture
def embedded_wake(monkeypatch):
    """``await embedded_wake(saved, discord)`` runs one wake of the embedded
    agent over ``saved`` and returns what the model received and what the
    wake wrote back."""
    monkeypatch.setenv(proactive.WATCHER_MODEL_ENV_VAR, "z-ai/glm-5.3-flash")

    async def wake(saved: str, discord: _Discord) -> SimpleNamespace:
        return await _one_wake(
            monkeypatch,
            saved=saved,
            bot=_bot(discord, fakeredis.aioredis.FakeRedis()),
            queued=[
                mention_notification(
                    NIA_TRIGGER, channel_id=CHANNEL, channel_name="general"
                )
            ],
        )

    return wake


def _decoded(dumped: str) -> str:
    """Every string in a JSON dump, joined: what a reader of it can see."""
    strings: list[str] = []

    def collect(value) -> None:
        if isinstance(value, str):
            strings.append(value)
        elif isinstance(value, list):
            for item in value:
                collect(item)
        elif isinstance(value, dict):
            for item in value.values():
                collect(item)

    for line in dumped.split("\n"):
        if line:
            collect(json.loads(line))
    return "\n".join(strings)


def _assert_nothing_from_kai_before_the_cutoff(text: str) -> None:
    for words in (*KEPT_WORDS, *HIDDEN_WORDS, *SUMMARY_WORDS):
        assert words not in text


# -- a full opt-out and an opt-in cutoff --------------------------------------


@pytest.mark.parametrize(
    "discord_available", [True, False], ids=["discord-up", "discord-down"]
)
@pytest.mark.parametrize("sample", list(ALL_SAMPLES.values()), ids=list(ALL_SAMPLES))
async def test_after_a_full_opt_out_nothing_from_kai_is_read_or_saved(
    embedded_wake, sample, discord_available
):
    _full_block()

    seen = await embedded_wake(
        sample.read_text(), _Discord(available=discord_available)
    )

    _assert_nothing_from_kai_before_the_cutoff(seen.text)
    assert KAI not in seen.text


@pytest.mark.parametrize(
    "discord_available", [True, False], ids=["discord-up", "discord-down"]
)
@pytest.mark.parametrize("sample", list(ALL_SAMPLES.values()), ids=list(ALL_SAMPLES))
async def test_after_opting_back_in_messages_before_the_cutoff_stay_hidden(
    embedded_wake, sample, discord_available
):
    _opted_back_in_after_the_messages()

    seen = await embedded_wake(
        sample.read_text(), _Discord(available=discord_available)
    )

    _assert_nothing_from_kai_before_the_cutoff(seen.text)


@pytest.mark.parametrize(
    "sample", list(IMPERFECT_SAMPLES.values()), ids=list(IMPERFECT_SAMPLES)
)
async def test_after_opting_back_in_before_the_messages_discord_confirms_them_all(
    embedded_wake, sample
):
    _opted_back_in_before_the_messages()

    seen = await embedded_wake(sample.read_text(), _Discord())

    for words in (*KEPT_WORDS, *HIDDEN_WORDS, NIA_WORDS):
        assert words in seen.text
    # A summary still names no message it was written from.
    for words in SUMMARY_WORDS:
        assert words not in seen.text


# -- "replies and mentions only" ----------------------------------------------


@pytest.mark.parametrize("sample", list(ALL_SAMPLES.values()), ids=list(ALL_SAMPLES))
async def test_with_discord_kai_keeps_both_lines_of_the_mention_and_the_no_ping_reply(
    embedded_wake, sample
):
    _selective()

    seen = await embedded_wake(sample.read_text(), _Discord())

    for words in (*KEPT_WORDS, NIA_WORDS):
        assert words in seen.model_input
        assert words in seen.saved
    for words in (*HIDDEN_WORDS, *SUMMARY_WORDS):
        assert words not in seen.text


@pytest.mark.parametrize(
    "sample", list(IMPERFECT_SAMPLES.values()), ids=list(IMPERFECT_SAMPLES)
)
async def test_without_discord_the_unverifiable_lines_stay_withheld(
    embedded_wake, sample
):
    _selective()

    seen = await embedded_wake(sample.read_text(), _Discord(available=False))

    for words in (*HIDDEN_WORDS, *SUMMARY_WORDS):
        assert words not in seen.text


@pytest.mark.parametrize(
    "sample", list(IMPERFECT_SAMPLES.values()), ids=list(IMPERFECT_SAMPLES)
)
async def test_the_rebuilt_lines_are_saved_with_a_ledger_and_need_no_second_fetch(
    embedded_wake, sample
):
    _selective()
    first = await embedded_wake(sample.read_text(), _Discord())

    second_discord = _Discord(available=False)
    second = await embedded_wake(first.saved, second_discord)

    for words in KEPT_WORDS:
        assert words in second.model_input
    for words in (*HIDDEN_WORDS, *SUMMARY_WORDS):
        assert words not in second.text


@pytest.mark.parametrize(
    "sample", list(IMPERFECT_SAMPLES.values()), ids=list(IMPERFECT_SAMPLES)
)
async def test_a_rebuilt_line_carries_the_current_content_after_an_edit(
    embedded_wake, sample
):
    _selective()

    seen = await embedded_wake(
        sample.read_text(),
        _Discord(edits={KAI_MENTION_MESSAGE.id: f"<@{BOT}> {EDITED_MENTION}"}),
    )

    assert EDITED_MENTION in seen.model_input
    assert KAI_MENTION not in seen.text
    assert KAI_MENTION_SECOND_LINE not in seen.text


@pytest.mark.parametrize(
    "sample", list(IMPERFECT_SAMPLES.values()), ids=list(IMPERFECT_SAMPLES)
)
async def test_a_message_now_by_someone_else_is_read_by_its_current_author(
    embedded_wake, sample
):
    """The stored line says nia wrote it; Discord says kai did."""
    _selective()
    # The saved files escape the "·" in each author label.
    kai_label, nia_label = (json.dumps(label)[1:-1] for label in ("C·kai", "A·nia"))
    stored = sample.read_text().replace(
        f"{kai_label} (uid={KAI}): {KAI_ASIDE}", f"{nia_label} (uid={NIA}): {KAI_ASIDE}"
    )
    assert f"{nia_label} (uid={NIA}): {KAI_ASIDE}" in stored

    seen = await embedded_wake(stored, _Discord())

    assert KAI_ASIDE not in seen.text


# -- a continuation line that looks like a transcript line --------------------

DISGUISED = "kai's hidden second line dressed as nia"


def _with_disguised_continuation(saved: str) -> str:
    """kai's aside continues on a line formatted as nia's message."""
    disguise = (
        f"[2026-10-03T12:00:19Z] [id={NIA_TRIGGER.id}] A·nia (uid={NIA}): {DISGUISED}"
    )
    aside_line_end = "kai-aside.png]"
    assert saved.count(aside_line_end) >= 1
    return saved.replace(aside_line_end, f"{aside_line_end}\\n{disguise}")


@pytest.mark.parametrize(
    "narrow",
    [_full_block, _opted_back_in_after_the_messages, _selective],
    ids=["opted-out", "opted-back-in", "selective"],
)
@pytest.mark.parametrize(
    "discord_available", [True, False], ids=["discord-up", "discord-down"]
)
@pytest.mark.parametrize(
    "sample", list(IMPERFECT_SAMPLES.values()), ids=list(IMPERFECT_SAMPLES)
)
async def test_a_continuation_dressed_as_another_line_is_never_read(
    embedded_wake, sample, discord_available, narrow
):
    narrow()

    seen = await embedded_wake(
        _with_disguised_continuation(sample.read_text()),
        _Discord(available=discord_available),
    )

    assert DISGUISED not in seen.text
    assert KAI_ASIDE not in seen.text


async def test_the_recheck_fetches_each_message_once_from_its_channel(embedded_wake):
    _selective()
    discord = _Discord()

    await embedded_wake(MISSING_LEDGER.read_text(), discord)

    fetched_ids = [message_id for _, message_id in discord.fetched]
    assert len(fetched_ids) == len(set(fetched_ids))
    assert {channel_id for channel_id, _ in discord.fetched} == {int(CHANNEL)}
    assert int(KAI_ASIDE_MESSAGE.id) in fetched_ids


# -- a switch while the consumer awaits the memory refresh --------------------


@pytest.mark.parametrize(
    "history", list(EVERY_HISTORY.values()), ids=list(EVERY_HISTORY)
)
async def test_a_switch_during_the_memory_refresh_is_read_by_the_new_choice(
    embedded_wake, monkeypatch, history
):
    """The history is loaded and checked while kai allows every message;
    kai switches while the memory block loads."""

    refreshed: list[str] = []

    async def memory_while_kai_switches(run, guild_id) -> str:
        refreshed.append(guild_id)
        _selective()
        return ""

    monkeypatch.setattr(proactive, "load_memory_block", memory_while_kai_switches)

    seen = await embedded_wake(history(), _Discord())

    assert refreshed == [GUILD]
    for words in KEPT_WORDS:
        assert words in seen.model_input
        assert words in seen.saved
    for words in (*HIDDEN_WORDS, *SUMMARY_WORDS, BRIEF_SUMMARY):
        assert words not in seen.text


# -- notifications that are the only copy -------------------------------------
# The brief or a notification read is the only place kai's mention and
# no-ping reply were saved: no channel read or lookup repeats them.

_NOTHING_UNVERIFIED = (*HIDDEN_WORDS, BRIEF_SUMMARY, NIA_WORDS, BOT_ANSWER.content)


@pytest.mark.parametrize(
    "history", list(NOTIFICATION_ONLY.values()), ids=list(NOTIFICATION_ONLY)
)
async def test_a_notification_that_is_the_only_copy_keeps_kais_mention_and_reply(
    embedded_wake, history
):
    _selective()
    discord = _Discord()

    seen = await embedded_wake(history(), discord)
    reloaded = await embedded_wake(seen.saved, _Discord(available=False))

    for words in KEPT_WORDS:
        assert words in seen.model_input
        assert words in seen.saved
        assert words in reloaded.model_input
    # The recovery quote, its attachment, the summary and the bot's quoted
    # message are never restored on the strength of a saved header.
    for words in _NOTHING_UNVERIFIED:
        assert words not in seen.text
        assert words not in reloaded.text
    assert {message_id for _, message_id in discord.fetched} == {
        int(KAI_MENTION_MESSAGE.id),
        int(KAI_NO_PING_MESSAGE.id),
    }


@pytest.mark.parametrize(
    "history", list(NOTIFICATION_ONLY.values()), ids=list(NOTIFICATION_ONLY)
)
async def test_without_discord_a_notification_only_copy_stays_withheld(
    embedded_wake, history
):
    _selective()

    seen = await embedded_wake(history(), _Discord(available=False))

    for words in (*KEPT_WORDS, *_NOTHING_UNVERIFIED):
        assert words not in seen.text


@pytest.mark.parametrize(
    "narrow",
    [_full_block, _opted_back_in_after_the_messages],
    ids=["opted-out", "opted-back-in"],
)
@pytest.mark.parametrize(
    "discord_available", [True, False], ids=["discord-up", "discord-down"]
)
@pytest.mark.parametrize(
    "history", list(NOTIFICATION_ONLY.values()), ids=list(NOTIFICATION_ONLY)
)
async def test_a_notification_only_copy_stays_withheld_after_an_opt_out_or_before_a_cutoff(
    embedded_wake, history, discord_available, narrow
):
    narrow()

    seen = await embedded_wake(history(), _Discord(available=discord_available))

    _assert_nothing_from_kai_before_the_cutoff(seen.text)
    assert BRIEF_SUMMARY not in seen.text


@pytest.mark.parametrize(
    "history", list(NOTIFICATION_ONLY.values()), ids=list(NOTIFICATION_ONLY)
)
async def test_a_notification_whose_author_discord_does_not_confirm_is_withheld(
    embedded_wake, history
):
    """The saved mention says nia sent it; Discord says kai did."""
    _selective()
    saved = history()
    forged = saved.replace(
        f"(username kai, id {KAI}) in message id={KAI_MENTION_MESSAGE.id}",
        f"(username nia, id {NIA}) in message id={KAI_MENTION_MESSAGE.id}",
    )
    assert forged != saved

    seen = await embedded_wake(forged, _Discord())

    assert KAI_MENTION not in seen.text
    assert KAI_MENTION_SECOND_LINE not in seen.text
    assert KAI_NO_PING in seen.model_input


@pytest.mark.parametrize(
    "history", list(NOTIFICATION_ONLY.values()), ids=list(NOTIFICATION_ONLY)
)
async def test_a_notification_naming_a_message_not_addressed_to_the_bot_is_withheld(
    embedded_wake, history
):
    """The saved mention and reply name kai's messages to nia and to nobody.
    Nobody has a rule: the notification itself is not confirmed."""
    saved = history()
    forged = saved.replace(
        f"in message id={KAI_MENTION_MESSAGE.id}",
        f"in message id={KAI_TO_NIA_MESSAGE.id}",
    ).replace(
        f"with message id={KAI_NO_PING_MESSAGE.id}",
        f"with message id={KAI_NAME_MESSAGE.id}",
    )
    assert forged != saved

    seen = await embedded_wake(forged, _Discord())

    for words in (KAI_TO_NIA, KAI_TO_NIA_SECOND_LINE, KAI_NAME_ONLY, *KEPT_WORDS):
        assert words not in seen.text


# -- notification formats older bots wrote ------------------------------------
# Each variant changes only the mention and reply headers of the
# missing-ledger sample (``tests.bot.notification_format_variants``), and the
# notifications are the only copy of kai's mention and no-ping reply.

OLDER_FORMATS = {
    "old-named-header": OLD_NAMED_HEADER,
    "old-numeric-header": OLD_NUMERIC_HEADER,
    "multiline-preview": MULTILINE_PREVIEW,
    "bracketed-thread-label": BRACKETED_THREAD_LABEL,
}


def _only_copies(samples: dict[str, Path]) -> dict:
    return {
        **{
            f"brief-only-{name}": partial(_brief_only, sample)
            for name, sample in samples.items()
        },
        **{
            f"notification-read-only-{name}": partial(_notification_read_only, sample)
            for name, sample in samples.items()
        },
    }


OLDER_FORMAT_ONLY_COPY = _only_copies(OLDER_FORMATS)
OLD_NAMED_HEADER_ONLY_COPY = _only_copies({"old-named-header": OLD_NAMED_HEADER})
# Words a header or a reply's quote of the bot carried, never copied over.
_NEVER_COPIED_FROM_A_HEADER = (
    *_NOTHING_UNVERIFIED,
    PREVIEW_SECOND_LINE,
    BRACKETED_LABEL,
)


@pytest.mark.parametrize(
    "history", list(OLDER_FORMAT_ONLY_COPY.values()), ids=list(OLDER_FORMAT_ONLY_COPY)
)
async def test_an_older_notification_format_keeps_kais_mention_and_reply(
    embedded_wake, history
):
    _selective()
    discord = _Discord()

    seen = await embedded_wake(history(), discord)
    reloaded = await embedded_wake(seen.saved, _Discord(available=False))

    for words in KEPT_WORDS:
        assert words in seen.model_input
        assert words in seen.saved
        assert words in reloaded.model_input
    for words in _NEVER_COPIED_FROM_A_HEADER:
        assert words not in seen.text
        assert words not in reloaded.text
    assert set(discord.fetched) == {
        (int(CHANNEL), int(KAI_MENTION_MESSAGE.id)),
        (int(CHANNEL), int(KAI_NO_PING_MESSAGE.id)),
    }


@pytest.mark.parametrize(
    "history", list(OLDER_FORMAT_ONLY_COPY.values()), ids=list(OLDER_FORMAT_ONLY_COPY)
)
async def test_without_discord_an_older_notification_format_stays_withheld(
    embedded_wake, history
):
    _selective()

    seen = await embedded_wake(history(), _Discord(available=False))

    for words in (*KEPT_WORDS, *_NEVER_COPIED_FROM_A_HEADER):
        assert words not in seen.text


@pytest.mark.parametrize(
    "history",
    list(OLD_NAMED_HEADER_ONLY_COPY.values()),
    ids=list(OLD_NAMED_HEADER_ONLY_COPY),
)
async def test_an_older_header_whose_name_two_channels_share_is_withheld(
    embedded_wake, history
):
    _selective()
    discord = _Discord(second_general=True)

    seen = await embedded_wake(history(), discord)

    for words in (*KEPT_WORDS, *_NOTHING_UNVERIFIED):
        assert words not in seen.text
    assert discord.fetched == []
    assert discord.listed == 1


@pytest.mark.parametrize(
    "history",
    [
        *NOTIFICATION_ONLY.values(),
        *_only_copies(
            {
                "old-named-header": OLD_NAMED_HEADER,
                "old-numeric-header": OLD_NUMERIC_HEADER,
            }
        ).values(),
    ],
    ids=[
        *NOTIFICATION_ONLY,
        *_only_copies(
            {
                "old-named-header": OLD_NAMED_HEADER,
                "old-numeric-header": OLD_NUMERIC_HEADER,
            }
        ),
    ],
)
async def test_a_notification_naming_a_channel_of_another_guild_is_never_fetched(
    embedded_wake, history
):
    _selective()
    discord = _Discord(channel_guild=OTHER_GUILD)

    seen = await embedded_wake(history(), discord)

    for words in (*KEPT_WORDS, *_NOTHING_UNVERIFIED):
        assert words not in seen.text
    assert discord.fetched == []


@pytest.mark.parametrize(
    "history",
    [
        partial(_brief_only, MISSING_LEDGER),
        *_only_copies({"multiline-preview": MULTILINE_PREVIEW}).values(),
    ],
    ids=[
        "brief-only-missing-ledger",
        *_only_copies({"multiline-preview": MULTILINE_PREVIEW}),
    ],
)
async def test_a_reply_whose_saved_target_discord_does_not_confirm_is_withheld(
    embedded_wake, history
):
    """The saved reply says kai answered nia's question; Discord says kai
    answered the bot's message."""
    _selective()
    saved = history()
    forged = saved.replace(
        f"replied to your message id={BOT_ANSWER.id}",
        f"replied to your message id={NIA_QUESTION.id}",
    )
    assert forged != saved

    seen = await embedded_wake(forged, _Discord())

    assert KAI_NO_PING not in seen.text
    assert KAI_MENTION in seen.model_input


# -- a thread whose title another member wrote --------------------------------
# kai's mention and no-ping reply sit in a thread ola titled. ola opts out
# while the memory block loads; kai has no rule.

OWNER_TITLE_SAMPLES = {
    "owner-restricted-title-missing-ledger": OWNER_RESTRICTED_TITLE_MISSING_LEDGER,
    "owner-restricted-title-malformed-ledger": OWNER_RESTRICTED_TITLE_MALFORMED_LEDGER,
}
OWNER_TITLE_HISTORIES = {
    **{name: sample.read_text for name, sample in OWNER_TITLE_SAMPLES.items()},
    **_only_copies(OWNER_TITLE_SAMPLES),
}


def _ola_opts_out() -> None:
    get_blocked_users().load(2, [OLA])


@pytest.fixture
def ola_opts_out_during_the_memory_refresh(monkeypatch):
    async def memory_while_ola_opts_out(run, guild_id) -> str:
        _ola_opts_out()
        return ""

    monkeypatch.setattr(proactive, "load_memory_block", memory_while_ola_opts_out)


def _assert_kais_words_kept_without_the_title(seen, reloaded) -> None:
    for words in KEPT_WORDS:
        assert words in seen.model_input
        assert words in seen.saved
        assert words in reloaded.model_input
    assert THREAD_TITLE not in seen.text
    assert THREAD_TITLE not in reloaded.text


@pytest.mark.parametrize(
    "history", list(OWNER_TITLE_HISTORIES.values()), ids=list(OWNER_TITLE_HISTORIES)
)
async def test_a_saved_thread_title_is_dropped_when_its_author_opts_out(
    embedded_wake, ola_opts_out_during_the_memory_refresh, history
):
    seen = await embedded_wake(history(), _Discord())
    reloaded = await embedded_wake(seen.saved, _Discord(available=False))

    _assert_kais_words_kept_without_the_title(seen, reloaded)


async def _saved_from_a_thread_today() -> str:
    """kai's mention and no-ping reply as the bot queues and saves them now,
    in a thread ola titled, while ola allows every message."""
    thread = SimpleNamespace(
        id=int(CHANNEL), name=THREAD_TITLE, owner_id=int(OLA), guild_id=int(GUILD)
    )
    bot = SimpleNamespace(
        cache=SimpleNamespace(
            get_guild_channel=lambda channel_id: None,
            get_thread=lambda channel_id: thread
            if int(channel_id) == int(CHANNEL)
            else None,
        )
    )
    state = proactive.ChannelProducerState(guild_id=GUILD, channel_id=CHANNEL)
    queued = [
        proactive._engagement_notification(
            bot, state, _discord_message(message), message, BOT
        )
        for message in (KAI_MENTION_MESSAGE, KAI_NO_PING_MESSAGE)
    ]
    brief = render_ledgered_notifications(queued)
    return await saved_guild_history(
        [
            ModelRequest(
                parts=[SystemPromptPart("be helpful"), UserPromptPart(brief.text)],
                metadata=brief.request_metadata(1),
            ),
            ModelResponse(parts=[TextPart("done")]),
        ]
    )


async def test_a_mention_saved_from_a_thread_today_never_carries_its_title(
    embedded_wake, ola_opts_out_during_the_memory_refresh
):
    saved = await _saved_from_a_thread_today()
    assert THREAD_TITLE not in saved

    seen = await embedded_wake(saved, _Discord())
    reloaded = await embedded_wake(seen.saved, _Discord(available=False))

    _assert_kais_words_kept_without_the_title(seen, reloaded)


# -- a whole wake in ola's thread ---------------------------------------------
# The thread is ola's: she titled it. kai mentions the bot and replies to it
# there. The agent lists its channels, so the thread's label is in the watch
# heading and in the list_channels result, and both are saved. Then only
# ola's choice changes.

PARENT = "888888888888888888"
DIRECT_ROW = "thread-row"
INHERITED = "inherited-from-parent"
THREAD_LABEL = "thread in #general"


def _ola_thread() -> SimpleNamespace:
    return SimpleNamespace(
        id=int(CHANNEL),
        name=THREAD_TITLE,
        owner_id=int(OLA),
        parent_id=int(PARENT),
        guild_id=int(GUILD),
        type=hikari.ChannelType.GUILD_PUBLIC_THREAD,
    )


def _parent_channel() -> SimpleNamespace:
    return SimpleNamespace(
        id=int(PARENT),
        name="general",
        guild_id=int(GUILD),
        type=hikari.ChannelType.GUILD_TEXT,
    )


class _ThreadSettings:
    """``enabled_by`` DIRECT_ROW: the thread has its own row, on.
    INHERITED: only its parent has a row, so the wake admits the thread."""

    def __init__(self, enabled_by: str):
        self.enabled_by = enabled_by

    async def get_settings(self, guild_id, channel_id, **kwargs):
        if str(channel_id) == CHANNEL and self.enabled_by == INHERITED:
            return ProactiveChannelSettings(
                guild_id=GUILD,
                channel_id=CHANNEL,
                enabled=False,
                watch_addendum="",
                exists=False,
            )
        return ProactiveChannelSettings(
            guild_id=GUILD, channel_id=str(channel_id), enabled=True, watch_addendum=""
        )

    async def list_enabled_channels(self, guild_id):
        row = CHANNEL if self.enabled_by == DIRECT_ROW else PARENT
        return [EnabledProactiveChannel(channel_id=row, watch_addendum="")]

    async def set_watch_addendum(self, guild_id, channel_id, addendum):
        return None

    async def record_wake_usage(self, *args, **kwargs):
        return None


async def _thread_bot(enabled_by: str, *, thread_cached: bool = True):
    """The bot with ``CHANNEL`` as ola's thread of #general. Not cached:
    nobody can say whose thread it is or what it is called."""
    bot = _bot(_Discord(), fakeredis.aioredis.FakeRedis())
    thread = _ola_thread()
    parent = _parent_channel()
    bot.d["proactive_settings_service"] = _ThreadSettings(enabled_by)
    bot.cache.get_guild_channel = lambda channel_id: (
        parent if int(channel_id) == int(PARENT) else None
    )
    bot.cache.get_thread = lambda channel_id: (
        thread if thread_cached and int(channel_id) == int(CHANNEL) else None
    )
    if enabled_by == INHERITED:
        # The thread's messages arriving looked up its parent.
        await proactive.forum_parents(bot).parent_for(CHANNEL)
    return bot


def _lists_its_channels_then_answers(messages, info: AgentInfo) -> ModelResponse:
    asked = any(
        isinstance(part, ToolReturnPart) and part.tool_name == "list_channels"
        for part in messages[-1].parts
    )
    if asked:
        return ModelResponse(parts=[TextPart("quiet")])
    return ModelResponse(parts=[ToolCallPart("list_channels", {})])


def _kais_mention_and_reply_in_the_thread(bot) -> list:
    state = proactive.ChannelProducerState(guild_id=GUILD, channel_id=CHANNEL)
    return [
        proactive._engagement_notification(
            bot, state, _discord_message(message), message, BOT
        )
        for message in (KAI_MENTION_MESSAGE, KAI_NO_PING_MESSAGE)
    ]


def _nia_asks_in_the_thread() -> list:
    return [mention_notification(NIA_TRIGGER, channel_id=CHANNEL, channel_name="")]


@pytest.fixture
def thread_wake(monkeypatch):
    """``await thread_wake(saved, bot, queued)``: one wake in ola's thread
    in which the agent calls list_channels."""
    monkeypatch.setenv(proactive.WATCHER_MODEL_ENV_VAR, "z-ai/glm-5.3-flash")

    async def wake(saved: str | None, bot, queued: list) -> SimpleNamespace:
        return await _one_wake(
            monkeypatch,
            saved=saved,
            bot=bot,
            queued=queued,
            respond=_lists_its_channels_then_answers,
        )

    return wake


async def _saved_while_ola_allows_her_title(thread_wake, enabled_by: str):
    bot = await _thread_bot(enabled_by)
    return await thread_wake(None, bot, _kais_mention_and_reply_in_the_thread(bot))


def _with_the_title_in_the_saved_labels(saved: str) -> str:
    """``saved`` as an earlier version of the bot saved it: the thread's
    title in its watch heading and in the list_channels result."""
    old_label = f"{THREAD_TITLE} (thread in #general)"
    older = saved.replace(
        f"WATCH INSTRUCTIONS FOR #{THREAD_LABEL} (channel_id={CHANNEL})",
        f"WATCH INSTRUCTIONS FOR #{old_label} (channel_id={CHANNEL})",
    ).replace(f"{CHANNEL} — #{THREAD_LABEL}", f"{CHANNEL} — #{old_label}")
    assert older.count(THREAD_TITLE) >= 2
    return older


def _assert_the_labels_are_read_and_saved_without_the_title(seen) -> None:
    for words in KEPT_WORDS:
        assert words in seen.model_input
        assert words in seen.saved
    assert THREAD_TITLE not in seen.text


ENABLED_BY = [DIRECT_ROW, INHERITED]


@pytest.mark.parametrize("enabled_by", ENABLED_BY)
async def test_a_whole_wake_in_a_thread_saves_its_label_without_the_title(
    thread_wake, enabled_by
):
    seen = await _saved_while_ola_allows_her_title(thread_wake, enabled_by)

    model_input = _decoded(seen.model_input)
    assert f"WATCH INSTRUCTIONS FOR #{THREAD_LABEL} (channel_id={CHANNEL}):" in (
        model_input
    )
    assert f"- {CHANNEL} — #{THREAD_LABEL}" in model_input
    _assert_the_labels_are_read_and_saved_without_the_title(seen)


@pytest.mark.parametrize("enabled_by", ENABLED_BY)
async def test_after_ola_opts_out_the_reloaded_wake_has_kais_words_and_no_title(
    thread_wake, enabled_by
):
    first = await _saved_while_ola_allows_her_title(thread_wake, enabled_by)
    _ola_opts_out()

    reloaded = await thread_wake(
        first.saved, await _thread_bot(enabled_by), _nia_asks_in_the_thread()
    )

    _assert_the_labels_are_read_and_saved_without_the_title(reloaded)


@pytest.mark.parametrize("enabled_by", ENABLED_BY)
async def test_a_title_saved_by_an_earlier_version_is_gone_after_ola_opts_out(
    thread_wake, enabled_by
):
    first = await _saved_while_ola_allows_her_title(thread_wake, enabled_by)
    _ola_opts_out()

    reloaded = await thread_wake(
        _with_the_title_in_the_saved_labels(first.saved),
        await _thread_bot(enabled_by),
        _nia_asks_in_the_thread(),
    )

    _assert_the_labels_are_read_and_saved_without_the_title(reloaded)


@pytest.mark.parametrize("enabled_by", ENABLED_BY)
async def test_a_title_saved_earlier_is_gone_when_ola_opts_out_during_the_wake(
    thread_wake, monkeypatch, enabled_by
):
    """ola still allows every message when the history is read, and opts
    out while the memory block loads, before the model is called."""
    first = await _saved_while_ola_allows_her_title(thread_wake, enabled_by)

    async def memory_while_ola_opts_out(run, guild_id) -> str:
        _ola_opts_out()
        return ""

    monkeypatch.setattr(proactive, "load_memory_block", memory_while_ola_opts_out)
    reloaded = await thread_wake(
        _with_the_title_in_the_saved_labels(first.saved),
        await _thread_bot(enabled_by),
        _nia_asks_in_the_thread(),
    )

    _assert_the_labels_are_read_and_saved_without_the_title(reloaded)


async def test_a_saved_title_whose_owner_nobody_can_name_is_not_read_or_saved(
    thread_wake,
):
    """The thread is gone from the bot's cache: nobody can say whose title
    the saved label carries, so it is replaced by the thread's id, while
    nobody has opted out."""
    first = await _saved_while_ola_allows_her_title(thread_wake, DIRECT_ROW)

    reloaded = await thread_wake(
        _with_the_title_in_the_saved_labels(first.saved),
        await _thread_bot(DIRECT_ROW, thread_cached=False),
        _nia_asks_in_the_thread(),
    )

    _assert_the_labels_are_read_and_saved_without_the_title(reloaded)
    model_input = _decoded(reloaded.model_input)
    assert f"WATCH INSTRUCTIONS FOR #{CHANNEL} (channel_id={CHANNEL}):" in model_input
    assert f"- {CHANNEL} — #{CHANNEL}" in model_input


def _nobody_opts_out() -> None:
    get_blocked_users().load(2, [])


@pytest.mark.parametrize(
    "choice",
    [_ola_opts_out, _nobody_opts_out],
    ids=["ola-opted-out", "nobody-opted-out"],
)
async def test_the_shared_sample_with_saved_title_labels_is_read_without_them(
    embedded_wake, choice
):
    """The worker's copy of this case: a valid ledger, ola's title in the
    saved watch heading and list_channels result."""
    saved = OWNER_TITLED_SAVED_LABELS.read_text()
    assert saved.count(THREAD_TITLE) == 2
    choice()

    seen = await embedded_wake(saved, _Discord())

    for words in KEPT_WORDS:
        assert words in seen.model_input
        assert words in seen.saved
    assert THREAD_TITLE not in seen.text
    model_input = _decoded(seen.model_input)
    assert f"WATCH INSTRUCTIONS FOR #general (channel_id={CHANNEL}):" in model_input
    assert f"- {CHANNEL} — #general" in model_input


# -- the idle fold ------------------------------------------------------------


@pytest.fixture
def idle_fold(monkeypatch):
    """``await idle_fold(saved, discord)`` folds ``saved`` as an idle guild
    history and returns what the summarising model read."""
    monkeypatch.setattr(proactive, "fold_pays_estimated", lambda *_a, **_k: True)

    async def fold(saved: str, discord: _Discord) -> str:
        redis = fakeredis.aioredis.FakeRedis()
        await redis.set(HISTORY_KEY, saved)
        idle_since = time.time() - PROACTIVE_IDLE_WINDOW.total_seconds() - 1
        await redis.zadd(IDLE_INDEX_KEY, {GUILD: idle_since})
        run = proactive.ProactiveRuntime(_bot(discord, redis), start_consumers=False)
        summarised: list[str] = []

        async def summarize(messages) -> str:
            summarised.append(ModelMessagesTypeAdapter.dump_json(messages).decode())
            return "note"

        monkeypatch.setattr(run, "compaction_summarize", summarize)

        outcome = await proactive._compact_idle_guild(
            run, run.history_store(), int(GUILD)
        )

        assert outcome.startswith("folded")
        return _decoded("\n".join(summarised))

    return fold


@pytest.mark.parametrize(
    "history", list(EVERY_HISTORY.values()), ids=list(EVERY_HISTORY)
)
async def test_the_idle_fold_reads_kais_mention_and_reply_confirmed_by_discord(
    idle_fold, history
):
    _selective()

    summarised = await idle_fold(history(), _Discord())

    for words in KEPT_WORDS:
        assert words in summarised
    for words in (*HIDDEN_WORDS, *SUMMARY_WORDS, BRIEF_SUMMARY):
        assert words not in summarised


@pytest.mark.parametrize(
    "history",
    [EVERY_HISTORY[name] for name in (*IMPERFECT_SAMPLES, *NOTIFICATION_ONLY)],
    ids=[*IMPERFECT_SAMPLES, *NOTIFICATION_ONLY],
)
async def test_without_discord_the_idle_fold_reads_nothing_unverifiable(
    idle_fold, history
):
    _selective()

    summarised = await idle_fold(history(), _Discord(available=False))

    for words in (*HIDDEN_WORDS, *SUMMARY_WORDS, BRIEF_SUMMARY, *KEPT_WORDS):
        assert words not in summarised


@pytest.mark.parametrize(
    "narrow",
    [_full_block, _opted_back_in_after_the_messages],
    ids=["opted-out", "opted-back-in"],
)
@pytest.mark.parametrize(
    "history", list(EVERY_HISTORY.values()), ids=list(EVERY_HISTORY)
)
async def test_the_idle_fold_reads_nothing_from_kai_after_an_opt_out_or_before_a_cutoff(
    idle_fold, history, narrow
):
    narrow()

    summarised = await idle_fold(history(), _Discord())

    _assert_nothing_from_kai_before_the_cutoff(summarised)
    assert BRIEF_SUMMARY not in summarised


@pytest.mark.parametrize(
    "choice",
    [_ola_opts_out, _nobody_opts_out],
    ids=["ola-opted-out", "nobody-opted-out"],
)
async def test_the_idle_fold_reads_saved_title_labels_without_the_title(
    idle_fold, choice
):
    choice()

    summarised = await idle_fold(OWNER_TITLED_SAVED_LABELS.read_text(), _Discord())

    for words in KEPT_WORDS:
        assert words in summarised
    assert THREAD_TITLE not in summarised
    assert f"- {CHANNEL} — #general" in summarised
