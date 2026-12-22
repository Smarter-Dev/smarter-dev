"""The chat bot's two Discord identities (#596).

The existing bot reads Discord. Qubit, a second app, takes over its chat
messages at a moment called the cutoff. Two different questions follow:

- "Is this me?" (own history, own reactions, loop prevention): either id.
- "Is this addressed to me?" (routing and consent): a mention a member typed
  counts for either bot, whenever it is sent. A reply counts when it answers
  Qubit, or something the existing bot wrote before the cutoff. A reply to what
  the existing bot writes later (a moderation notice, bytes, quests) does not:
  it would hand that message to the AI. Discord also lists the author of the
  message replied to as mentioned when the reply pings, so after the cutoff a
  mention of the existing bot must be in the text as well.

Times come from the ids themselves (a Discord id holds its creation time), so
no lookup is needed. An author or time nobody can tell means not addressed.

With no Qubit id and no cutoff every answer is what one bot id alone gives.
smarter-dev and proactive-agent each hold a copy of this module and of the test
cases in ``tests/fixtures/qubit_identity_cases.json``; change both together.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

QUBIT_NAME = "Qubit"
_DISCORD_EPOCH = dt.datetime(2015, 1, 1, tzinfo=dt.UTC)
_CODE = re.compile(r"(`+)(?!`).+?(?<!`)\1(?!`)", re.DOTALL)


def snowflake_time(snowflake: Any) -> dt.datetime | None:
    """When Discord made this id; None for anything that is not an id."""
    try:
        value = int(snowflake)
    except (TypeError, ValueError):
        return None
    if not 0 < value < 1 << 64:
        return None
    return _DISCORD_EPOCH + dt.timedelta(milliseconds=value >> 22)


def _typed_mention(user_id: str, text: str | None) -> bool:
    """Whether the text itself mentions this user. An id shown as code or
    escaped is no mention on Discord, so it is none here."""
    prose = _CODE.sub(" ", text or "")
    return re.search(rf"(?<!\\)<@!?{user_id}>", prose) is not None


@dataclass(frozen=True)
class PromptIdentity:
    """How a prompt names the bot; ``note`` and ``watcher_note`` tell the bot
    and a model judging it about the other account, and are empty when there
    is none."""

    name: str
    user_id: str
    note: str = ""
    watcher_note: str = ""
    other_name: str | None = None
    other_user_id: str | None = None


@dataclass(frozen=True)
class BotIdentities:
    """The existing bot's id (None until Discord has sent it), Qubit's id and
    the cutoff (None until each is configured)."""

    reader_id: str | None
    qubit_id: str | None = None
    switched_at: dt.datetime | None = None

    def is_me(self, user_id: Any) -> bool:
        """Whether this user is the bot under either identity."""
        return user_id is not None and str(user_id) in self._ids()

    def mention_counts(
        self, mentioned_ids: Iterable[Any], message_id: Any, text: str | None
    ) -> bool:
        """Whether a message with this text, whose mentions Discord lists as
        ``mentioned_ids``, addresses the bot by mentioning it."""
        mentioned = {str(user_id) for user_id in mentioned_ids}
        if self.qubit_id and self.qubit_id in mentioned:
            return True
        return (
            bool(self.reader_id)
            and self.reader_id in mentioned
            and (
                self._before_cutoff(message_id) or _typed_mention(self.reader_id, text)
            )
        )

    def reply_counts(self, author_id: Any, replied_to_id: Any) -> bool:
        """Whether a reply to this author's message addresses the bot."""
        if author_id is None:
            return False
        if self.qubit_id and str(author_id) == self.qubit_id:
            return True
        return (
            bool(self.reader_id)
            and str(author_id) == self.reader_id
            and self._before_cutoff(replied_to_id)
        )

    def for_prompt(self, reader_name: str) -> PromptIdentity:
        """Who the prompt says the bot is: Qubit once a cutoff is set."""
        reader_id = self.reader_id or ""
        if not self.qubit_id:
            return PromptIdentity(reader_name, reader_id)
        if self.switched_at is None:
            return PromptIdentity(
                name=reader_name,
                user_id=reader_id,
                note=(
                    f" You also post as {QUBIT_NAME}, user id {self.qubit_id}: "
                    f"`<@{self.qubit_id}>` addresses YOU too, and its messages "
                    f"are your own."
                ),
                watcher_note=(
                    f" The bot also posts as {QUBIT_NAME}, user id "
                    f"{self.qubit_id}: `<@{self.qubit_id}>` is a mention of the "
                    f"bot too, and its messages are the bot's own."
                ),
                other_name=QUBIT_NAME,
                other_user_id=self.qubit_id,
            )
        if not reader_id:
            return PromptIdentity(QUBIT_NAME, self.qubit_id)
        since = f"{self.switched_at.astimezone(dt.UTC):%Y-%m-%d %H:%M} UTC"
        return PromptIdentity(
            name=QUBIT_NAME,
            user_id=self.qubit_id,
            note=(
                f" Before {since} you chatted as {reader_name}, user id "
                f"{reader_id}: its chat messages from before then are your own, "
                f"and a reply to one of them is a reply to you. Since then it "
                f"only runs the server (moderation, notices), and a reply to "
                f"what it posts now is not for you. `<@{reader_id}>` still "
                f"addresses YOU, and you answer as {QUBIT_NAME}."
            ),
            watcher_note=(
                f" Before {since} the bot chatted as {reader_name}, user id "
                f"{reader_id}: its chat messages from before then are the bot's "
                f"own, and a reply to one of them is a reply to the bot. Since "
                f"then it only runs the server (moderation, notices), and a "
                f"reply to what it posts now is not for the bot. "
                f"`<@{reader_id}>` is still a mention of the bot."
            ),
            other_name=reader_name,
            other_user_id=reader_id,
        )

    def _ids(self) -> set[str]:
        return {user_id for user_id in (self.reader_id, self.qubit_id) if user_id}

    def _before_cutoff(self, message_id: Any) -> bool:
        if self.switched_at is None:
            return True
        sent_at = snowflake_time(message_id)
        return sent_at is not None and sent_at < self.switched_at
