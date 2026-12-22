"""Both identities of the chat bot: the existing one and Qubit (#596).

The cases live in ``tests/fixtures/qubit_identity_cases.json``, of which
proactive-agent holds an identical copy, so both repositories answer them the
same way. Each case is one member's message, and says whether it is addressed
to the bot; the tests put it through every place that asks.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import hikari
import pytest
from pydantic import ValidationError

from smarter_dev.bot.agents import chat_context
from smarter_dev.bot.agents.chat_input_format import build_agent_call
from smarter_dev.bot.bot_identities import snowflake_time
from smarter_dev.bot.plugins import handler_events
from smarter_dev.bot.plugins import mention
from smarter_dev.bot.plugins import proactive
from smarter_dev.bot.privacy import addressed
from smarter_dev.bot.privacy.addressed import identities_for
from smarter_dev.bot.privacy.blocked_users import get_blocked_users
from smarter_dev.bot.proactive import adapter
from smarter_dev.bot.proactive import agent as proactive_agent
from smarter_dev.bot.proactive import history_recheck
from smarter_dev.bot.proactive import watcher
from smarter_dev.bot.proactive.environment import ChannelEnvironment
from smarter_dev.bot.staff_protection import staff_refusal
from smarter_dev.bot.utils.messages import ConversationContextBuilder
from smarter_dev.shared import staff_protection
from smarter_dev.shared.config import Settings
from tests.bot.fake_discord import GUILD_ID
from tests.bot.fake_discord import FakeDiscord
from tests.bot.privacy_reply_mention_chat_test import _fake_bot
from tests.bot.privacy_reply_mention_chat_test import _Memory

FIXTURE = Path(__file__).parents[1] / "fixtures" / "qubit_identity_cases.json"
# Changing the cases means changing this in smarter-dev and proactive-agent.
FIXTURE_SHA256 = "7a04af3cdb8652e1cb7d6181e5d2489802be3411bdb28b0f9362ff16e69fd30c"
SHARED = json.loads(FIXTURE.read_text())
IDS = SHARED["ids"]
OLD, QUBIT, OTHER, MEMBER = (
    IDS["existing_bot"],
    IDS["qubit"],
    IDS["other"],
    IDS["member"],
)
LABELS = list(SHARED["settings"])
CASES = [pytest.param(case, id=case["name"]) for case in SHARED["cases"]]
CASES_WITH_A_TARGET = [
    pytest.param(case, id=case["name"])
    for case in SHARED["cases"]
    if case["message"]["reply"] and case["message"]["reply"]["author_id"]
]
WORDS = "words from kai"
CUTOFF_ID = 1587168254361600000  # the first id at the shared settings' cutoff
GUILD = 42
CHANNEL = 555


@pytest.fixture
def configure(monkeypatch):
    """Run the bot with one of the shared settings."""

    def _configure(label: str) -> None:
        settings = Settings(_env_file=None, **SHARED["settings"][label])
        monkeypatch.setattr(addressed, "get_settings", lambda: settings)

    return _configure


def _user(user_id, name="someone", *, is_bot=False):
    return SimpleNamespace(
        id=int(user_id), username=name, global_name=name, is_bot=is_bot
    )


def _hikari_message(message_id, author, content, *, mentions=(), reply=None):
    sent = snowflake_time(message_id)
    return SimpleNamespace(
        id=int(message_id),
        created_at=sent,
        timestamp=sent,
        author=author,
        member=SimpleNamespace(nickname=None, get_roles=lambda: []),
        content=content,
        type=0,
        referenced_message=None,
        message_reference=None,
        user_mentions_ids=tuple(int(user_id) for user_id in mentions),
        role_mention_ids=(),
        mentions_everyone=False,
        attachments=[],
        stickers=[],
        reactions=[],
        embeds=[],
        interaction=None,
    )


def _message(case: dict):
    """The case's message as the gateway delivers it."""
    raw = case["message"]
    message = _hikari_message(
        raw["id"], _user(MEMBER, "kai"), raw["text"], mentions=raw["mentions"]
    )
    reply = raw["reply"]
    if reply:
        message.type = addressed.REPLY_MESSAGE_TYPE
        message.message_reference = SimpleNamespace(id=int(reply["id"]))
        if reply["author_id"]:
            message.referenced_message = _hikari_message(
                reply["id"], _user(reply["author_id"]), "the message replied to"
            )
    return message


def _set_privacy(mode: str) -> None:
    if mode == "replies and mentions only":
        get_blocked_users().load(2, [], directed_only_user_ids=[MEMBER])
    elif mode == "opted out":
        get_blocked_users().load(2, [MEMBER])


PRIVACY_MODES = ["all messages", "replies and mentions only", "opted out"]


def _readable(case: dict, mode: str) -> bool:
    return mode == "all messages" or (
        mode == "replies and mentions only" and case["addressed"]
    )


def test_the_cases_are_the_ones_proactive_agent_runs():
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256


# -- addressing and consent ---------------------------------------------------


@pytest.mark.parametrize("case", CASES)
def test_every_door_agrees_on_what_is_addressed(case, configure):
    configure(case["settings"])
    message = _message(case)

    assert addressed.addressed_to_bot(message, int(OLD)) is case["addressed"]
    # Chat and the opted-out notice; the proactive bot's own door.
    event = SimpleNamespace(message=message)
    assert mention._bot_was_engaged(event, int(OLD)) is case["addressed"]
    assert proactive.event_engages_bot(message, OLD) is case["addressed"]


@pytest.mark.parametrize("mode", PRIVACY_MODES)
@pytest.mark.parametrize("case", CASES)
def test_what_the_proactive_bot_may_read(case, mode, configure):
    configure(case["settings"])
    _set_privacy(mode)

    converted = proactive.channel_message_from_hikari(_message(case), OLD)

    assert converted.blocked is not _readable(case, mode)
    if not converted.blocked:
        # What the ledger saves with the text.
        assert converted.addressed_to_bot is case["addressed"]


@pytest.mark.parametrize("mode", PRIVACY_MODES)
@pytest.mark.parametrize("case", CASES)
async def test_what_chat_may_read(case, mode, configure, monkeypatch):
    async def channel_info(*args, **kwargs):
        return {"channel_name": "general"}

    monkeypatch.setattr(chat_context, "fetch_channel_info", channel_info)
    configure(case["settings"])
    _set_privacy(mode)
    kai = _message(case)
    # Another member activates the bot later; kai's message is in the window.
    trigger = _hikari_message(
        kai.id + (7_200_000 << 22), _user(OTHER, "nia"), "what did kai say?"
    )
    bot = _fake_bot([kai, trigger])
    bot.get_me = lambda: _user(OLD, "smarter-bot", is_bot=True)

    agent_input = await chat_context.build_initial_input(
        bot=bot,
        channel_id=CHANNEL,
        guild_id=GUILD,
        memory=_Memory(),
        trigger_message=trigger,
    )
    prompt, history = build_agent_call(agent_input, [])

    assert (WORDS in f"{prompt}{history}") is _readable(case, mode)


@pytest.mark.parametrize("case", CASES)
async def test_an_opted_out_person_is_told_why_only_when_they_address_the_bot(
    case, configure, monkeypatch
):
    configure(case["settings"])
    monkeypatch.setattr(mention, "_opted_out_notice_at", {})
    discord = FakeDiscord()
    discord.get_me = lambda: _user(OLD)
    event = SimpleNamespace(message=_message(case), channel_id=CHANNEL)

    await mention._maybe_send_opted_out_notice(discord, event)

    assert len(discord.sent) == (1 if case["addressed"] else 0)


@pytest.mark.parametrize("case", CASES)
def test_what_wakes_the_proactive_agent(case, configure):
    configure(case["settings"])
    message = _message(case)
    converted = proactive.channel_message_from_hikari(message, OLD)
    visible = [converted]
    if message.referenced_message is not None:
        visible.insert(
            0, proactive.channel_message_from_hikari(message.referenced_message, OLD)
        )
    env = ChannelEnvironment(visible=visible, bot_user_id=OLD)

    directed = adapter.bot_directed_message_ids([converted], env, OLD)
    notifications = adapter.engagement_notifications(
        [converted], env, OLD, channel_id="555", channel_name="general"
    )

    assert directed == ([converted.id] if case["addressed"] else [])
    assert len(notifications) == len(directed)


@pytest.mark.parametrize("case", CASES)
def test_a_saved_mention_is_kept_only_while_discord_confirms_it(case, configure):
    configure(case["settings"])
    message = _message(case)
    converted = proactive.channel_message_from_hikari(message, OLD)
    saved = history_recheck._SavedNotification(
        lines=("x",),
        kind="reply" if message.referenced_message else "mention",
        message_id=converted.id,
        author_id=MEMBER,
    )

    assert history_recheck._confirmed(saved, converted, OLD) is case["addressed"]


@pytest.mark.parametrize("unknown", ["", None, "not an id", 0, -5, 1 << 64])
def test_an_unknown_time_is_not_before_the_cutoff(unknown, configure):
    configure("switched")
    identities = identities_for(OLD)

    assert snowflake_time(unknown) is None
    assert not identities.mention_counts([OLD], unknown, "a pinging reply")
    assert not identities.mention_counts([OLD], unknown, None)
    assert identities.mention_counts([OLD], unknown, f"<@{OLD}> hi")
    assert not identities.reply_counts(OLD, unknown)
    assert identities.mention_counts([QUBIT], unknown, None)
    assert identities.reply_counts(QUBIT, unknown)


# -- own messages -------------------------------------------------------------


@pytest.mark.parametrize("label", LABELS)
def test_own_messages_are_recognised_under_both_ids(label, configure):
    configure(label)
    identities = identities_for(int(OLD))

    assert identities.is_me(OLD) and identities.is_me(int(OLD))
    assert identities.is_me(QUBIT) is (label != "unset")
    assert not identities.is_me(MEMBER)
    # Before Discord has sent the bot's own user, nobody is taken for it.
    assert not identities_for(None).is_me(None)
    assert not identities_for(None).is_me(OLD)


@pytest.mark.parametrize("label", LABELS)
async def test_chat_shows_qubits_messages_as_its_own(label, configure, monkeypatch):
    async def channel_info(*args, **kwargs):
        return {"channel_name": "general"}

    monkeypatch.setattr(chat_context, "fetch_channel_info", channel_info)
    configure(label)
    base = int(SHARED["cases"][0]["message"]["id"])
    qubits = _hikari_message(base, _user(QUBIT, "Qubit", is_bot=True), "an answer")
    qubits.attachments = [
        SimpleNamespace(
            url="https://cdn.discordapp.com/attachments/1/2/voice.ogg",
            media_type="audio/ogg",
            filename="voice.ogg",
            size=10,
        )
    ]
    trigger = _hikari_message(base + 1, _user(MEMBER, "kai"), "thanks")
    bot = _fake_bot([qubits, trigger])
    bot.get_me = lambda: _user(OLD, "smarter-bot", is_bot=True)

    agent_input = await chat_context.build_initial_input(
        bot=bot,
        channel_id=CHANNEL,
        guild_id=GUILD,
        memory=_Memory(),
        trigger_message=trigger,
    )
    prompt, history = build_agent_call(agent_input, [])
    text = f"{prompt}{history}"

    me = agent_input.me
    # The chat agent is never offered a file it posted itself.
    assert ("voice.ogg" in text) is (label == "unset")
    if label == "unset":
        assert 'self="true"' not in text and "also-you" not in text
        assert me.model_dump(exclude_none=True) == {
            "user_id": OLD,
            "username": "smarter-bot",
        }
    else:
        assert 'self="true"' in text and "also-you-user-id" in text
        assert me.is_me(OLD) and me.is_me(QUBIT) and not me.is_me(MEMBER)
        assert me.user_id == SHARED["prompt_identity"][label]["user_id"]


@pytest.mark.parametrize("label", LABELS)
def test_help_knows_both_ids(label, configure):
    configure(label)
    builder = ConversationContextBuilder.__new__(ConversationContextBuilder)
    builder.bot = SimpleNamespace(
        get_me=lambda: SimpleNamespace(id=int(OLD), display_name="smarter-bot")
    )
    tool_note = _hikari_message(1, _user(QUBIT), "-# used a tool")

    info = builder._build_me_info()

    assert builder._is_bot_tool_usage_message(tool_note) is (label != "unset")
    if label == "unset":
        assert info == {"bot_name": "smarter-bot", "bot_id": OLD}
    else:
        assert {info["bot_id"], info["also_you"]["bot_id"]} == {OLD, QUBIT}


# -- reactions ----------------------------------------------------------------


@pytest.mark.parametrize("reactor", [MEMBER, OLD, QUBIT], ids=["kai", "old", "qubit"])
@pytest.mark.parametrize("case", CASES_WITH_A_TARGET)
async def test_reactions_reach_the_agent_only_on_its_own_chat_messages(
    case, reactor, configure, monkeypatch
):
    configure(case["settings"])
    target = _message(case).referenced_message
    queued = []

    async def enabled(*args):
        return SimpleNamespace(enabled=True)

    async def enqueue(guild_id, notification):
        queued.append(notification)

    async def nothing(*args):
        return None

    state = SimpleNamespace(
        buffer=[], first_at=0.0, last_at=0.0, active_until=0.0, buffer_arrivals=[]
    )
    monkeypatch.setattr(proactive, "_effective_settings", enabled)
    monkeypatch.setattr(proactive, "_restore_active_window", nothing)
    monkeypatch.setattr(
        proactive,
        "runtime",
        SimpleNamespace(
            bot=SimpleNamespace(
                get_me=lambda: _user(OLD),
                cache=SimpleNamespace(
                    get_message=lambda _id: target,
                    get_guild_channel=lambda _id: None,
                    get_thread=lambda _id: None,
                ),
            ),
            settings_service=lambda: object(),
            enqueue_notification=enqueue,
            state_for=lambda *args: state,
            uses_jev_batching=False,
        ),
    )
    event = SimpleNamespace(
        guild_id=GUILD,
        channel_id=CHANNEL,
        message_id=target.id,
        user_id=int(reactor),
        emoji_name="👍",
        member=SimpleNamespace(display_name="Kai", username="kai"),
    )

    await proactive.on_guild_reaction(event)

    own_reaction = reactor == OLD or (reactor == QUBIT and case["settings"] != "unset")
    # A reaction counts exactly when a plain reply to the same message would:
    # Qubit's messages, and the existing bot's until chat moved.
    if target.author.id == int(QUBIT):
        chat_message = case["settings"] != "unset"
    else:
        chat_message = target.author.id == int(OLD) and (
            case["settings"] != "switched" or target.id < CUTOFF_ID
        )
    assert bool(queued) is (chat_message and not own_reaction)
    assert len(state.buffer) == len(queued)


# -- handlers -----------------------------------------------------------------


class _OptedInAPI:
    """A server where every handler asked for everything, bots included."""

    def __init__(self):
        self.fired = []

    async def get(self, path):
        triggers = ["message", "reaction", "thread_create"]
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "channels": [[str(CHANNEL), trigger] for trigger in triggers],
                "guild_triggers": [[str(GUILD), trigger] for trigger in triggers],
                "bot_message_channels": [str(CHANNEL)],
                "bot_message_guild_triggers": [str(GUILD)],
            },
        )

    async def post(self, path, json_data):
        self.fired.append(json_data["trigger_type"])
        return SimpleNamespace(json=lambda: {"dispatched": True})


@pytest.fixture
def handlers(monkeypatch):
    api = _OptedInAPI()
    monkeypatch.setattr(handler_events, "_get_api_client", lambda: api)
    monkeypatch.setattr(
        handler_events, "_cache", handler_events.ActiveChannelsCache(ttl_seconds=999)
    )
    monkeypatch.setattr(handler_events._activity, "record", lambda *args: None)
    return api


class _Cache:
    def __getattr__(self, name):
        return lambda *args: None


def _bot(me=OLD):
    return SimpleNamespace(
        cache=_Cache(), get_me=lambda: None if me is None else _user(me)
    )


async def _post_message(author_id, *, is_human, me=OLD):
    event = SimpleNamespace(
        is_human=is_human,
        guild_id=GUILD,
        channel_id=CHANNEL,
        message=_hikari_message(1234, _user(author_id), "a post"),
        member=None,
    )
    await handler_events.dispatch_message(_bot(me), event)


async def _react(user_id, monkeypatch, me=OLD):
    monkeypatch.setattr(handler_events, "plugin", SimpleNamespace(bot=_bot(me)))
    await handler_events.on_reaction(
        SimpleNamespace(
            guild_id=GUILD,
            channel_id=CHANNEL,
            message_id=1234,
            user_id=int(user_id),
            emoji_name="👍",
            emoji_id=None,
            member=None,
        )
    )


async def _open_thread(owner_id):
    thread = SimpleNamespace(
        id=999,
        name="a thread",
        parent_id=CHANNEL,
        owner_id=int(owner_id),
        applied_tag_ids=(),
        type=hikari.ChannelType.GUILD_PUBLIC_THREAD,
    )
    await handler_events.dispatch_thread_create(
        _bot(), SimpleNamespace(thread=thread, guild_id=GUILD, newly_created=True)
    )


@pytest.mark.parametrize("label", ["test channels", "switched"])
@pytest.mark.parametrize("me", [OLD, None], ids=["ready", "before ready"])
async def test_qubits_posts_and_reactions_never_fire_a_handler(
    label, me, configure, handlers, monkeypatch
):
    configure(label)

    for is_human in (True, False):
        await _post_message(QUBIT, is_human=is_human, me=me)
    await _react(QUBIT, monkeypatch, me=me)
    await _open_thread(QUBIT)

    assert handlers.fired == []


@pytest.mark.parametrize("label", LABELS)
async def test_the_existing_bots_posts_and_reactions_never_fire_a_handler(
    label, configure, handlers, monkeypatch
):
    configure(label)

    await _post_message(OLD, is_human=False)
    await _react(OLD, monkeypatch)

    assert handlers.fired == []


@pytest.mark.parametrize("label", LABELS)
async def test_everyone_elses_still_fire(label, configure, handlers, monkeypatch):
    configure(label)

    await _post_message(OTHER, is_human=False)  # a foreign bot, opted in
    await _post_message(MEMBER, is_human=True)
    await _react(MEMBER, monkeypatch)
    await _open_thread(MEMBER)
    await _open_thread(OLD)  # as before Qubit

    assert handlers.fired == [
        "message",
        "message",
        "reaction",
        "thread_create",
        "thread_create",
    ]


# -- staff protection ---------------------------------------------------------


@pytest.mark.parametrize("cached", [True, False], ids=["cache", "rest"])
async def test_qubit_as_a_target_is_protected_like_every_bot(cached):
    """The rule reads who the target is on Discord, so Qubit needs no entry in
    it: no automated action may touch Qubit, whatever its roles."""
    discord = FakeDiscord()
    discord.add_member(int(QUBIT), is_bot=True)
    discord.add_member(int(MEMBER))
    discord.cached = cached

    refusal = await staff_refusal(discord, GUILD_ID, int(QUBIT))

    assert refusal == staff_protection.A_BOT
    assert await staff_refusal(discord, GUILD_ID, int(MEMBER)) is None


# -- prompts ------------------------------------------------------------------


def _prompts() -> dict[str, str]:
    names = {"bot_display_name": "smarter-bot", "bot_user_id": OLD}
    return {
        "channel agent": proactive_agent.build_agent_system_prompt(
            channel_name="general", guild_name="Smarter Dev", **names
        ),
        "guild agent": proactive_agent.build_guild_agent_system_prompt(
            guild_name="Smarter Dev", **names
        ),
        "watcher": watcher.build_watcher_prompt(
            instructions="criteria", context_transcript="", new_transcript="", **names
        ),
        "jev watcher": watcher.build_jev_watcher_instructions(
            instructions="criteria", **names
        ),
    }


@pytest.mark.parametrize("label", LABELS)
def test_what_the_prompts_say_about_the_two_ids(label, configure):
    configure(label)
    expected = SHARED["prompt_identity"][label]
    identity = identities_for(OLD).for_prompt("smarter-bot")

    assert {name: getattr(identity, name) for name in expected} == expected
    prompts = _prompts()
    for name in ("channel agent", "guild agent"):
        assert prompts[name].startswith(f"You are {expected['name']}, a member of")
        assert f"messages.{expected['note']} " in prompts[name]
    assert (
        f'"{expected["name"]}" and its Discord user id is '
        f"{expected['user_id']}.{expected['watcher_note']} Judge only"
    ) in prompts["jev watcher"]
    assert f"bot's own messages.{expected['watcher_note']}\n\n" in prompts["watcher"]
    if label == "unset":
        assert not any("Qubit" in text for text in prompts.values())


# -- settings -----------------------------------------------------------------


def test_blank_and_absent_settings_are_the_same():
    absent = Settings(_env_file=None)
    blank = Settings(_env_file=None, **SHARED["settings"]["unset"])

    for settings in (absent, blank):
        assert (settings.qubit_user_id, settings.qubit_switched_at) == ("", None)


@pytest.mark.parametrize(
    "bad",
    [
        {"qubit_user_id": "Qubit"},
        {"qubit_user_id": f"{QUBIT} "},
        {"qubit_user_id": "0" * 18},
        {"qubit_switched_at": "2026-12-28T18:00:00Z"},  # no Qubit id
        {"qubit_user_id": QUBIT, "qubit_switched_at": "2026-12-28T18:00:00"},
        {"qubit_user_id": QUBIT, "qubit_switched_at": "soon"},
    ],
)
def test_a_half_configured_identity_stops_startup(bad):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **bad)
