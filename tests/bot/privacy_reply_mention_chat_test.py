"""Classic chat for a member on "replies and mentions only".

kai is the member. One stretch of channel history holds, from kai: an aside
with a file, a real @mention of the bot, a reply to the bot with the ping
off, a reply to nia, the bot's name typed as text, an ``@everyone`` and a
plain follow-up. Only the @mention and the reply to the bot may reach the
model, on every read: when nia activates the bot, after the history is
stored and read back, and after kai changes the setting. Synthetic users
only.
"""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import MagicMock

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessagesTypeAdapter
from pydantic_ai.messages import ModelResponse
from pydantic_ai.messages import TextPart
from pydantic_ai.models.function import AgentInfo
from pydantic_ai.models.function import FunctionModel

from smarter_dev.bot.agents import chat_context
from smarter_dev.bot.agents.chat_input_format import build_agent_call
from smarter_dev.bot.plugins import mention
from smarter_dev.bot.privacy.addressed import addressed_to_bot
from smarter_dev.bot.privacy.blocked_users import first_snowflake
from smarter_dev.bot.privacy.blocked_users import get_blocked_users
from smarter_dev.bot.privacy.gate import blank_chat_text
from smarter_dev.bot.privacy.gate import blank_model_messages
from smarter_dev.bot.services.chat_engine import _author_blocked
from smarter_dev.shared.privacy_purge import BLOCKED_PLACEHOLDER

KAI = 111111111111111111
NIA = 222222222222222222
BOT = 999
GUILD = 2
CHANNEL = 1
REPLY = 19
T0 = datetime(2026, 10, 3, 12, 0, tzinfo=UTC)
FIRST_ID = first_snowflake(T0)

KAI_ASIDE = "kai aside about the private benchmark"
KAI_FILE = "https://cdn.discordapp.com/attachments/1/2/kai-aside.png"
KAI_MENTION = "kai asks the bot with a real mention"
KAI_NO_PING = "kai answers the bot without a ping"
KAI_TO_NIA = "kai tells nia something private"
KAI_NAME_ONLY = "kai types smarter-bot as plain text"
KAI_EVERYONE = "kai pings everyone about lunch"
KAI_FOLLOW_UP = "kai plain follow-up after the mention"
KAI_OLD_FILE = "https://cdn.discordapp.com/attachments/1/2/kai-old.png"
HIDDEN_WORDS = (KAI_ASIDE, KAI_TO_NIA, KAI_NAME_ONLY, KAI_EVERYONE, KAI_FOLLOW_UP)
KEPT_WORDS = (KAI_MENTION, KAI_NO_PING)


def _id(offset: int) -> int:
    return FIRST_ID + offset


def _user(user_id, name, *, is_bot=False):
    return SimpleNamespace(id=user_id, username=name, global_name=name, is_bot=is_bot)


KAI_USER = _user(KAI, "kai")
NIA_USER = _user(NIA, "nia")
BOT_USER = _user(BOT, "smarter-bot", is_bot=True)


def _attachment(url, filename):
    return SimpleNamespace(url=url, filename=filename, media_type="image/png", size=10)


def _message(
    offset,
    author,
    content,
    *,
    reply_to=None,
    reference_id=None,
    mentions=(),
    attachments=(),
    everyone=False,
):
    is_reply = reply_to is not None or reference_id is not None
    return SimpleNamespace(
        id=_id(offset),
        created_at=T0 + timedelta(seconds=offset),
        timestamp=T0 + timedelta(seconds=offset),
        author=author,
        member=SimpleNamespace(nickname=None, get_roles=lambda: []),
        content=content,
        type=REPLY if is_reply else 0,
        referenced_message=reply_to,
        message_reference=(
            SimpleNamespace(id=reference_id if reference_id else reply_to.id)
            if is_reply
            else None
        ),
        user_mentions_ids=tuple(mentions),
        mentions_everyone=everyone,
        attachments=list(attachments),
        stickers=[],
        reactions=[],
    )


KAI_OLD = _message(1, KAI_USER, "kai old note", attachments=[_attachment(KAI_OLD_FILE, "kai-old.png")])
NIA_QUESTION = _message(10, NIA_USER, "nia asks about tokio")
BOT_ANSWER = _message(11, BOT_USER, "the bot answers nia")
KAI_ASIDE_MESSAGE = _message(12, KAI_USER, KAI_ASIDE, attachments=[_attachment(KAI_FILE, "kai-aside.png")])
KAI_MENTION_MESSAGE = _message(13, KAI_USER, f"<@{BOT}> {KAI_MENTION}", mentions=(BOT,))
KAI_NO_PING_MESSAGE = _message(14, KAI_USER, KAI_NO_PING, reply_to=BOT_ANSWER)
KAI_TO_NIA_MESSAGE = _message(15, KAI_USER, KAI_TO_NIA, reply_to=NIA_QUESTION)
KAI_NAME_MESSAGE = _message(16, KAI_USER, KAI_NAME_ONLY)
KAI_EVERYONE_MESSAGE = _message(17, KAI_USER, f"@everyone {KAI_EVERYONE}", everyone=True)
KAI_FOLLOW_UP_MESSAGE = _message(18, KAI_USER, KAI_FOLLOW_UP)
# nia activates the bot while replying to kai's old file, outside the window.
NIA_TRIGGER = _message(19, NIA_USER, f"<@{BOT}> what about kai's old file?", reply_to=KAI_OLD, mentions=(BOT,))

WINDOW = [
    NIA_QUESTION,
    BOT_ANSWER,
    KAI_ASIDE_MESSAGE,
    KAI_MENTION_MESSAGE,
    KAI_NO_PING_MESSAGE,
    KAI_TO_NIA_MESSAGE,
    KAI_NAME_MESSAGE,
    KAI_EVERYONE_MESSAGE,
    KAI_FOLLOW_UP_MESSAGE,
    NIA_TRIGGER,
]


class _Iterator:
    def __init__(self, messages):
        self._messages = list(messages)

    def limit(self, n):
        return _Iterator(self._messages[:n])

    def __aiter__(self):
        async def generate():
            for message in self._messages:
                yield message

        return generate()


def _fake_bot(messages):
    def fetch_messages(channel_id, before=None, after=None):
        pool = list(reversed(messages))
        if before is not None:
            pool = [m for m in pool if int(m.id) < int(before)]
        if after is not None:
            pool = [m for m in pool if int(m.id) > int(after)]
        return _Iterator(pool)

    async def fetch_member(guild_id, user_id):
        return SimpleNamespace(nickname=None, role_ids=[])

    rest = SimpleNamespace(
        fetch_messages=fetch_messages,
        fetch_roles=AsyncMock(return_value=[]),
        fetch_member=fetch_member,
        fetch_role=AsyncMock(return_value=None),
        create_message=AsyncMock(),
    )
    return SimpleNamespace(
        rest=rest,
        d={},
        get_me=lambda: BOT_USER,
        cache=SimpleNamespace(
            get_guild_channel=lambda cid: SimpleNamespace(name="general"),
            get_guild=lambda gid: SimpleNamespace(name="Smarter Dev"),
            get_message=lambda mid: None,
        ),
    )


class _Memory:
    async def topic_for_activation(self, channel_id):
        return None

    async def get_notes(self, channel_id):
        return None


@pytest.fixture(autouse=True)
def channel_info(monkeypatch):
    monkeypatch.setattr(
        chat_context, "fetch_channel_info", AsyncMock(return_value={"channel_name": "general"})
    )


def _kai_selective():
    get_blocked_users().load(2, [], directed_only_user_ids=[str(KAI)])


def _kai_widened_at(moment):
    get_blocked_users().load(3, [], all_from={str(KAI): moment})


def _kai_opted_out():
    get_blocked_users().load(4, [str(KAI)])


async def _model_input(agent_input, history=()) -> str:
    seen: list[str] = []

    def respond(messages, info: AgentInfo) -> ModelResponse:
        seen.append(ModelMessagesTypeAdapter.dump_json(messages).decode())
        return ModelResponse(parts=[TextPart("ok")])

    prompt, model_history = build_agent_call(agent_input, list(history))
    await Agent(FunctionModel(respond)).run(prompt, message_history=model_history)
    return "\n".join(seen)


async def _initial_input():
    return await chat_context.build_initial_input(
        bot=_fake_bot(WINDOW),
        channel_id=CHANNEL,
        guild_id=GUILD,
        memory=_Memory(),
        trigger_message=NIA_TRIGGER,
    )


def _stored_round_trip(history, blocked=None):
    """What the chat store does: blank on write, serialize, blank on read."""
    stored = ModelMessagesTypeAdapter.dump_json(blank_model_messages(history, blocked))
    return blank_model_messages(ModelMessagesTypeAdapter.validate_json(stored), blocked)


def _assert_only_directed(received: str) -> None:
    for words in KEPT_WORDS:
        assert words in received
    for words in HIDDEN_WORDS:
        assert words not in received
    assert "kai-aside" not in received
    assert "kai-old" not in received


async def _history_after_one_turn() -> list:
    agent_input = await _initial_input()
    prompt, history = build_agent_call(agent_input, [])
    result = await Agent(FunctionModel(lambda m, i: ModelResponse(parts=[TextPart("ok")]))).run(
        prompt, message_history=history
    )
    return result.all_messages()


# -- what counts as addressed to the bot ----------------------------------------


def test_only_a_real_mention_or_a_reply_to_the_bot_is_addressed_to_it():
    assert addressed_to_bot(KAI_MENTION_MESSAGE, BOT)
    assert addressed_to_bot(KAI_NO_PING_MESSAGE, BOT)
    for message in (
        KAI_ASIDE_MESSAGE,
        KAI_TO_NIA_MESSAGE,
        KAI_NAME_MESSAGE,
        KAI_EVERYONE_MESSAGE,
        KAI_FOLLOW_UP_MESSAGE,
    ):
        assert not addressed_to_bot(message, BOT)
    assert not addressed_to_bot(KAI_MENTION_MESSAGE, None)


def test_a_reply_whose_target_discord_left_out_is_resolved_from_the_window():
    reply = _message(20, KAI_USER, "kai replies", reference_id=BOT_ANSWER.id)
    assert addressed_to_bot(reply, BOT, {BOT_ANSWER.id: BOT})
    assert not addressed_to_bot(reply, BOT, {BOT_ANSWER.id: NIA})
    # Nobody can confirm the author: not addressed.
    assert not addressed_to_bot(reply, BOT)


def test_a_bot_message_attached_to_a_non_reply_is_not_a_reply():
    forward = SimpleNamespace(
        id=_id(21),
        type=0,
        user_mentions_ids=(),
        referenced_message=BOT_ANSWER,
        message_reference=SimpleNamespace(id=BOT_ANSWER.id),
    )
    assert not addressed_to_bot(forward, BOT)


# -- the mixed history ------------------------------------------------------------


async def test_only_the_mention_and_the_reply_reach_the_model_when_nia_activates():
    _kai_selective()

    agent_input = await _initial_input()
    received = await _model_input(agent_input)

    _assert_only_directed(received)
    assert received.count(BLOCKED_PLACEHOLDER) == len(HIDDEN_WORDS)
    assert "nia asks about tokio" in received
    # kai is not hidden as a person: their directed messages keep the name.
    assert "kai" in [author.username for author in agent_input.authors]


async def test_the_history_keeps_the_same_messages_across_two_store_round_trips():
    _kai_selective()
    history = await _history_after_one_turn()

    reloaded = _stored_round_trip(_stored_round_trip(history))

    _assert_only_directed(ModelMessagesTypeAdapter.dump_json(reloaded).decode())


async def test_switching_to_selective_after_the_history_was_stored_keeps_the_directed_messages():
    history = await _history_after_one_turn()
    before = ModelMessagesTypeAdapter.dump_json(history).decode()
    assert KAI_ASIDE in before and KAI_FOLLOW_UP in before

    _kai_selective()
    reloaded = _stored_round_trip(history)

    _assert_only_directed(ModelMessagesTypeAdapter.dump_json(reloaded).decode())


async def test_widening_again_does_not_show_what_was_hidden_before():
    history = await _history_after_one_turn()
    _kai_widened_at(T0 + timedelta(days=1))

    reloaded = _stored_round_trip(history)

    _assert_only_directed(ModelMessagesTypeAdapter.dump_json(reloaded).decode())


async def test_a_full_opt_out_hides_even_the_mention_and_the_reply():
    _kai_opted_out()

    agent_input = await _initial_input()
    received = await _model_input(agent_input)

    for words in (*KEPT_WORDS, *HIDDEN_WORDS):
        assert words not in received
    assert str(KAI) not in received
    assert "kai" not in [author.username for author in agent_input.authors]


async def test_a_full_opt_out_after_storage_hides_the_directed_messages_too():
    history = await _history_after_one_turn()
    _kai_opted_out()

    received = ModelMessagesTypeAdapter.dump_json(_stored_round_trip(history)).decode()

    for words in (*KEPT_WORDS, *HIDDEN_WORDS):
        assert words not in received


def test_a_reply_to_a_hidden_message_loses_its_files_but_keeps_its_words():
    rendered = (
        f'<message id="{_id(30)}" user-id="{NIA}" username="nia" reply-to="{_id(1)}" '
        f'reply-to-user-id="{KAI}" reply-to-username="kai">\n'
        "nia replies to kai\n"
        f'<attachment kind="image" on-message="{_id(1)}" url="{KAI_OLD_FILE}"/>\n'
        "</message>"
    )
    _kai_selective()

    blanked = blank_chat_text(rendered)

    assert "nia replies to kai" in blanked
    assert "kai-old" not in blanked
    # A selective member is not hidden as a person.
    assert 'reply-to-username="kai"' in blanked


# -- queued turns ------------------------------------------------------------------


async def test_an_input_built_before_the_switch_is_reblanked_before_the_model_call():
    agent_input = await _initial_input()
    _kai_selective()

    stopped = chat_context.reblank_newly_blocked(agent_input, get_blocked_users())
    received = await _model_input(agent_input)

    assert stopped is False
    _assert_only_directed(received)


async def test_a_queued_trigger_from_kai_still_runs_only_if_it_was_addressed_to_the_bot():
    _kai_selective()
    blocked = get_blocked_users()

    assert not _author_blocked(blocked, KAI_MENTION_MESSAGE, BOT)
    assert not _author_blocked(blocked, KAI_NO_PING_MESSAGE, BOT)
    assert _author_blocked(blocked, KAI_FOLLOW_UP_MESSAGE, BOT)
    assert _author_blocked(blocked, KAI_TO_NIA_MESSAGE, BOT)


# -- routing -------------------------------------------------------------------------


@pytest.fixture
def routing(monkeypatch):
    registry = MagicMock()
    registry.has_active = AsyncMock(return_value=False)
    registry.get = AsyncMock(return_value=None)
    monkeypatch.setattr(mention, "get_chat_engine_registry", MagicMock(return_value=registry))
    monkeypatch.setattr(mention, "get_chat_memory", MagicMock())
    monkeypatch.setattr(mention, "_proactive_channel", AsyncMock(return_value=False))
    monkeypatch.setattr(mention, "_channel_auto_responds", AsyncMock(return_value=True))
    activate = AsyncMock()
    monkeypatch.setattr(mention, "_activate_engine", activate)
    notice = AsyncMock()
    monkeypatch.setattr(mention, "_maybe_send_opted_out_notice", notice)
    bot = SimpleNamespace(get_me=MagicMock(return_value=BOT_USER), rest=SimpleNamespace())
    monkeypatch.setattr(mention, "plugin", SimpleNamespace(bot=bot))
    return SimpleNamespace(activate=activate, notice=notice, registry=registry)


def _event(message):
    return SimpleNamespace(
        message=message, guild_id=GUILD, channel_id=CHANNEL, content=message.content
    )


async def test_kais_mention_and_reply_activate_the_bot(routing):
    _kai_selective()

    await mention.on_message_create(_event(KAI_MENTION_MESSAGE))
    await mention.on_message_create(_event(KAI_NO_PING_MESSAGE))

    assert routing.activate.await_count == 2
    routing.notice.assert_not_awaited()


async def test_kais_plain_message_is_ignored_even_where_the_bot_auto_responds(routing):
    _kai_selective()

    for message in (KAI_ASIDE_MESSAGE, KAI_TO_NIA_MESSAGE, KAI_EVERYONE_MESSAGE):
        await mention.on_message_create(_event(message))

    routing.activate.assert_not_awaited()
    routing.registry.has_active.assert_not_awaited()
    # The opted-out notice is for people who opted out, not for this setting.
    routing.notice.assert_not_awaited()


async def test_an_opted_out_member_still_gets_the_notice(routing):
    _kai_opted_out()

    await mention.on_message_create(_event(KAI_MENTION_MESSAGE))

    routing.activate.assert_not_awaited()
    routing.notice.assert_awaited_once()
