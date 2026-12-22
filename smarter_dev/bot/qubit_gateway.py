"""Qubit's gateway connection, for the buttons on Qubit's messages (#598).

Discord sends a button press to the app that posted the message. Qubit posts
one: "Answer with <fallback> instead" on a spent model budget. So the bot
process keeps a second connection, as Qubit, with no intents: it receives
button presses and no server events. The handler is the existing bot's.

Only the process holding the acting lease (:mod:`smarter_dev.bot.leadership`)
connects, and it disconnects before it hands the lease over. A failure here
costs that button and nothing else: it is logged and tried again, and never
reaches the main bot.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import hikari

from smarter_dev.bot import leadership
from smarter_dev.shared.exception_logging import log_exception

logger = logging.getLogger(__name__)

FALLBACK_BUTTON_PREFIX = "model_budget_fallback:"
# How often to check that this process still acts. Well under the lease's
# safety margin, so a process that loses it is gone before another takes it.
CHECK_SECONDS = 0.5
# Discord allows 1000 connections a day and resets the token past that.
FIRST_RETRY_SECONDS = 5.0
MAX_RETRY_SECONDS = 600.0
# What a shutdown may spend here before it hands over regardless.
CLOSE_SECONDS = 4.0
PRESS_SECONDS = 3.0


def _new_connection(token: str) -> hikari.GatewayBot:
    return hikari.GatewayBot(
        token,
        intents=hikari.Intents.NONE,
        banner=None,
        logs=None,
        cache_settings=hikari.impl.CacheSettings(
            components=hikari.api.CacheComponents.NONE
        ),
    )


class QubitGateway:
    """Keeps Qubit connected while ``coordinator`` says this process acts."""

    def __init__(
        self,
        bot: Any,
        coordinator: leadership.Coordinator,
        token: str,
        *,
        connect: Callable[[str], Any] = _new_connection,
    ) -> None:
        self._bot = bot
        self._coordinator = coordinator
        self._token = token
        self._connect = connect
        self._stopping = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._ending: asyncio.Task[None] | None = None
        self._presses: set[asyncio.Task[None]] = set()

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="qubit gateway")

    async def close(self) -> None:
        """Disconnect, within ``CLOSE_SECONDS``."""
        self._stopping.set()
        if self._task is not None:
            await asyncio.wait({self._task}, timeout=CLOSE_SECONDS)

    @property
    def _wanted(self) -> bool:
        return self._coordinator.acting and not self._stopping.is_set()

    async def _run(self) -> None:
        retry = FIRST_RETRY_SECONDS
        loop = asyncio.get_running_loop()
        while not self._stopping.is_set():
            if not self._wanted:
                await self._pause(CHECK_SECONDS)
                continue
            began = loop.time()
            try:
                await self._stay_connected()
                continue
            except Exception:
                log_exception(logger, "Qubit's gateway connection failed")
            if loop.time() - began > MAX_RETRY_SECONDS:
                retry = FIRST_RETRY_SECONDS
            await self._pause(retry)
            retry = min(retry * 2, MAX_RETRY_SECONDS)

    async def _stay_connected(self) -> None:
        """Connect and stay so until this process must stop; raises when the
        connection fails or closes for good."""
        if self._ending is not None:
            await asyncio.wait({self._ending})
        connection = self._connect(self._token)
        connection.event_manager.subscribe(
            hikari.InteractionCreateEvent, self._on_interaction
        )
        starting = asyncio.create_task(connection.start(check_for_updates=False))
        joining: asyncio.Task[None] | None = None
        try:
            await self._watch(starting)
            if not starting.done():
                return
            starting.result()
            logger.info("Qubit's gateway is connected")
            joining = asyncio.create_task(connection.join())
            await self._watch(joining)
            if joining.done():
                joining.result()
                raise RuntimeError("Qubit's gateway closed and will not reconnect")
        finally:
            if joining is not None:
                joining.cancel()
            self._ending = asyncio.create_task(self._end(connection, starting))
            await asyncio.wait({self._ending}, timeout=CLOSE_SECONDS)

    async def _watch(self, task: asyncio.Task[None]) -> None:
        """Until ``task`` ends or this process should not be connected."""
        stopping = asyncio.create_task(self._stopping.wait())
        try:
            while self._wanted and not task.done():
                await asyncio.wait(
                    {task, stopping},
                    timeout=CHECK_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
        finally:
            stopping.cancel()

    async def _end(self, connection: Any, starting: asyncio.Task[None]) -> None:
        """hikari cannot abandon a handshake (closing mid-way leaves the
        connection running), so let it finish and close it then."""
        try:
            await asyncio.wait({starting})
            if not starting.cancelled():
                starting.exception()  # reported by _stay_connected
            if self._presses:
                await asyncio.wait(set(self._presses), timeout=PRESS_SECONDS)
            if connection.is_alive:
                await connection.close()
        except Exception:
            log_exception(logger, "Closing Qubit's gateway connection failed")

    async def _pause(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stopping.wait(), seconds)
        except TimeoutError:
            pass

    async def _on_interaction(self, event: hikari.InteractionCreateEvent) -> None:
        interaction = event.interaction
        if not self._wanted or not isinstance(interaction, hikari.ComponentInteraction):
            return
        if not interaction.custom_id.startswith(FALLBACK_BUTTON_PREFIX):
            logger.warning("Unhandled component interaction on a Qubit message")
            return
        # Tracked, so shutdown waits for the turn it may start.
        press = leadership.track(asyncio.create_task(self._press(event)))
        self._presses.add(press)
        press.add_done_callback(self._presses.discard)
        await asyncio.shield(press)

    async def _press(self, event: hikari.InteractionCreateEvent) -> None:
        from smarter_dev.bot.plugins.model_override import handle_model_budget_fallback

        try:
            # The reply goes out with the press's own token; the settings and
            # Redis are the main bot's.
            await handle_model_budget_fallback(event, app=self._bot)
        except Exception:
            log_exception(logger, "Qubit's fallback button failed")
            try:
                await event.interaction.create_initial_response(
                    hikari.ResponseType.MESSAGE_CREATE,
                    content="An error occurred while processing your interaction.",
                    flags=hikari.MessageFlag.EPHEMERAL,
                )
            except Exception:
                log_exception(
                    logger, "Could not report the failed press", level=logging.WARNING
                )
