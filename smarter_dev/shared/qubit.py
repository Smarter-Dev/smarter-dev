"""When Qubit, the chat bot's own Discord app, posts instead of the existing
bot (#595). Shared by the bot, which posts chat, and the worker, which runs the
handlers the chat bot writes for members.

The switch picks the sender, never the token: once a channel is Qubit's, a
missing or refused token fails the send. It does not fall back to the existing
bot, which would hide the fault and answer under two names.
"""

from __future__ import annotations

from typing import Any

from smarter_dev.shared.config import get_settings


def posts_as_qubit(channel_id: Any) -> bool:
    """Whether the chat bot posts as Qubit in this channel.

    Everywhere once the cutoff is set, also while it is still ahead: the time
    dates which old messages count as the bot's, not when to start. Before
    that only in the test channels, which are exact ids: a thread is listed by
    its own id, not its parent's.
    """
    settings = get_settings()
    return (
        settings.qubit_switched_at is not None
        or str(channel_id) in settings.qubit_test_channels
    )


def switched_on() -> bool:
    """Whether Qubit posts anywhere at all."""
    settings = get_settings()
    return settings.qubit_switched_at is not None or bool(settings.qubit_test_channels)


def usable_token() -> str | None:
    """Qubit's token, or None when there is none to send with."""
    token = get_settings().qubit_bot_token
    # A request header holds printable ASCII without spaces; anything else is
    # no token of Discord's.
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        return None
    return token
