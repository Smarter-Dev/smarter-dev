"""Chat posts as Qubit, everything else as the existing bot (#598).

The sends run through the real hikari client against a local stand-in for
Discord that records which bot's token each request carried.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
from collections import Counter
from datetime import UTC
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import MagicMock

import hikari
import pytest
import yaml
from aiohttp import web
from pydantic import ValidationError

from smarter_dev.bot import chat_sender
from smarter_dev.bot import client
from smarter_dev.bot.agents import chat_tools
from smarter_dev.bot.plugins import mention
from smarter_dev.bot.plugins import proactive
from smarter_dev.bot.services import chat_engine
from smarter_dev.bot.services import discord_voice
from smarter_dev.bot.services.chat_engine import ChannelEngine
from smarter_dev.shared import qubit
from smarter_dev.shared.config import Settings

REPO = Path(__file__).resolve().parents[2]
QUBIT_ID = "1584947190579732483"
READER_TOKEN = "reader-token"
QUBIT_TOKEN = "qubit-token"
READER, QUBIT = f"Bot {READER_TOKEN}", f"Bot {QUBIT_TOKEN}"
CHANNEL, OTHER_CHANNEL = 555000000000000001, 555000000000000002
MESSAGE, MEMBER = 777000000000000001, 888000000000000001
WORDS = "words nobody should log"
CUTOFF = "2099-01-01T00:00:00Z"


class Discord:
    """Records each request's method, path, token and JSON body."""

    def __init__(self) -> None:
        self.requests: list[SimpleNamespace] = []
        self.status = 200

    async def handle(self, request: web.Request) -> web.Response:
        body = await request.read()
        self.requests.append(
            SimpleNamespace(
                method=request.method,
                path=request.path,
                token=request.headers.get("Authorization"),
                body=body.decode("utf-8", "replace"),
            )
        )
        if self.status != 200:
            return web.json_response({"message": "no", "code": 0}, status=self.status)
        if request.method == "PUT":
            return web.Response(status=204)
        return web.json_response(
            {
                "id": str(MESSAGE + 1),
                "channel_id": str(CHANNEL),
                "author": {
                    "id": "1",
                    "username": "b",
                    "discriminator": "0",
                    "avatar": None,
                },
                "content": "",
                "timestamp": "2026-12-28T18:00:00+00:00",
                "edited_timestamp": None,
                "tts": False,
                "mention_everyone": False,
                "mentions": [],
                "mention_roles": [],
                "attachments": [],
                "embeds": [],
                "pinned": False,
                "type": 0,
            }
        )

    @property
    def tokens(self) -> set[str]:
        return {request.token for request in self.requests}


@pytest.fixture
async def discord(monkeypatch):
    stub = Discord()
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", stub.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    real_app = hikari.RESTApp
    monkeypatch.setattr(
        hikari, "RESTApp", lambda: real_app(url=f"http://127.0.0.1:{port}")
    )
    reader_app = hikari.RESTApp()
    await reader_app.start()
    reader = reader_app.acquire(READER_TOKEN, hikari.TokenType.BOT)
    reader.start()
    stub.bot = SimpleNamespace(
        rest=reader,
        d={},
        token=READER_TOKEN,
        get_me=lambda: SimpleNamespace(id=1),
    )
    monkeypatch.setattr(chat_sender, "_opening", asyncio.Lock())
    yield stub
    await chat_sender.close()
    await reader.close()
    await reader_app.close()
    await runner.cleanup()


@pytest.fixture
def configure(monkeypatch):
    def _configure(**values) -> None:
        settings = Settings(
            _env_file=None, **{"qubit_bot_token": QUBIT_TOKEN, **values}
        )
        # Settings takes credentials from their own names, which tests lack.
        settings.qubit_bot_token = values.get("qubit_bot_token", QUBIT_TOKEN)
        monkeypatch.setattr(qubit, "get_settings", lambda: settings)

    return _configure


OFF: dict = {}
RECOGNISED = {"qubit_user_id": QUBIT_ID}
SWITCHED = {"qubit_user_id": QUBIT_ID, "qubit_switched_at": CUTOFF}
TESTING = {
    "qubit_user_id": QUBIT_ID,
    "qubit_test_channel_ids": f" {CHANNEL} ,{MESSAGE}",
}
TESTING_ELSEWHERE = {
    "qubit_user_id": QUBIT_ID,
    "qubit_test_channel_ids": str(OTHER_CHANNEL),
}


# -- every chat send the bot makes ---------------------------------------------


def _engine(discord) -> ChannelEngine:
    return ChannelEngine(
        bot=discord.bot, channel_id=CHANNEL, guild_id=42, on_deactivate=None
    )


class _Message(SimpleNamespace):
    def __int__(self) -> int:  # how hikari reads the message replied to
        return self.id


def _event():
    author = SimpleNamespace(id=MEMBER)
    return SimpleNamespace(
        channel_id=CHANNEL,
        guild_id=42,
        message=_Message(id=MESSAGE, author=author, created_at=datetime.now(UTC)),
    )


async def _identity(content, *_args):
    return content


async def _engine_text(discord, monkeypatch):
    monkeypatch.setattr(chat_engine, "bot_channel_mentions", _identity)
    await _engine(discord)._send_message_part(WORDS, reply_to=MESSAGE, attachments=[])


async def _engine_latex(discord, _monkeypatch):
    await _engine(discord)._send_latex_image(
        b"png", "a.png", "image/png", reply_to=None
    )


async def _engine_images(discord, _monkeypatch):
    image = SimpleNamespace(data=b"png", filename="a.png", mime_type="image/png")
    await _engine(discord)._post_images([image], MESSAGE)


async def _engine_error(discord, _monkeypatch):
    await _engine(discord)._post_error(WORDS)


async def _engine_notice(discord, _monkeypatch):
    row = hikari.impl.MessageActionRowBuilder()
    row.add_interactive_button(
        hikari.ButtonStyle.PRIMARY, "model_budget_fallback:1", label="Answer"
    )
    await _engine(discord)._post_notice(WORDS, components=[row])


async def _status(discord, _monkeypatch):
    deps = SimpleNamespace(bot=discord.bot, channel_id=CHANNEL)
    await chat_tools._post_status(SimpleNamespace(deps=deps), WORDS)


async def _reaction(discord, _monkeypatch):
    deps = SimpleNamespace(bot=discord.bot, channel_id=CHANNEL)
    await chat_tools.add_reaction(SimpleNamespace(deps=deps), str(MESSAGE), "👍")


async def _limit_notice(discord, monkeypatch):
    monkeypatch.setattr(
        mention,
        "over_limit_status",
        AsyncMock(return_value=SimpleNamespace(retry_epoch=1)),
    )
    monkeypatch.setattr(mention, "claim_notice_throttle", AsyncMock(return_value=True))
    monkeypatch.setattr(mention, "format_over_limit_notice", lambda *_a: WORDS)
    discord.bot.d = {"api_client": object(), "chat_memory_redis": object()}
    monkeypatch.setattr(mention, "get_chat_memory", lambda: MagicMock())
    assert await mention._reject_when_over_limit(discord.bot, _event())


async def _usage_warning(discord, monkeypatch):
    warning = SimpleNamespace(percentage=80)
    monkeypatch.setattr(
        mention, "record_directed_messages", AsyncMock(return_value=[warning])
    )
    monkeypatch.setattr(mention, "format_usage_warning_notice", lambda *_a: WORDS)
    discord.bot.d = {"api_client": object(), "chat_memory_redis": object()}
    monkeypatch.setattr(mention, "get_chat_memory", lambda: MagicMock())
    await mention._record_engaged_message(discord.bot, _event())


async def _opted_out_notice(discord, monkeypatch):
    monkeypatch.setattr(mention, "_opted_out_notice_at", {})
    monkeypatch.setattr(mention, "_bot_was_engaged", lambda *_a: True)
    await mention._maybe_send_opted_out_notice(discord.bot, _event())


async def _capacity_notice(discord, monkeypatch):
    monkeypatch.setattr(mention, "plugin", SimpleNamespace(bot=discord.bot))
    monkeypatch.setattr(mention, "is_channel_on_cooldown", lambda _id: False)
    monkeypatch.setattr(
        mention, "rate_limiter", SimpleNamespace(check_token_limit=lambda: False)
    )
    await mention._activate_engine(MagicMock(), _event())


async def _forum_reply(discord, _monkeypatch):
    response = {"should_respond": True, "response_content": WORDS}
    await client.post_agent_responses(discord.bot, CHANNEL, [response])


async def _embedded_reply(discord, monkeypatch):
    monkeypatch.setattr(proactive, "bot_channel_mentions", _identity)
    await proactive.dispatch_response(
        discord.bot, channel_id=CHANNEL, content=WORDS, reply_to_id=str(MESSAGE)
    )


SENDS = {
    "reply": _engine_text,
    "latex": _engine_latex,
    "image": _engine_images,
    "error": _engine_error,
    "notice": _engine_notice,
    "status": _status,
    "reaction": _reaction,
    "limit_notice": _limit_notice,
    "usage_warning": _usage_warning,
    "opted_out_notice": _opted_out_notice,
    "capacity_notice": _capacity_notice,
    "forum_reply": _forum_reply,
    "embedded reply": _embedded_reply,
}
each_send = pytest.mark.parametrize("name", list(SENDS))


@each_send
@pytest.mark.parametrize(
    ("values", "token"),
    [
        (OFF, READER),
        (RECOGNISED, READER),
        (TESTING_ELSEWHERE, READER),
        (TESTING, QUBIT),
        (SWITCHED, QUBIT),
    ],
    ids=["off", "recognised", "other test channel", "test channel", "switched"],
)
async def test_the_switch_picks_the_bot(
    name, values, token, discord, configure, monkeypatch
):
    configure(**values)
    await SENDS[name](discord, monkeypatch)

    assert [request.token for request in discord.requests] == [token]
    assert f"/channels/{CHANNEL}/messages" in discord.requests[0].path


@each_send
async def test_both_bots_send_the_same_request(name, discord, configure, monkeypatch):
    configure(**OFF)
    await SENDS[name](discord, monkeypatch)
    configure(**SWITCHED)
    await SENDS[name](discord, monkeypatch)

    old, new = discord.requests
    assert (old.method, old.path) == (new.method, new.path)
    if name not in ("latex", "image"):  # multipart: a random boundary
        assert old.body == new.body


@each_send
@pytest.mark.parametrize("token", ["", "two words", "line\nbreak", "tökén"])
async def test_without_a_usable_token_nothing_is_sent(
    name, token, discord, configure, monkeypatch, caplog
):
    configure(**SWITCHED, qubit_bot_token=token)
    with caplog.at_level(logging.DEBUG):
        await SENDS[name](discord, monkeypatch)

    assert discord.requests == []
    _assert_logged(caplog, name, "status=None error=QubitUnavailable")
    if token:
        assert token not in caplog.text


@each_send
@pytest.mark.parametrize(
    ("status", "error"), [(401, "UnauthorizedError"), (403, "ForbiddenError")]
)
async def test_a_refused_send_is_logged_and_never_falls_back(
    name, status, error, discord, configure, monkeypatch, caplog
):
    configure(**SWITCHED)
    discord.status = status
    with caplog.at_level(logging.INFO):
        await SENDS[name](discord, monkeypatch)

    assert discord.tokens == {QUBIT}
    _assert_logged(caplog, name, f"status={status} error={error}")


def _assert_logged(caplog, name, outcome):
    feature = name.split()[-1]
    logged = [
        record
        for record in caplog.records
        if record.name == chat_sender.__name__ and record.levelno == logging.ERROR
    ]
    assert logged
    for record in logged:
        assert record.getMessage() == (
            f"Qubit send failed feature={feature} channel={CHANNEL} {outcome}"
        )
    assert WORDS not in caplog.text
    assert QUBIT_TOKEN not in caplog.text


async def test_a_failed_send_with_the_switch_off_logs_as_before(
    discord, configure, monkeypatch, caplog
):
    configure(**OFF)
    discord.status = 403
    with caplog.at_level(logging.INFO):
        await _engine_error(discord, monkeypatch)

    assert discord.tokens == {READER}
    assert [r for r in caplog.records if r.name.startswith("smarter_dev")] == []


async def test_a_missing_attach_permission_is_still_explained(
    discord, configure, monkeypatch
):
    """The text-only retry reads hikari's own error type."""
    configure(**SWITCHED)
    monkeypatch.setattr(chat_engine, "bot_channel_mentions", _identity)
    discord.status = 403
    file = hikari.Bytes(b"png", "a.png", "image/png")
    await _engine(discord)._send_message_part("hi", reply_to=None, attachments=[file])

    assert [request.token for request in discord.requests] == [QUBIT, QUBIT]
    content = json.loads(discord.requests[1].body)["content"]
    assert content == "hi" + chat_engine._ATTACH_PERM_NOTE


async def test_the_model_is_told_a_reaction_failed_without_the_token(
    discord, configure
):
    configure(**SWITCHED, qubit_bot_token="line\nbreak")
    deps = SimpleNamespace(bot=discord.bot, channel_id=CHANNEL)
    result = await chat_tools.add_reaction(
        SimpleNamespace(deps=deps), str(MESSAGE), "👍"
    )
    assert result == {
        "ok": False,
        "error": "QubitUnavailable: Qubit has no usable token",
    }


async def test_one_client_serves_every_send_and_closes(discord, configure, monkeypatch):
    configure(**SWITCHED)
    opened, start = [], hikari.impl.RESTApp.start

    async def slow_start(app):
        opened.append(app)
        await asyncio.sleep(0.01)
        await start(app)

    monkeypatch.setattr(hikari.impl.RESTApp, "start", slow_start)
    await asyncio.gather(*(_engine_error(discord, monkeypatch) for _ in range(3)))
    first, app = chat_sender._client, chat_sender._app
    await _reaction(discord, monkeypatch)
    assert chat_sender._client is first
    assert opened == [app]

    await chat_sender.close()
    assert not first.is_alive
    assert app._client_session.closed
    await chat_sender.close()  # nothing left to close


# -- voice messages, which carry the token themselves --------------------------


@pytest.fixture
def voice(monkeypatch):
    spoken, sent = [], []

    def tts(*_args, **_kwargs):
        spoken.append(1)
        return discord_voice.TTSResult(
            pcm=b"\x01\x02" * 1200, usage=discord_voice.TTSUsage(model_name="m")
        )

    async def send(**kwargs):
        sent.append(kwargs["token"])

    monkeypatch.setattr(discord_voice, "generate_tts", tts)
    monkeypatch.setattr(discord_voice, "send_voice_message", send)
    media = AsyncMock()
    media.transcode_wav_to_opus_ogg.return_value = b"OggS"
    service = discord_voice.VoiceService(
        api_client=MagicMock(), settings=Settings(_env_file=None), media_client=media
    )

    async def say():
        await service.synthesize_and_send(
            SimpleNamespace(token=READER_TOKEN), channel_id=CHANNEL, text=WORDS
        )

    return SimpleNamespace(say=say, spoken=spoken, sent=sent)


@pytest.mark.parametrize(
    ("values", "token"),
    [
        (OFF, READER_TOKEN),
        (TESTING_ELSEWHERE, READER_TOKEN),
        (TESTING, QUBIT_TOKEN),
        (SWITCHED, QUBIT_TOKEN),
    ],
)
async def test_voice_messages_follow_the_switch(values, token, voice, configure):
    configure(**values)
    await voice.say()
    assert voice.sent == [token]


async def test_voice_without_a_token_pays_for_no_speech(voice, configure, caplog):
    configure(**SWITCHED, qubit_bot_token="")
    with pytest.raises(chat_sender.QubitUnavailable):
        await voice.say()
    assert voice.spoken == voice.sent == []
    _assert_logged(caplog, "voice", "status=None error=QubitUnavailable")


async def test_a_failed_voice_upload_is_logged(voice, configure, caplog, monkeypatch):
    configure(**SWITCHED)
    monkeypatch.setattr(
        discord_voice, "send_voice_message", AsyncMock(side_effect=RuntimeError(WORDS))
    )
    with pytest.raises(RuntimeError):
        await voice.say()
    _assert_logged(caplog, "voice", "status=None error=RuntimeError")


# -- which file may send how ----------------------------------------------------

# Calls that show something in Discord, whoever's client they are made on.
VISIBLE_CALLS = {
    "add_reaction",
    "create_forum_post",
    "create_message",
    "create_thread",
    "create_message_thread",
    "crosspost_message",
    "discord_request",
    "edit_message",
    "execute_webhook",
    "forward_message",
    "send",
    "trigger_typing",
}
# Everything the bot process still sends as the existing bot. A new line here
# is a decision: chat goes through chat_rest instead.
DIRECT_SENDS = {
    ("agents/mod_tools.py", "_dm_before_ban"): 1,
    ("agents/mod_tools.py", "timeout_user"): 1,
    ("audit_logger.py", "send_audit_log"): 1,
    ("client.py", "add_daily_reward_reaction"): 2,
    ("client.py", "on_message_create"): 1,  # the streak celebration
    ("client.py", "post_user_notifications"): 1,
    ("content_filter.py", "_send_notice"): 1,
    ("jams.py", "_post_message"): 1,
    ("jams.py", "_tell"): 1,
    ("jams.py", "create_team"): 1,
    ("moderation_coordinator/act.py", "dm"): 1,
    ("moderation_coordinator/act.py", "post"): 1,
    ("moderation_port.py", "edit_message"): 1,
    ("moderation_port.py", "send_message"): 1,
    ("plugins/events.py", "handle_breakdown_share_interaction"): 1,
    ("plugins/events.py", "handle_scoreboard_share_interaction"): 1,
    ("plugins/mod_monitor.py", "_handle_moderation"): 1,
    ("plugins/rules.py", "post_rule_citation"): 1,
    ("plugins/squads.py", "_send_squad_join_announcement"): 1,
    ("plugins/timeout.py", "timeout_user"): 2,
    ("plugins/warn.py", "warn_user"): 1,
    ("services/challenge_service.py", "_send_challenge_message"): 1,
    # The token comes from chat_token.
    ("services/discord_voice.py", "send_voice_message"): 2,
    ("services/quests_service.py", "_send_quest_message"): 1,
    ("services/repeating_message_service.py", "_send_message_to_channel"): 1,
    ("services/scheduled_message_service.py", "_send_message_to_channel"): 1,
    ("utils/webhooks.py", "send_webhook_message"): 1,
    ("views/bytes_views.py", "handle_submit"): 1,
    ("views/squad_views.py", "_send_squad_join_announcement"): 1,
}
CHAT_SENDS = {
    ("agents/chat_tools.py", "add_reaction"): ["reaction"],
    ("agents/chat_tools.py", "_post_status"): ["status"],
    ("client.py", "post_agent_responses"): ["forum_reply"],
    ("plugins/mention.py", "_activate_engine"): ["capacity_notice"],
    ("plugins/mention.py", "_maybe_send_opted_out_notice"): ["opted_out_notice"],
    ("plugins/mention.py", "_record_engaged_message"): ["usage_warning"],
    ("plugins/mention.py", "_reject_when_over_limit"): ["limit_notice"],
    ("plugins/mention.py", "on_message_create"): ["stop_ack"],
    ("plugins/proactive.py", "_consume_guild_once"): ["reaction", "image"],
    ("plugins/proactive.py", "dispatch_response"): ["reply"],
    ("services/chat_engine.py", "_post_error"): ["error"],
    ("services/chat_engine.py", "_post_images"): ["image", "image"],
    ("services/chat_engine.py", "_post_notice"): ["notice"],
    ("services/chat_engine.py", "_charge_directed_messages"): ["usage_warning"],
    ("services/chat_engine.py", "_send_latex_image"): ["latex"],
    ("services/chat_engine.py", "_send_message_part"): ["reply", "reply"],
}


def _sends() -> tuple[Counter, dict]:
    direct: Counter = Counter()
    chat: dict = {}
    root = REPO / "smarter_dev" / "bot"
    for path in sorted(root.rglob("*.py")):
        name = path.relative_to(root).as_posix()
        if name == "chat_sender.py":
            continue

        def visit(node, function, name=name):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                function = node.name
            if isinstance(node, ast.Call):
                called = node.func
                attribute = getattr(called, "attr", getattr(called, "id", None))
                if attribute in VISIBLE_CALLS:
                    receiver = getattr(called, "value", None)
                    maker = getattr(receiver, "func", None)
                    if getattr(maker, "id", getattr(maker, "attr", None)) in (
                        "chat_rest",
                        "_sender",
                    ):
                        chat.setdefault((name, function), []).append(
                            receiver.args[-1].value
                        )
                    else:
                        direct[name, function] += 1
            for child in ast.iter_child_nodes(node):
                visit(child, function)

        visit(ast.parse(path.read_text()), None)
    return direct, chat


def test_only_listed_code_sends_as_the_existing_bot():
    direct, _ = _sends()
    assert dict(direct) == DIRECT_SENDS


def test_every_chat_send_names_its_feature():
    _, chat = _sends()
    assert chat == CHAT_SENDS


# -- settings and deployment ----------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"qubit_test_channel_ids": str(CHANNEL)},  # no Qubit id
        {"qubit_user_id": QUBIT_ID, "qubit_test_channel_ids": "general"},
        {"qubit_user_id": QUBIT_ID, "qubit_test_channel_ids": f"{CHANNEL} {MESSAGE}"},
        {"qubit_user_id": QUBIT_ID, "qubit_test_channel_ids": f"{CHANNEL},"},
    ],
)
def test_malformed_test_channels_stop_startup(bad):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **bad)


def test_the_token_is_read_only_from_its_own_name(monkeypatch):
    from smarter_dev.shared.credentials import encode_value

    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("QUBIT_BOT_TOKEN", "plain")
    monkeypatch.delenv("VQ7K2D", raising=False)
    assert Settings(_env_file=None).qubit_bot_token == ""
    monkeypatch.setenv("VQ7K2D", encode_value(QUBIT_TOKEN))
    assert Settings(_env_file=None).qubit_bot_token == QUBIT_TOKEN


@pytest.mark.parametrize(
    ("values", "logged"),
    [
        ({**OFF, "qubit_bot_token": ""}, False),
        ({**RECOGNISED, "qubit_bot_token": ""}, False),
        (SWITCHED, False),
        ({**SWITCHED, "qubit_bot_token": ""}, True),
        ({**TESTING, "qubit_bot_token": ""}, True),
    ],
)
def test_a_missing_token_is_reported_at_startup(values, logged, configure, caplog):
    configure(**values)
    chat_sender.report_missing_token()
    messages = [record.getMessage() for record in caplog.records]
    assert messages == ["Qubit is switched on but has no usable token"] * logged


def test_the_deployment_carries_valid_settings_and_the_token():
    config = yaml.safe_load((REPO / "k8s/configmap.yaml").read_text())["data"]
    names = ("QUBIT_USER_ID", "QUBIT_SWITCHED_AT", "QUBIT_TEST_CHANNEL_IDS")
    # Which channels, and whether the switch is on, change with each step; a
    # value the app refuses to start with must not get as far as a deploy.
    deployed = Settings(
        _env_file=None, **{name.lower(): config[name] for name in names}
    )
    assert deployed.qubit_user_id == QUBIT_ID

    wired = {}
    for path in (REPO / "k8s").glob("*.yaml"):
        for document in yaml.safe_load_all(path.read_text()):
            if not document or document["kind"] != "Deployment":
                continue
            for container in document["spec"]["template"]["spec"]["containers"]:
                for variable in container.get("env", []):
                    if variable["name"] == "VQ7K2D":
                        wired[path.name] = variable["valueFrom"]["secretKeyRef"]
    secret = {"name": "smarter-dev-secrets", "key": "vq7k2d", "optional": True}
    assert wired == {"deploy-bot.yaml": secret, "deploy-worker.yaml": secret}
