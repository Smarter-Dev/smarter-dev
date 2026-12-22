"""Who the chat bot posts as: the existing bot, or Qubit (#598).

Everything members see from the chat bot (replies, images, voice messages,
status lines, reactions, notices, errors) is sent through ``chat_rest`` or, for
voice messages, with ``chat_token``. Reads stay on the bot's own ``rest``, and
so do moderation, bytes, squads and the other server features;
``tests/bot/qubit_sender_test.py`` lists which code may do which.

Which channels are Qubit's is ``smarter_dev.shared.qubit``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import hikari

from smarter_dev.shared.qubit import posts_as_qubit
from smarter_dev.shared.qubit import switched_on
from smarter_dev.shared.qubit import usable_token

logger = logging.getLogger(__name__)

# One HTTP client for the process, opened by the first send. It does not need
# Qubit's gateway connection, which only the acting process holds.
_app: hikari.RESTApp | None = None
_client: hikari.api.RESTClient | None = None
_opening = asyncio.Lock()


class QubitUnavailable(hikari.HTTPError):
    """Qubit is switched on but this process has no usable token for it.

    A hikari error, so callers handle it like any refused send.
    """


def qubit_token() -> str:
    """Qubit's token; raises ``QubitUnavailable`` when there is no usable one."""
    token = usable_token()
    if token is None:
        raise QubitUnavailable("Qubit has no usable token")
    return token


def chat_rest(bot: Any, channel_id: Any, feature: str) -> Any:
    """The client that posts chat in this channel: ``bot.rest`` itself, or
    Qubit. ``feature`` names the send in the log when Qubit's fails."""
    if not posts_as_qubit(channel_id):
        return bot.rest
    return _QubitRest(channel_id, feature)


def chat_token(bot_token: str, channel_id: Any, feature: str) -> str:
    """The token for a send that does not go through hikari's client."""
    if not posts_as_qubit(channel_id):
        return bot_token
    with failures_logged(channel_id, feature):
        return qubit_token()


@contextmanager
def failures_logged(channel_id: Any, feature: str) -> Iterator[None]:
    """Log a failed Qubit send at ERROR, then let the caller handle it.

    Callers treat many of these sends as optional and log their failure at
    DEBUG or not at all. Never the message text or the error's own words.
    """
    try:
        yield
    except Exception as error:
        if posts_as_qubit(channel_id):
            status = getattr(error, "status", None)
            logger.error(
                "Qubit send failed feature=%s channel=%s status=%s error=%s",
                feature,
                channel_id,
                int(status) if status is not None else None,
                type(error).__name__,
            )
        raise


class _QubitRest:
    """The two calls the chat bot sends with, made as Qubit."""

    def __init__(self, channel_id: Any, feature: str) -> None:
        self._channel_id = channel_id
        self._feature = feature

    async def create_message(self, *args: Any, **kwargs: Any) -> Any:
        return await self._send(lambda rest: rest.create_message(*args, **kwargs))

    async def add_reaction(self, *args: Any, **kwargs: Any) -> Any:
        return await self._send(lambda rest: rest.add_reaction(*args, **kwargs))

    async def _send(self, call: Callable[[Any], Awaitable[Any]]) -> Any:
        with failures_logged(self._channel_id, self._feature):
            return await call(await _qubit_client())


async def _qubit_client() -> hikari.api.RESTClient:
    global _app, _client
    token = qubit_token()
    async with _opening:  # two first sends must not open two clients
        if _client is None:
            app = hikari.RESTApp()
            await app.start()
            _app, _client = app, app.acquire(token, hikari.TokenType.BOT)
            _client.start()
        return _client


async def close() -> None:
    """Close Qubit's HTTP client, if a send opened it."""
    global _app, _client
    app, client, _app, _client = _app, _client, None, None
    if client is not None:
        await client.close()
    if app is not None:
        await app.close()


def report_missing_token() -> None:
    """Say at startup, not only at the first lost reply, that Qubit is
    switched on without a token."""
    if not switched_on():
        return
    try:
        qubit_token()
    except QubitUnavailable:
        logger.error("Qubit is switched on but has no usable token")
