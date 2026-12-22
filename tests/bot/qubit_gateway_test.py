"""Qubit's own gateway connection, for its fallback button (#598)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch

import hikari
import pytest

from smarter_dev.bot import client
from smarter_dev.bot import leadership
from smarter_dev.bot import qubit_gateway
from smarter_dev.bot.plugins import model_override
from smarter_dev.bot.qubit_gateway import QubitGateway
from smarter_dev.shared import qubit

TOKEN = "qubit-token"


class Connection:
    """A hikari gateway: ``start`` ends connected, ``join`` when it dies."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.is_alive = False
        self.died = asyncio.Event()
        self.event_manager = SimpleNamespace(subscribe=self._subscribe)

    def _subscribe(self, event_type, listener) -> None:
        assert event_type is hikari.InteractionCreateEvent
        self.press = listener

    async def start(self, *, check_for_updates: bool) -> None:
        assert check_for_updates is False
        self.is_alive = True
        await self.world.handshake.wait()
        if self.world.refuse:
            raise self.world.refuse
        self.world.opened()

    async def join(self) -> None:
        await self.died.wait()

    async def close(self) -> None:
        assert self.is_alive
        self.is_alive = False
        self.world.closed += 1


class World:
    """What the gateway sees: the lease, and the connections it made."""

    def __init__(self) -> None:
        self.acting = True
        self.refuse: Exception | None = None
        self.handshake = asyncio.Event()
        self.handshake.set()
        self.connections: list[Connection] = []
        self.up = 0
        self.closed = 0
        self.overlapped = False

    def connect(self, token: str) -> Connection:
        assert token == TOKEN
        self.overlapped |= any(c.is_alive for c in self.connections)
        self.connections.append(Connection(self))
        return self.connections[-1]

    def opened(self) -> None:
        self.up += 1


async def _until(condition) -> None:
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.002)


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(qubit_gateway, "CHECK_SECONDS", 0.01)
    monkeypatch.setattr(qubit_gateway, "FIRST_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(qubit_gateway, "CLOSE_SECONDS", 0.2)
    return World()


@pytest.fixture
async def gateway(world):
    bot = SimpleNamespace(d={})
    gateway = QubitGateway(bot, world, TOKEN, connect=world.connect)
    yield gateway
    world.handshake.set()
    await gateway.close()


def test_the_real_connection_asks_for_no_events():
    connection = qubit_gateway._new_connection(TOKEN)
    assert connection.intents == hikari.Intents.NONE


async def test_connects_only_while_acting(world, gateway):
    world.acting = False
    gateway.start()
    await asyncio.sleep(0.05)
    assert world.connections == []

    world.acting = True
    await _until(lambda: world.up == 1)
    world.acting = False
    await _until(lambda: world.closed == 1)
    world.acting = True
    await _until(lambda: world.up == 2)
    assert len(world.connections) == 2


async def test_close_disconnects_and_stays_so(world, gateway):
    gateway.start()
    await _until(lambda: world.up == 1)
    await gateway.close()
    assert world.closed == 1
    await asyncio.sleep(0.05)
    assert len(world.connections) == 1


async def test_close_before_start_is_harmless(gateway):
    await gateway.close()


async def test_a_handshake_cut_short_is_closed_when_it_ends(world, gateway):
    """Never two connections, even when the lease comes back meanwhile."""
    world.handshake.clear()
    gateway.start()
    await _until(lambda: world.connections)
    world.acting = False
    await asyncio.sleep(0.3)
    world.acting = True
    await asyncio.sleep(0.05)
    assert len(world.connections) == 1
    world.handshake.set()
    await _until(lambda: world.closed == 1 and world.up == 2)
    assert not world.overlapped


async def test_close_does_not_wait_for_a_stuck_handshake(world, gateway):
    world.handshake.clear()
    gateway.start()
    await _until(lambda: world.connections)
    async with asyncio.timeout(1):
        await gateway.close()


@pytest.mark.parametrize("cause", ["refused", "died"])
async def test_a_failure_is_logged_and_retried(world, gateway, cause, caplog):
    if cause == "refused":
        world.refuse = RuntimeError("secret words")
        gateway.start()
        await _until(lambda: world.closed == 2)
        world.refuse = None
    else:
        gateway.start()
        await _until(lambda: world.up == 1)
        world.connections[0].died.set()
    recovered = 1 if cause == "refused" else 2
    await _until(lambda: world.up == recovered)

    failures = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert failures
    assert "Qubit's gateway connection failed" in failures[0].getMessage()
    assert "secret words" not in caplog.text


async def test_retries_slow_down(world, gateway, monkeypatch):
    """1000 connections in a day would reset the token."""
    waits = []

    async def pause(seconds):
        waits.append(seconds)
        if len(waits) == 9:
            gateway._stopping.set()

    monkeypatch.setattr(qubit_gateway, "FIRST_RETRY_SECONDS", 5.0)
    monkeypatch.setattr(gateway, "_pause", pause)
    world.refuse = RuntimeError()
    await gateway._run()
    assert waits == [5, 10, 20, 40, 80, 160, 320, 600, 600]


# -- the button -----------------------------------------------------------------


def _press(custom_id: str | None = None):
    epoch = int(datetime.now(UTC).timestamp()) + 3600
    interaction = Mock(spec=hikari.ComponentInteraction)
    interaction.custom_id = custom_id or f"model_budget_fallback:{epoch}"
    interaction.guild_id, interaction.channel_id = 456, 123
    interaction.create_initial_response = AsyncMock()
    # Qubit's app has no services: ``d`` is not the main bot's.
    return SimpleNamespace(interaction=interaction, app=SimpleNamespace())


@pytest.fixture
async def connected(world, gateway):
    gateway.start()
    await _until(lambda: world.up == 1)
    return world.connections[0]


async def test_the_button_uses_the_main_bots_services(gateway, connected):
    service, redis = AsyncMock(), AsyncMock()
    service.get_override.return_value = SimpleNamespace(fallback_model_key="x")
    gateway._bot.d = {"model_override_service": service, "chat_memory_redis": redis}
    engine = Mock(active=True)
    registry = AsyncMock()
    registry.get.return_value = engine
    event = _press()
    with patch.object(model_override, "get_chat_engine_registry", lambda: registry):
        await connected.press(event)

    assert redis.set.await_count == 2
    engine.fire_now.assert_called_once()
    (kind,), _ = event.interaction.create_initial_response.await_args
    assert kind == hikari.ResponseType.MESSAGE_UPDATE


async def test_a_press_is_ignored_once_not_acting(world, gateway, connected):
    handled = AsyncMock()
    with patch.object(model_override, "handle_model_budget_fallback", handled):
        world.acting = False
        await connected.press(_press())
        world.acting = True
        gateway._stopping.set()
        await connected.press(_press())
    handled.assert_not_awaited()


async def test_only_the_fallback_button_is_answered(connected):
    handled = AsyncMock()
    with patch.object(model_override, "handle_model_budget_fallback", handled):
        await connected.press(_press("squad_confirm"))
        await connected.press(SimpleNamespace(interaction=Mock()))
    handled.assert_not_awaited()


async def test_a_failed_press_is_answered_and_logged(connected, caplog):
    handled = AsyncMock(side_effect=RuntimeError("secret words"))
    event = _press()
    with patch.object(model_override, "handle_model_budget_fallback", handled):
        await connected.press(event)
    _, answer = event.interaction.create_initial_response.await_args
    assert answer["flags"] == hikari.MessageFlag.EPHEMERAL
    assert "fallback button failed" in caplog.text
    assert "secret words" not in caplog.text


async def test_shutdown_lets_a_press_finish_first(world, gateway, connected):
    going, finish, order = asyncio.Event(), asyncio.Event(), []

    async def slow(_event, app):
        going.set()
        await finish.wait()
        order.append(f"answered, closed={world.closed}")

    with patch.object(model_override, "handle_model_budget_fallback", slow):
        press = asyncio.create_task(connected.press(_press()))
        await asyncio.wait_for(going.wait(), 3)
        assert leadership.tracked()
        closing = asyncio.create_task(gateway.close())
        await asyncio.sleep(0.03)
        finish.set()
        await asyncio.gather(press, closing)
    assert order == ["answered, closed=0"]
    assert world.closed == 1


# -- the bot process -------------------------------------------------------------


@pytest.mark.parametrize(
    ("on", "token", "made"),
    [(False, TOKEN, False), (True, "", False), (True, TOKEN, True)],
)
async def test_made_only_when_switched_on_with_a_token(on, token, made, monkeypatch):
    settings = SimpleNamespace(
        qubit_switched_at=datetime.now(UTC) if on else None,
        qubit_test_channels=frozenset(),
        qubit_bot_token=token,
    )
    monkeypatch.setattr(qubit, "get_settings", lambda: settings)
    gateway = client.create_qubit_gateway(Mock(), Mock())
    assert isinstance(gateway, QubitGateway) is made


async def test_the_bot_leaves_qubits_connection_before_it_hands_over(monkeypatch):
    from tests.bot.shutdown_signals_test import FakeBot
    from tests.bot.shutdown_signals_test import _patch_run_bot
    from tests.bot.shutdown_signals_test import _remove_handlers
    from tests.bot.shutdown_signals_test import _sigterm_after

    bot = FakeBot(start_blocks=False)
    _patch_run_bot(monkeypatch, bot)

    async def close() -> None:
        bot.calls.append("qubit close")

    fake = SimpleNamespace(start=lambda: bot.calls.append("qubit start"), close=close)
    monkeypatch.setattr(client, "create_qubit_gateway", lambda *_a: fake)
    killer = asyncio.create_task(_sigterm_after(0.2))
    try:
        await asyncio.wait_for(asyncio.create_task(client.run_bot()), timeout=3)
    finally:
        await killer
        await _remove_handlers()
    assert bot.calls == [
        "qubit start",
        "contend",
        "qubit close",
        "stop_acting",
        "drain",
        "close",
    ]
