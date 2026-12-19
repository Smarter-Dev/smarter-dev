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
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fakeredis.aioredis
import hikari
import pytest
from pydantic_ai.messages import ModelMessagesTypeAdapter
from pydantic_ai.messages import ModelResponse
from pydantic_ai.messages import TextPart
from pydantic_ai.models.function import AgentInfo
from pydantic_ai.models.function import FunctionModel

from smarter_dev.bot.plugins import proactive
from smarter_dev.bot.privacy.blocked_users import get_blocked_users
from smarter_dev.bot.proactive.agent import KimiAgentRunner
from smarter_dev.bot.proactive.agent import build_kimi_agent
from smarter_dev.bot.proactive.notifications import mention_notification
from smarter_dev.bot.proactive.types import ChannelMessage
from smarter_dev.bot.services.proactive_settings_service import EnabledProactiveChannel
from smarter_dev.bot.services.proactive_settings_service import ProactiveChannelSettings
from tests.bot.privacy_reply_mention_proactive_test import BOT
from tests.bot.privacy_reply_mention_proactive_test import CHANNEL
from tests.bot.privacy_reply_mention_proactive_test import HIDDEN_WORDS
from tests.bot.privacy_reply_mention_proactive_test import KAI
from tests.bot.privacy_reply_mention_proactive_test import KAI_ASIDE
from tests.bot.privacy_reply_mention_proactive_test import KAI_ASIDE_MESSAGE
from tests.bot.privacy_reply_mention_proactive_test import KAI_MENTION
from tests.bot.privacy_reply_mention_proactive_test import KAI_MENTION_MESSAGE
from tests.bot.privacy_reply_mention_proactive_test import KAI_MENTION_SECOND_LINE
from tests.bot.privacy_reply_mention_proactive_test import KEPT_WORDS
from tests.bot.privacy_reply_mention_proactive_test import NIA
from tests.bot.privacy_reply_mention_proactive_test import NIA_TRIGGER
from tests.bot.privacy_reply_mention_proactive_test import NIA_WORDS
from tests.bot.privacy_reply_mention_proactive_test import SKIM_SUMMARY
from tests.bot.privacy_reply_mention_proactive_test import T0
from tests.bot.privacy_reply_mention_proactive_test import WINDOW
from tests.bot.selective_history_fixture import GUILD
from tests.bot.selective_history_fixture import MALFORMED_LEDGER
from tests.bot.selective_history_fixture import MISSING_LEDGER
from tests.bot.selective_history_fixture import SAVED

HISTORY_KEY = f"proactive:guild-history:{GUILD}"
# Words that only ever reached the history through a summary.
SUMMARY_WORDS = (SKIM_SUMMARY, "kai keeps talking with nia about the private benchmark")
EDITED_MENTION = "kai edited the mention to ask about tokio instead"
IMPERFECT_SAMPLES = {
    "missing-ledger": MISSING_LEDGER,
    "malformed-ledger": MALFORMED_LEDGER,
}
ALL_SAMPLES = {"ledgered": SAVED, **IMPERFECT_SAMPLES}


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


class _Discord:
    """Answers ``fetch_message`` from the window, with any edits, or fails
    every call when ``available`` is False."""

    def __init__(self, *, available: bool = True, edits: dict[str, str] | None = None):
        self.available = available
        self.edits = edits or {}
        self.fetched: list[tuple[int, int]] = []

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
            get_guild_channel=lambda channel_id: SimpleNamespace(name="general"),
            get_guild=lambda guild_id: SimpleNamespace(name="Smarter Dev"),
            get_guilds_view=lambda: {int(GUILD): SimpleNamespace(id=int(GUILD))},
            get_message=lambda message_id: None,
        ),
    )


# -- one embedded wake over a saved history -----------------------------------


@pytest.fixture
def embedded_wake(monkeypatch):
    """``await embedded_wake(saved, discord)`` runs one wake of the embedded
    agent over ``saved`` and returns what the model received and what the
    wake wrote back."""
    monkeypatch.setenv(proactive.WATCHER_MODEL_ENV_VAR, "z-ai/glm-5.3-flash")

    async def wake(saved: str, discord: _Discord) -> SimpleNamespace:
        redis = fakeredis.aioredis.FakeRedis()
        await redis.set(HISTORY_KEY, saved)
        run = proactive.ProactiveRuntime(_bot(discord, redis), start_consumers=False)
        run._agent_model_id = "test-agent"
        monkeypatch.setattr(proactive, "runtime", run)
        monkeypatch.setattr(run, "skim", lambda: SimpleNamespace())
        monkeypatch.setattr(proactive, "_schedule_producer", lambda state: None)
        model_inputs: list[str] = []

        def respond(messages, info: AgentInfo) -> ModelResponse:
            model_inputs.append(ModelMessagesTypeAdapter.dump_json(messages).decode())
            return ModelResponse(parts=[TextPart("quiet")])

        runner = KimiAgentRunner(
            agent=build_kimi_agent(FunctionModel(respond), system_prompt="be helpful"),
            summarize=AsyncMock(return_value="note"),
        )
        run.agent_runner_for = lambda state: runner
        state = run.guild_state_for(int(GUILD))
        state.queue.push(
            mention_notification(
                NIA_TRIGGER, channel_id=CHANNEL, channel_name="general"
            )
        )

        await proactive._consume_guild_once(state)

        written = await redis.get(HISTORY_KEY)
        return SimpleNamespace(
            model_input="\n".join(model_inputs),
            saved=written.decode(),
            # Both, decoded the way a reader sees them (no JSON escapes).
            text=_decoded("\n".join(model_inputs)) + "\n" + _decoded(written.decode()),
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


@pytest.mark.parametrize("sample", list(ALL_SAMPLES.values()), ids=list(ALL_SAMPLES))
async def test_a_switch_during_the_memory_refresh_is_read_by_the_new_choice(
    embedded_wake, monkeypatch, sample
):
    """The history is loaded and checked while kai allows every message;
    kai switches while the memory block loads."""

    refreshed: list[str] = []

    async def memory_while_kai_switches(run, guild_id) -> str:
        refreshed.append(guild_id)
        _selective()
        return ""

    monkeypatch.setattr(proactive, "load_memory_block", memory_while_kai_switches)

    seen = await embedded_wake(sample.read_text(), _Discord())

    assert refreshed == [GUILD]
    for words in (*HIDDEN_WORDS, *SUMMARY_WORDS):
        assert words not in seen.text
    if sample == SAVED:
        for words in KEPT_WORDS:
            assert words in seen.model_input
