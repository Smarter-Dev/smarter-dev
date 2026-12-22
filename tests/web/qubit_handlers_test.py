"""Members' channel handlers post as Qubit; admin handlers do not (#601).

Each test fires the real job with a real script and emitter. Only Discord's side
of the HTTP client is replaced, and it records which bot's token each request
carried.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from smarter_dev.shared import qubit
from smarter_dev.shared.config import Settings
from smarter_dev.web import admin_handlers_jobs
from smarter_dev.web import handler_emitter
from smarter_dev.web import handlers_jobs
from smarter_dev.web.admin_handlers_jobs import AdminHandlerFirePayload
from smarter_dev.web.handlers_jobs import HandlerFirePayload
from tests.web.handlers_jobs_test import _admin_fire
from tests.web.handlers_jobs_test import _FakeSessionCtx
from tests.web.handlers_jobs_test import _fire

QUBIT_ID = "1584947190579732483"
READER, QUBIT = "Bot reader-token", "Bot qubit-token"
CHANNEL, OTHER_CHANNEL, FORUM = "555000000000000001", "555000000000000002", "FORUM"
THREAD, LOCKED, PRIVATE = "THREAD", "LOCKED", "PRIVATE"
WORDS = "words nobody should log"
CUTOFF = "2099-01-01T00:00:00Z"

SENDS = {
    "message": f"await send_message({WORDS!r})",
    "reaction": "await add_reaction('M1', '👍')",
    "thread": "await create_thread('a thread')",
    "message thread": "await create_thread('a thread', 'M1')",
    "forum post": f"await create_post('a post', {WORDS!r}, ['open'])",
}
# What an admin handler can do that a channel handler cannot, plus the sends.
ADMIN_SENDS = {
    "message": f"await send_message({WORDS!r}, {CHANNEL!r})",
    "edit": f"await edit_message('M1', {WORDS!r}, {CHANNEL!r})",
    "rename": f"await rename_channel({CHANNEL!r}, 'new-name')",
}


class Discord:
    """Records requests; answers with ``status`` to writes, 200 to reads."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        target = request.url.path.split("/channels/")[-1]
        if request.method == "GET":
            if target.endswith("/threads/active"):
                return httpx.Response(200, json={"threads": []})
            thread = {"type": 11, "parent_id": CHANNEL, "guild_id": "G1"}
            return httpx.Response(
                200,
                json={
                    THREAD: {**thread, "thread_metadata": {"locked": False}},
                    LOCKED: {**thread, "thread_metadata": {"locked": True}},
                    PRIVATE: {**thread, "type": 12},
                }.get(
                    target,
                    {
                        "type": 15,
                        "guild_id": "G1",
                        "available_tags": [
                            {"id": "1", "name": "open", "moderated": False},
                            {"id": "2", "name": "staff", "moderated": True},
                        ],
                    },
                ),
            )
        if self.status != 200:
            return httpx.Response(self.status, json={"message": WORDS, "code": 0})
        return httpx.Response(200, json={"id": "M9", "channel_id": CHANNEL})

    def tokens(self, *, reads: bool = False) -> list[str]:
        return [
            request.headers["Authorization"]
            for request in self.requests
            if (request.method == "GET") is reads
        ]


@pytest.fixture
def discord(monkeypatch):
    discord = Discord()

    class Emitter(handler_emitter.DiscordEmitter):
        def __init__(self, **kwargs):
            super().__init__(**kwargs, transport=httpx.MockTransport(discord))

    async def yes(*args, **kwargs):
        return True

    monkeypatch.setattr(handler_emitter, "record_guild_event", yes)
    for jobs in (handlers_jobs, admin_handlers_jobs):
        monkeypatch.setattr(jobs, "DiscordEmitter", Emitter)
        monkeypatch.setattr(jobs, "claim_fire_attempt", yes)
        monkeypatch.setattr(jobs, "get_redis_client", lambda: None)
        monkeypatch.setattr(
            jobs, "WindowedLimiter", lambda **kwargs: SimpleNamespace(hit=yes)
        )
    return discord


def switch(monkeypatch, *, token="qubit-token", **values):
    settings = Settings(
        _env_file=None,
        discord_bot_token="reader-token",
        handlers_enabled=True,
        qubit_bot_token=token,
        **({"qubit_user_id": QUBIT_ID, **values} if values else {}),
    )
    for module in (qubit, handlers_jobs, admin_handlers_jobs):
        monkeypatch.setattr(module, "get_settings", lambda: settings)


def _record(monkeypatch, jobs, script, **fields):
    record = SimpleNamespace(
        enabled=True,
        script=script,
        guild_id="G1",
        trigger_type="message",
        settings={},
        memory={},
        **fields,
    )
    monkeypatch.setattr(jobs, "get_db_session_context", lambda: _FakeSessionCtx(record))


async def fire(monkeypatch, script, channel=CHANNEL):
    _record(monkeypatch, handlers_jobs, script, channel_id=channel)
    return await _fire(HandlerFirePayload(handler_id=str(uuid4())))


async def admin_fire(monkeypatch, script):
    _record(monkeypatch, admin_handlers_jobs, script, name="h", channel_ids=[CHANNEL])
    return await _admin_fire(
        AdminHandlerFirePayload(admin_handler_id=str(uuid4()), channel_id=CHANNEL)
    )


def send_failures(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.ERROR
        and record.name == handler_emitter.logger.name
    ]


SWITCH = [
    pytest.param({}, CHANNEL, READER, id="unset"),
    pytest.param({"qubit_test_channel_ids": ""}, CHANNEL, READER, id="off"),
    pytest.param({"qubit_test_channel_ids": CHANNEL}, CHANNEL, QUBIT, id="test"),
    pytest.param(
        {"qubit_test_channel_ids": CHANNEL}, OTHER_CHANNEL, READER, id="not-a-test"
    ),
    pytest.param({"qubit_switched_at": CUTOFF}, CHANNEL, QUBIT, id="on"),
]


@pytest.mark.parametrize("send", SENDS)
@pytest.mark.parametrize(("values", "channel", "sender"), SWITCH)
async def test_the_switch_picks_who_a_channel_handler_posts_as(
    send, values, channel, sender, discord, monkeypatch
):
    switch(monkeypatch, **values)
    result = await fire(monkeypatch, SENDS[send], channel)
    assert result["status"] == "ok"
    assert discord.tokens() == [sender]
    assert set(discord.tokens(reads=True)) <= {READER}


@pytest.mark.parametrize("send", ADMIN_SENDS)
@pytest.mark.parametrize("values", [{}, {"qubit_switched_at": CUTOFF}])
async def test_admin_handlers_stay_on_the_existing_bot(
    send, values, discord, monkeypatch
):
    """Also how an edit of a message from before the switch keeps working: only
    admin handlers can edit, and their messages have the same author as ever."""
    switch(monkeypatch, **values)
    result = await admin_fire(monkeypatch, ADMIN_SENDS[send])
    assert result["status"] == "ok"
    assert discord.tokens() == [READER]


@pytest.mark.parametrize("call", ["edit_message", "rename_channel", "delete_message"])
async def test_a_channel_handler_cannot_edit_or_manage(call, discord, monkeypatch):
    switch(monkeypatch, qubit_switched_at=CUTOFF)
    result = await fire(monkeypatch, f"await {call}('M1', 'x')")
    assert result["status"] != "ok"
    # Only the notice that the handler failed.
    assert [request.url.path.split("/")[-1] for request in discord.requests] == [
        "messages"
    ]


@pytest.mark.parametrize(
    ("thread", "sender"), [(THREAD, QUBIT), (LOCKED, READER), (PRIVATE, READER)]
)
@pytest.mark.parametrize(
    "script",
    ["await send_message('hi', {!r})", "await add_reaction('M1', '👍', {!r})"],
)
async def test_threads_follow_their_channel_unless_moderators_only(
    script, thread, sender, discord, monkeypatch
):
    switch(monkeypatch, qubit_test_channel_ids=CHANNEL)
    result = await fire(monkeypatch, script.format(thread))
    assert result["status"] == "ok"
    assert discord.tokens() == [sender]


async def test_a_moderators_only_tag_is_applied_by_the_existing_bot(
    discord, monkeypatch
):
    switch(monkeypatch, qubit_switched_at=CUTOFF)
    await fire(monkeypatch, "await create_post('a post', 'hi', ['open', 'staff'])")
    assert discord.tokens() == [READER]


@pytest.mark.parametrize("send", SENDS)
@pytest.mark.parametrize("token", ["", "qubit token", "qubit-tökén"])
async def test_without_a_usable_token_nothing_is_sent(
    send, token, discord, monkeypatch, caplog
):
    switch(monkeypatch, token=token, qubit_switched_at=CUTOFF)
    result = await fire(monkeypatch, SENDS[send])
    assert result["status"] != "ok"
    assert discord.tokens() == []
    failures = send_failures(caplog)
    # The send, then the notice that the handler failed.
    assert len(failures) == 2
    assert f"channel={CHANNEL} status=None error=DiscordEmitError" in failures[0]


@pytest.mark.parametrize("send", SENDS)
@pytest.mark.parametrize("status", [401, 403])
async def test_a_refused_send_is_logged_and_not_repeated_as_the_other_bot(
    send, status, discord, monkeypatch, caplog
):
    switch(monkeypatch, qubit_switched_at=CUTOFF)
    discord.status = status
    await fire(monkeypatch, SENDS[send])
    assert set(discord.tokens()) == {QUBIT}
    failures = send_failures(caplog)
    assert len(failures) == len(discord.tokens())
    assert f"channel={CHANNEL} status={status} error=DiscordEmitError" in failures[0]
    assert WORDS not in "".join(failures)
    assert "qubit-token" not in caplog.text


async def test_a_deleted_message_is_no_fault_of_qubits(discord, monkeypatch, caplog):
    switch(monkeypatch, qubit_switched_at=CUTOFF)
    discord.status = 404
    result = await fire(monkeypatch, SENDS["reaction"])
    assert result["status"] == "ok"
    assert discord.tokens() == [QUBIT]
    assert send_failures(caplog) == []


async def test_the_failure_notice_is_qubits_too(discord, monkeypatch):
    switch(monkeypatch, qubit_switched_at=CUTOFF)
    await fire(monkeypatch, "raise ValueError('x')")
    assert discord.tokens() == [QUBIT]
    assert "content" in json.loads(discord.requests[0].content)
