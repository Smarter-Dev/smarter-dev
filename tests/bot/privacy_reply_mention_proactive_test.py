"""The embedded proactive agent for a member on "replies and mentions only".

kai is the member. One stretch of channel history holds, from kai: an aside
with a file, a real @mention of the bot, a reply to the bot with the ping
off, a reply to nia, the bot's name typed as text, an ``@everyone`` and a
plain follow-up. nia then activates the agent. Every model-visible text the
agent stores (its channel tools, its skim, its wake brief) records which
messages it was written from, so each later read keeps exactly kai's
@mention and no-ping reply: after a round trip through storage, after kai
narrows or widens the setting, and after a full opt-out. Text stored without
that record is read the strict way. Synthetic users only.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from unittest.mock import AsyncMock

from pydantic_ai.messages import ModelMessage
from pydantic_ai.messages import ModelRequest
from pydantic_ai.messages import ModelResponse
from pydantic_ai.messages import TextPart
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.messages import UserPromptPart
from pydantic_ai.models.function import AgentInfo
from pydantic_ai.models.function import FunctionModel

from smarter_dev.bot.privacy.blocked_users import BLOCKED_PLACEHOLDER
from smarter_dev.bot.privacy.blocked_users import first_snowflake
from smarter_dev.bot.privacy.blocked_users import get_blocked_users
from smarter_dev.bot.privacy.gate import blank_proactive_messages
from smarter_dev.bot.proactive import adapter
from smarter_dev.bot.proactive.agent import AgentDeps
from smarter_dev.bot.proactive.agent import KimiAgentRunner
from smarter_dev.bot.proactive.agent import ToolBudget
from smarter_dev.bot.proactive.agent import build_kimi_agent
from smarter_dev.bot.proactive.environment import ChannelEnvironment
from smarter_dev.bot.proactive.environment import InstructionStore
from smarter_dev.bot.proactive.environment import WakeActions
from smarter_dev.bot.proactive.history_store import _parse
from smarter_dev.bot.proactive.history_store import _payload
from smarter_dev.bot.proactive.message_privacy import LEDGER_KEY
from smarter_dev.bot.proactive.message_privacy import LedgeredText
from smarter_dev.bot.proactive.message_privacy import MessageFacts
from smarter_dev.bot.proactive.message_privacy import segment_hidden
from smarter_dev.bot.proactive.notifications import NotificationQueue
from smarter_dev.bot.proactive.notifications import mention_notification
from smarter_dev.bot.proactive.notifications import mode_change_notification
from smarter_dev.bot.proactive.notifications import reaction_notification
from smarter_dev.bot.proactive.notifications import recovery_notification
from smarter_dev.bot.proactive.notifications import reply_notification
from smarter_dev.bot.proactive.notifications import watcher_summary_notification
from smarter_dev.bot.proactive.types import ActivationContext
from smarter_dev.bot.proactive.types import ChannelAttachment
from smarter_dev.bot.proactive.types import ChannelMessage

KAI = "111111111111111111"
NIA = "222222222222222222"
BOT = "999999999999999999"
CHANNEL = "444444444444444444"
REPLY = 19
T0 = datetime(2026, 10, 3, 12, 0, tzinfo=UTC)
FIRST_ID = first_snowflake(T0)

KAI_ASIDE = "kai aside about the private benchmark"
KAI_FILE = "https://cdn.discordapp.com/attachments/1/2/kai-aside.png"
KAI_MENTION = "kai asks the bot with a real mention"
KAI_MENTION_SECOND_LINE = "and a second line of the same mention"
KAI_NO_PING = "kai answers the bot without a ping"
KAI_TO_NIA = "kai tells nia something private"
KAI_TO_NIA_SECOND_LINE = "on a second line nia should keep private"
KAI_NAME_ONLY = "kai types smarter-bot as plain text"
KAI_EVERYONE = "kai pings everyone about lunch"
KAI_FOLLOW_UP = "kai plain follow-up after the mention"
NIA_WORDS = "nia asks about tokio"
HIDDEN_WORDS = (
    KAI_ASIDE,
    KAI_FILE,
    KAI_TO_NIA,
    KAI_TO_NIA_SECOND_LINE,
    KAI_NAME_ONLY,
    KAI_EVERYONE,
    KAI_FOLLOW_UP,
)
KEPT_WORDS = (KAI_MENTION, KAI_MENTION_SECOND_LINE, KAI_NO_PING)
SKIM_SUMMARY = "skim: kai and nia talked about benchmarks"


def _id(offset: int) -> str:
    return str(FIRST_ID + offset)


def _message(
    offset: int,
    author_id: str,
    name: str,
    content: str,
    *,
    reply_to: str | None = None,
    mentions: tuple[str, ...] = (),
    everyone: bool = False,
    attachments: tuple[ChannelAttachment, ...] = (),
    addressed: bool = False,
) -> ChannelMessage:
    return ChannelMessage(
        id=_id(offset),
        timestamp=T0 + timedelta(seconds=offset),
        author_id=author_id,
        author_name=name,
        author_display=name,
        is_bot=author_id == BOT,
        content=content,
        reply_to_id=reply_to,
        mention_user_ids=mentions,
        mention_everyone=everyone,
        attachment_count=len(attachments),
        sticker_count=0,
        message_type=REPLY if reply_to else 0,
        attachments=attachments,
        addressed_to_bot=addressed,
    )


NIA_QUESTION = _message(10, NIA, "nia", NIA_WORDS)
BOT_ANSWER = _message(11, BOT, "smarter-bot", "the bot answers nia")
KAI_ASIDE_MESSAGE = _message(
    12, KAI, "kai", KAI_ASIDE, attachments=(ChannelAttachment("kai-aside.png", KAI_FILE),)
)
KAI_MENTION_MESSAGE = _message(
    13, KAI, "kai", f"<@{BOT}> {KAI_MENTION}\n{KAI_MENTION_SECOND_LINE}",
    mentions=(BOT,),
    addressed=True,
)
KAI_NO_PING_MESSAGE = _message(14, KAI, "kai", KAI_NO_PING, reply_to=BOT_ANSWER.id, addressed=True)
KAI_TO_NIA_MESSAGE = _message(
    15, KAI, "kai", f"{KAI_TO_NIA}\n{KAI_TO_NIA_SECOND_LINE}", reply_to=NIA_QUESTION.id
)
KAI_NAME_MESSAGE = _message(16, KAI, "kai", KAI_NAME_ONLY)
KAI_EVERYONE_MESSAGE = _message(17, KAI, "kai", f"@everyone {KAI_EVERYONE}", everyone=True)
KAI_FOLLOW_UP_MESSAGE = _message(18, KAI, "kai", KAI_FOLLOW_UP)
NIA_TRIGGER = _message(19, NIA, "nia", f"<@{BOT}> what did kai say?", mentions=(BOT,), addressed=True)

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


def _member_text(messages: list[ModelMessage]) -> str:
    """Everything members' messages could reach the model through."""
    texts = []
    for message in messages:
        if not isinstance(message, ModelRequest):
            continue
        for part in message.parts:
            if isinstance(part, UserPromptPart | ToolReturnPart) and isinstance(part.content, str):
                texts.append(part.content)
    return "\n".join(texts)


def _assert_only_directed(text: str) -> None:
    for words in KEPT_WORDS:
        assert words in text
    for words in HIDDEN_WORDS:
        assert words not in text
    assert NIA_WORDS in text


def _stored_and_read(messages: list[ModelMessage]) -> list[ModelMessage]:
    """One trip through Redis and the read-side check the plugin runs."""
    return blank_proactive_messages(_parse(_payload(messages)))


def _tool_calls_model(*calls: tuple[str, dict]) -> FunctionModel:
    """A model that calls each tool once, in order, then finishes."""

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        returned = sum(
            isinstance(part, ToolReturnPart)
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
        )
        if returned < len(calls):
            name, args = calls[returned]
            return ModelResponse(parts=[ToolCallPart(name, args, tool_call_id=f"call-{returned}")])
        return ModelResponse(parts=[TextPart("done")])

    return FunctionModel(respond)


def _deps(**overrides) -> AgentDeps:
    return AgentDeps(
        actions=WakeActions(),
        skim_transcript=AsyncMock(return_value=SKIM_SUMMARY),
        budget=ToolBudget(),
        enabled_channels={CHANNEL: "general"},
        channel_envs={CHANNEL: ChannelEnvironment(visible=list(WINDOW), bot_user_id=BOT)},
        instruction_stores={CHANNEL: InstructionStore(seed="SEED")},
        **overrides,
    )


async def _wake_with_tools(*calls: tuple[str, dict]) -> list[ModelMessage]:
    """The agent's stored history after one wake that called ``calls``,
    while kai still allowed every message. The brief names no message."""
    runner = KimiAgentRunner(
        agent=build_kimi_agent(_tool_calls_model(*calls), system_prompt="be helpful"),
        summarize=AsyncMock(return_value="note"),
    )
    brief = LedgeredText.plain("NOTIFICATIONS since your last wake (oldest first):")
    await runner.wake(brief.text, _deps(brief_ledger=brief))
    return runner.history


def _selective() -> None:
    get_blocked_users().load(2, [], directed_only_user_ids=[KAI])


HISTORY_CALL = ("channel_history", {"channel_id": CHANNEL, "limit": 20})
LOOKUP_ASIDE_CALL = ("lookup_message", {"channel_id": CHANNEL, "message_id": KAI_ASIDE_MESSAGE.id})
LOOKUP_MENTION_CALL = ("lookup_message", {"channel_id": CHANNEL, "message_id": KAI_MENTION_MESSAGE.id})
SKIM_CALL = ("skim_messages", {"channel_id": CHANNEL, "around_message_id": NIA_TRIGGER.id})


async def test_tool_returns_carry_the_message_ledger():
    history = await _wake_with_tools(HISTORY_CALL)

    [returned] = [
        part
        for message in history
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, ToolReturnPart)
    ]
    # The completion timestamp line names no message; one segment per
    # message follows it.
    timestamp_segment, *message_segments = returned.metadata[LEDGER_KEY]["segments"]
    assert timestamp_segment == {"lines": 1, "messages": []}
    assert len(message_segments) == len(WINDOW)
    assert message_segments[3]["messages"] == [
        {"id": KAI_MENTION_MESSAGE.id, "author_id": KAI, "addressed": True}
    ]
    assert message_segments[2]["messages"] == [
        {"id": KAI_ASIDE_MESSAGE.id, "author_id": KAI, "addressed": False}
    ]


async def test_narrowing_after_storage_keeps_only_the_mention_and_the_no_ping_reply():
    stored = _parse(_payload(await _wake_with_tools(HISTORY_CALL)))
    assert KAI_ASIDE in _member_text(stored)

    _selective()
    read = _stored_and_read(stored)

    _assert_only_directed(_member_text(read))
    assert _member_text(read).count(BLOCKED_PLACEHOLDER) == 5


async def test_two_round_trips_keep_the_same_lines():
    history = await _wake_with_tools(HISTORY_CALL)
    _selective()

    once = _stored_and_read(history)
    twice = _stored_and_read(once)

    assert _member_text(twice) == _member_text(once)
    _assert_only_directed(_member_text(twice))


async def test_lookups_are_checked_message_by_message():
    history = await _wake_with_tools(LOOKUP_ASIDE_CALL, LOOKUP_MENTION_CALL)
    _selective()

    text = _member_text(_stored_and_read(history))

    assert KAI_MENTION in text
    assert KAI_ASIDE not in text
    assert KAI_FILE not in text


async def test_a_skim_is_withheld_when_any_message_it_read_is_hidden():
    history = await _wake_with_tools(SKIM_CALL)
    assert SKIM_SUMMARY in _member_text(_stored_and_read(history))

    _selective()

    assert SKIM_SUMMARY not in _member_text(_stored_and_read(history))


async def test_widening_does_not_show_plain_messages_hidden_before_the_switch():
    history = await _wake_with_tools(HISTORY_CALL)
    get_blocked_users().load(3, [], all_from={KAI: T0 + timedelta(days=1)})

    _assert_only_directed(_member_text(_stored_and_read(history)))


async def test_a_full_opt_out_hides_every_message_and_the_member_id():
    history = await _wake_with_tools(HISTORY_CALL)
    get_blocked_users().load(4, [KAI])

    text = _member_text(_stored_and_read(history))

    for words in (*KEPT_WORDS, *HIDDEN_WORDS):
        assert words not in text
    assert KAI not in text
    assert NIA_WORDS in text


async def test_a_tool_return_without_a_ledger_is_withheld_whole_without_discord():
    """With no ledger and no Discord recheck, nothing in the read can be traced
    to a message, so all of it is withheld; nia's lines come back only through
    the plugin's Discord recheck (``privacy_embedded_recheck_test``)."""
    history = await _wake_with_tools(HISTORY_CALL)
    legacy = [
        replace(
            message,
            parts=[
                replace(part, metadata=None) if isinstance(part, ToolReturnPart) else part
                for part in message.parts
            ],
        )
        if isinstance(message, ModelRequest)
        else message
        for message in history
    ]
    _selective()

    text = _member_text(_stored_and_read(legacy))

    for words in (*KEPT_WORDS, *HIDDEN_WORDS, NIA_WORDS):
        assert words not in text


async def test_a_ledger_that_does_not_match_its_text_is_dropped_and_read_strictly():
    history = await _wake_with_tools(HISTORY_CALL)

    def broken(part):
        segments = part.metadata[LEDGER_KEY]["segments"]
        return replace(part, metadata={LEDGER_KEY: {"segments": segments[:-1]}})

    mismatched = [
        replace(
            message,
            parts=[broken(part) if isinstance(part, ToolReturnPart) else part for part in message.parts],
        )
        if isinstance(message, ModelRequest)
        else message
        for message in history
    ]
    _selective()

    read = _stored_and_read(mismatched)
    text = _member_text(read)

    assert KAI_MENTION not in text
    assert KAI_ASIDE not in text
    [returned] = [
        part
        for message in read
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, ToolReturnPart)
    ]
    assert not (returned.metadata or {}).get(LEDGER_KEY)


def _brief_notifications():
    window_env = ChannelEnvironment(visible=list(WINDOW), bot_user_id=BOT)
    return [
        mention_notification(KAI_MENTION_MESSAGE, channel_id=CHANNEL, channel_name="general"),
        reply_notification(
            KAI_NO_PING_MESSAGE,
            window_env.lookup(BOT_ANSWER.id),
            channel_id=CHANNEL,
            channel_name="general",
        ),
        recovery_notification(
            missed=[KAI_ASIDE_MESSAGE, NIA_QUESTION],
            created_at=T0 + timedelta(seconds=30),
            channel_id=CHANNEL,
            channel_name="general",
        ),
        watcher_summary_notification(
            summary="kai and nia talk about the private benchmark",
            message_ids=[KAI_FOLLOW_UP_MESSAGE.id],
            sources=tuple(
                facts for message in WINDOW for facts in message.privacy_facts()
            ),
            wake=True,
            created_at=T0 + timedelta(seconds=31),
            channel_id=CHANNEL,
            channel_name="general",
        ),
    ]


async def _consume(notifications) -> KimiAgentRunner:
    queue = NotificationQueue()
    for notification in notifications:
        queue.push(notification)
    runner = KimiAgentRunner(
        agent=build_kimi_agent(_tool_calls_model(), system_prompt="be helpful"),
        summarize=AsyncMock(return_value="note"),
    )
    consumer = adapter.AgentConsumer(
        agent_runner=runner,
        skim=AsyncMock(),
        agent_model_id="agent-model",
        notification_queue=queue,
        instruction_stores={CHANNEL: InstructionStore(seed="SEED")},
        enabled_channels={CHANNEL: "general"},
        channel_envs={CHANNEL: ChannelEnvironment(visible=list(WINDOW), bot_user_id=BOT)},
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
    return runner


def _brief_request(history: list[ModelMessage]) -> ModelRequest:
    return next(
        message
        for message in history
        if isinstance(message, ModelRequest)
        and any(isinstance(part, UserPromptPart) for part in message.parts)
    )


async def test_the_wake_brief_is_stored_with_its_ledger_on_the_request():
    runner = await _consume(_brief_notifications())

    request = _brief_request(runner.history)
    ledger = request.metadata[LEDGER_KEY]
    brief_index = ledger["part"]
    assert isinstance(request.parts[brief_index], UserPromptPart)
    assert KAI_ASIDE in request.parts[brief_index].content


async def test_after_narrowing_the_stored_brief_keeps_the_mention_and_reply_only():
    runner = await _consume(_brief_notifications())
    _selective()

    brief = _member_text([_brief_request(_stored_and_read(runner.history))])

    assert KAI_MENTION in brief
    assert KAI_NO_PING in brief
    assert KAI_ASIDE not in brief
    assert KAI_FILE not in brief
    assert "private benchmark" not in brief
    # nia's recovered message stays: recovery is checked line by line.
    assert NIA_WORDS in brief
    assert "NOTIFICATIONS since your last wake" in brief


async def test_queued_notifications_are_checked_against_the_list_at_wake_time():
    notifications = _brief_notifications()
    _selective()

    runner = await _consume(notifications)

    brief = _member_text([_brief_request(runner.history)])
    assert KAI_MENTION in brief
    assert KAI_NO_PING in brief
    assert KAI_ASIDE not in brief
    assert "private benchmark" not in brief


async def test_a_summary_without_sources_is_withheld_once_any_rule_applies():
    unsourced = watcher_summary_notification(
        summary="kai and nia talk about the private benchmark",
        message_ids=[KAI_FOLLOW_UP_MESSAGE.id],
        wake=True,
        created_at=T0,
        channel_id=CHANNEL,
        channel_name="general",
    )
    runner = await _consume([unsourced])
    assert "private benchmark" in _member_text(_stored_and_read(runner.history))

    _selective()

    assert "private benchmark" not in _member_text(_stored_and_read(runner.history))


async def test_a_brief_stored_without_a_ledger_is_withheld_while_a_member_is_selective():
    legacy = [
        ModelRequest(parts=[UserPromptPart(content=f"NOTIFICATIONS\n> {KAI_ASIDE}")]),
        ModelResponse(parts=[TextPart("done")]),
    ]
    assert KAI_ASIDE in _member_text(_stored_and_read(legacy))

    _selective()

    assert KAI_ASIDE not in _member_text(_stored_and_read(legacy))


async def test_the_watcher_summary_names_every_message_it_read_as_a_source():
    queue = NotificationQueue()
    watcher = AsyncMock()
    watcher.decide = AsyncMock(
        return_value=(
            adapter.WatcherDecision(
                wake=True,
                reason="worth a look",
                relevant_message_ids=[NIA_TRIGGER.id],
                summary="nia asks the bot about kai",
            ),
            {"input_tokens": 1, "output_tokens": 1},
        )
    )
    producer = adapter.WatcherProducer(
        watcher=watcher,
        instruction_store=InstructionStore(seed="SEED"),
        watcher_model_id="watcher-model",
        notification_queue=queue,
    )
    plain_trigger = replace(NIA_TRIGGER, mention_user_ids=(), addressed_to_bot=False)

    await producer.produce(
        ActivationContext(
            channel_name="general",
            guild_name="Smarter Dev",
            bot_user_id=BOT,
            activated_at=T0 + timedelta(seconds=40),
            history=WINDOW[:-1],
            new_messages=[plain_trigger],
            channel_id=CHANNEL,
        )
    )

    [summary] = queue.items
    source_ids = {facts.message_id for facts in summary.ledgered_body().segments[0].messages}
    assert source_ids == {message.id for message in WINDOW}
    assert MessageFacts(KAI_MENTION_MESSAGE.id, KAI, True) in summary.ledgered_body().segments[0].messages


def test_a_reaction_follows_the_reactor_and_is_never_addressed():
    reaction = reaction_notification(
        reactor_name="kai",
        reactor_id=KAI,
        emoji="👍",
        message_id=BOT_ANSWER.id,
        message_preview="the bot answers nia",
        created_at=T0 + timedelta(seconds=20),
        channel_id=CHANNEL,
        channel_name="general",
    )
    mode = mode_change_notification(
        mode="active", cause="a mention", until=None, created_at=T0, channel_id=CHANNEL
    )
    _selective()

    assert segment_hidden(get_blocked_users(), reaction.ledgered_body().segments[0])
    assert not segment_hidden(get_blocked_users(), mode.ledgered_body().segments[0])
