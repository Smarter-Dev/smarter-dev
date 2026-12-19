"""The opt-out gate for web code that keeps Discord-sourced content (#100).

The opt-out covers Discord, where the bot pulls a member's messages in by
itself; it does not cover the website (web chat, site conversations, what a
signed-in person does themselves). Web code still writes and summarises
Discord-sourced content: memory notes from the ``remember`` tool, the nightly
dream, proactive history, handler memories from Discord dispatch. Those
writers ask this gate before persisting anything about or from a person.

The gate reads the block list from the database, so it is never stale, and
answers exactly as the bot's :class:`BlockedUsersCache` does, opt-in cutoffs
and "replies and mentions only" included. Opting out deletes nothing already
held.

Two kinds of check. Hiding a person (their id and name in other text) follows
a full opt-out or deletion only. Hiding messages also covers "replies and
mentions only": a writer with no evidence that a message was addressed to the
bot asks :meth:`OptOutGate.refuses`, which refuses such a member too.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from smarter_dev.bot.privacy.blocked_users import BlockedUsersCache
from smarter_dev.bot.privacy.blocked_users import redact_blocked_mentions
from smarter_dev.shared.member_tags import referenced_members
from smarter_dev.shared.privacy_purge import BLOCKED_PLACEHOLDER
from smarter_dev.web.chat_bot_purge import REPLY_MENTION_VISIBILITY_VERSION
from smarter_dev.web.chat_bot_purge import read_blocked_users

__all__ = ["BLOCKED_PLACEHOLDER", "OptOutGate", "load_gate"]


class OptOutGate:
    """One read of the block list, to check a batch of writes against."""

    def __init__(self, blocked: BlockedUsersCache) -> None:
        self._blocked = blocked

    def is_blocked(
        self, user_id: Any, message_id: Any = None, *, directed: bool = False
    ) -> bool:
        """Whether this person's message (or messages) must not be kept;
        ``directed`` is evidence it was addressed to the bot."""
        return self._blocked.is_blocked(user_id, message_id, directed=directed)

    def is_opted_out(self, user_id: Any) -> bool:
        """Whether this person is hidden as a person (opted out or deleted)."""
        return self._blocked.is_opted_out(user_id)

    def refuses(self, *user_ids: Any) -> bool:
        """True when a write about or from any of ``user_ids`` must not
        happen. With no message to check, a member on "replies and mentions
        only" is refused too. ``None`` or empty ids are ignored."""
        return any(u not in (None, "") and self._blocked.is_blocked(u) for u in user_ids)

    def redact(self, text: str) -> str:
        """``text`` with every blocked person's id or mention replaced."""
        return redact_blocked_mentions(text, self._blocked)

    def carries_blocked_id(self, text: str) -> bool:
        return self.redact(text) != text

    def carries_blocked_member(
        self, text: str, blocked_names: frozenset[str] = frozenset()
    ) -> bool:
        """:meth:`carries_blocked_id`, or a tag with no id, ``<:name>`` (#104),
        whose name is one of ``blocked_names`` (casefolded). The list holds
        ids only, so the names come from the caller (see
        :func:`~smarter_dev.web.chat_agent_public.blocked_member_names`)."""
        if self.carries_blocked_id(text):
            return True
        return bool(blocked_names) and any(
            ref.user_id is None and (ref.username or "").casefold() in blocked_names
            for ref in referenced_members(text)
        )

    def blocked_names_in(self, *texts: str) -> set[str]:
        """The names ``texts`` give, in a tag or the old form, to someone on
        the list, casefolded."""
        return {
            ref.username.casefold()
            for ref in referenced_members(*texts)
            if ref.user_id and ref.username and self.is_opted_out(ref.user_id)
        }

    def scrub(self, value: Any) -> Any:
        """A JSON value with blocked ids redacted in every string and number,
        and every mapping entry whose key carries a blocked id left out."""
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, int) and not isinstance(value, bool):
            # A snowflake kept as a number; replaced by the same text a
            # string id gets.
            redacted = self.redact(str(value))
            return value if redacted == str(value) else redacted
        if isinstance(value, list):
            return [self.scrub(item) for item in value]
        if isinstance(value, dict):
            return {
                key: self.scrub(item)
                for key, item in value.items()
                if not self.carries_blocked_id(str(key))
            }
        return value

    def scrub_memory(self, new: dict, previous: dict | None) -> dict:
        """What a handler's memory may be saved as (#100).

        Nothing new about someone on the list is written: a top-level key
        that carries their id keeps its stored value (or stays absent), and
        everything else goes through :meth:`scrub`, so their id does not
        survive elsewhere in what the script saves.
        """
        previous = previous or {}
        out: dict = {}
        for key, value in new.items():
            if self.carries_blocked_id(str(key)):
                if key in previous:
                    out[key] = previous[key]
                continue
            out[key] = self.scrub(value)
        return out

    @property
    def revision(self) -> int | None:
        return self._blocked.revision


async def load_gate(session: AsyncSession) -> OptOutGate:
    """The gate over the block list as it is in the database now."""
    listing = await read_blocked_users(
        session, visibility_version=REPLY_MENTION_VISIBILITY_VERSION
    )
    cache = BlockedUsersCache()
    cache.load(
        listing.revision,
        listing.user_ids,
        listing.read_from,
        directed_only_user_ids=listing.directed_only_user_ids,
        all_from=listing.all_from,
    )
    return OptOutGate(cache)
