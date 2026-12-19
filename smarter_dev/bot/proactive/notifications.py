"""The proactive bot's notification model.

Everything the agent learns about arrives as a typed notification: watcher
summaries (with the relevant message ids and user metadata), @mentions and
replies to the bot (verbatim), monitoring-mode changes, watch-instruction
expiries, and restart recoveries. Deterministic engagement (mention/reply)
and wake-worthy watcher summaries wake the agent; mode changes, expiries and
recoveries queue and ride along with the next wake's brief. Watcher
summaries that don't wake are deliberately discarded.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime

from smarter_dev.bot.privacy.blocked_users import first_snowflake
from smarter_dev.bot.proactive.message_privacy import LedgeredText
from smarter_dev.bot.proactive.message_privacy import MessageFacts
from smarter_dev.bot.proactive.message_privacy import TextSegment
from smarter_dev.bot.proactive.message_privacy import ledger_matches
from smarter_dev.bot.proactive.timestamps import as_utc
from smarter_dev.bot.proactive.timestamps import utc_timestamp
from smarter_dev.bot.proactive.transcript import with_attachments
from smarter_dev.bot.proactive.types import ChannelMessage

NOTIFICATION_QUEUE_LIMIT = 20


@dataclass(frozen=True)
class Notification:
    kind: str
    created_at: datetime
    body: str
    channel_id: str = ""
    channel_name: str = ""
    message_ids: tuple[str, ...] = ()
    # Whether this notification wakes the agent by itself; non-waking ones
    # queue until something else wakes it.
    wakes: bool = False
    # Which Discord messages each line of ``body`` was written from
    # (message_privacy), so every read checks them against the list. None
    # when nobody recorded it: the body is then withheld as soon as any
    # member has a rule.
    ledger: tuple[TextSegment, ...] | None = None

    def ledgered_body(self) -> LedgeredText:
        """The body and its ledger; unverified when the ledger is missing
        or does not describe the body."""
        if self.ledger is None or not ledger_matches(self.body, self.ledger):
            return LedgeredText.unverified(self.body)
        return LedgeredText(text=self.body, segments=self.ledger)


def _written_from(body: str, *messages: ChannelMessage | None) -> tuple[TextSegment, ...]:
    """One segment for a body written from ``messages``."""
    facts = tuple(
        message_facts
        for message in messages
        if message is not None
        for message_facts in message.privacy_facts()
    )
    return LedgeredText.from_parts([(body, facts)]).segments


def _plain(body: str) -> tuple[TextSegment, ...]:
    """The ledger of a body written from no member's message."""
    return LedgeredText.plain(body).segments


def _user_metadata(message: ChannelMessage) -> str:
    bot_marker = ", bot" if message.is_bot else ""
    roles = (
        f", roles: {', '.join(message.roles)}" if message.roles else ""
    )
    return (
        f"{message.author_display} (username {message.author_name}, "
        f"id {message.author_id}{bot_marker}{roles})"
    )


def mention_notification(
    message: ChannelMessage,
    channel_id: str = "",
    channel_name: str = "",
) -> Notification:
    body = (
        f"You were @mentioned by {_user_metadata(message)} in message "
        f"id={message.id} (sent_at={utc_timestamp(message.timestamp)}):\n"
        f"> {with_attachments(message.to_record())}"
    )
    return Notification(
        kind="mention",
        created_at=message.timestamp,
        body=body,
        channel_id=channel_id,
        channel_name=channel_name,
        message_ids=(message.id,),
        wakes=True,
        ledger=_written_from(body, message),
    )


def reply_notification(
    message: ChannelMessage,
    replied_to: ChannelMessage | None,
    channel_id: str = "",
    channel_name: str = "",
) -> Notification:
    if replied_to is None:
        replied_line = "one of your messages"
    elif replied_to.replies_to_blocked or replied_to.blocked:
        # The bot's message answered a blocked member: no preview of it.
        replied_line = (
            f"your message id={replied_to.id} "
            f"(sent_at={utc_timestamp(replied_to.timestamp)})"
        )
    else:
        replied_line = (
            f'your message id={replied_to.id} '
            f'(sent_at={utc_timestamp(replied_to.timestamp)}, '
            f'"{replied_to.content[:120]}")'
        )
    body = (
        f"{_user_metadata(message)} replied to {replied_line} with "
        f"message id={message.id} (sent_at={utc_timestamp(message.timestamp)}):\n"
        f"> {with_attachments(message.to_record())}"
    )
    return Notification(
        kind="reply_to_bot",
        created_at=message.timestamp,
        body=body,
        channel_id=channel_id,
        channel_name=channel_name,
        message_ids=(message.id,),
        wakes=True,
        ledger=_written_from(body, message, replied_to),
    )


def new_post_notification(
    message: ChannelMessage,
    channel_id: str = "",
    channel_name: str = "",
) -> Notification:
    """A new forum post's opening message, verbatim, from a forum set to
    send new posts straight to the agent (#297). It wakes the agent as a
    mention does; the watcher never saw it.

    Its kind is the watcher's: the worker's wire contract has no other kind
    for a wake that stands in for the watcher's decision. Its one source is
    the opening message.
    """
    body = (
        "New forum post, sent straight to you: this forum skips the "
        f"watcher for new posts. {_user_metadata(message)} opened it with "
        f"message id={message.id} (sent_at={utc_timestamp(message.timestamp)}):\n"
        f"> {with_attachments(message.to_record())}"
    )
    return Notification(
        kind="watcher_summary",
        created_at=message.timestamp,
        body=body,
        channel_id=channel_id,
        channel_name=channel_name,
        message_ids=(message.id,),
        wakes=True,
        ledger=_written_from(body, message),
    )


def _summary_ledger(
    body: str, sources: tuple[MessageFacts, ...] | None
) -> tuple[TextSegment, ...] | None:
    """A summary's ledger: one segment holding every message the model
    read to write it; None when those were not recorded."""
    if sources is None:
        return None
    return LedgeredText.from_parts([(body, sources)]).segments


def watcher_summary_notification(
    *,
    summary: str,
    message_ids: list[str],
    wake: bool,
    created_at: datetime,
    channel_id: str = "",
    channel_name: str = "",
    sources: tuple[MessageFacts, ...] | None = None,
) -> Notification:
    """``sources``: every message the watcher read to write ``summary``."""
    id_list = ", ".join(message_ids) if message_ids else "none flagged"
    body = f"Watcher summary: {summary} (relevant message ids: {id_list})"
    return Notification(
        kind="watcher_summary",
        created_at=created_at,
        body=body,
        channel_id=channel_id,
        channel_name=channel_name,
        message_ids=tuple(message_ids),
        wakes=wake,
        ledger=_summary_ledger(body, sources),
    )


def new_messages_notification(
    *,
    summary: str,
    message_ids: list[str],
    created_at: datetime,
    channel_id: str = "",
    channel_name: str = "",
    sources: tuple[MessageFacts, ...] | None = None,
) -> Notification:
    """Mid-run batch: messages that arrived while the agent was working,
    grouped and summarized by the watcher model. Mentions never take this
    path — they queue individually and verbatim. ``sources``: every message
    the summary was written from."""
    body = (
        f"{len(message_ids)} new messages arrived while you were "
        f"working: {summary}"
    )
    return Notification(
        kind="new_messages",
        created_at=created_at,
        body=body,
        channel_id=channel_id,
        channel_name=channel_name,
        message_ids=tuple(message_ids),
        ledger=_summary_ledger(body, sources),
    )


def mode_change_notification(
    *,
    mode: str,
    cause: str,
    until: datetime | None,
    created_at: datetime,
    channel_id: str = "",
    channel_name: str = "",
) -> Notification:
    until_text = f" until {utc_timestamp(until)}" if until else ""
    body = f"Monitoring mode changed to {mode}{until_text} — {cause}."
    return Notification(
        kind="mode_change",
        created_at=created_at,
        body=body,
        channel_id=channel_id,
        channel_name=channel_name,
        ledger=_plain(body),
    )


def instruction_expired_notification(
    *,
    instruction_id: str,
    text: str,
    created_at: datetime,
    channel_id: str = "",
    channel_name: str = "",
) -> Notification:
    """``text`` is the agent's own watch instruction."""
    body = f'Watch instruction {instruction_id} expired: "{text}"'
    return Notification(
        kind="instruction_expired",
        created_at=created_at,
        body=body,
        channel_id=channel_id,
        channel_name=channel_name,
        ledger=_plain(body),
    )


def recovery_notification(
    *,
    missed: list[ChannelMessage],
    created_at: datetime,
    channel_id: str = "",
    channel_name: str = "",
) -> Notification:
    """The messages a channel received while the bot was down, verbatim.

    ``missed`` comes through the same blocked-users conversion as live
    messages, so an opted-out member is already absent or redacted. Each
    message is its own segment, so a later read hides only the ones the
    list then hides.
    """
    count = len(missed)
    noun = "message" if count == 1 else "messages"
    ledgered = LedgeredText.plain(
        f"The bot restarted; {count} {noun} arrived while it was down:"
    )
    for message in missed:
        line = (
            f"- {_user_metadata(message)} sent message id={message.id} "
            f"(sent_at={utc_timestamp(message.timestamp)}):\n"
            f"  > {with_attachments(message.to_record())}"
        )
        ledgered = ledgered + LedgeredText.from_parts([(line, message.privacy_facts())])
    return Notification(
        kind="recovery",
        created_at=created_at,
        body=ledgered.text,
        channel_id=channel_id,
        channel_name=channel_name,
        message_ids=tuple(message.id for message in missed),
        ledger=ledgered.segments,
    )


def reaction_notification(
    *,
    reactor_name: str,
    reactor_id: str,
    emoji: str,
    message_id: str,
    message_preview: str,
    created_at: datetime,
    channel_id: str = "",
    channel_name: str = "",
) -> Notification:
    """A member reacted to one of the bot's messages.

    Low signal by design: it queues like a plain message and rides along
    with whatever wakes the agent next, never waking it by itself. It reads
    by its reactor's rules, dated by when it was made: a reaction is never
    a message addressed to the bot.
    """
    preview = message_preview[:80]
    quoted = f' ("{preview}")' if preview else ""
    body = (
        f"{reactor_name} (id {reactor_id}) reacted {emoji} to your "
        f"message {message_id}{quoted}. A reaction is a LOW "
        "signal — usually simple acknowledgment. Engage only if it "
        "clearly invites a response (a question or pointed emoji, or it "
        "continues an active exchange); otherwise let it stand."
    )
    reaction_facts = MessageFacts(
        message_id=str(first_snowflake(created_at)),
        author_id=reactor_id,
        addressed=False,
    )
    return Notification(
        kind="reaction",
        created_at=created_at,
        body=body,
        message_ids=(message_id,),
        channel_id=channel_id,
        channel_name=channel_name,
        ledger=LedgeredText.from_parts([(body, (reaction_facts,))]).segments,
    )


def channel_enabled_notification(
    *,
    created_at: datetime,
    channel_id: str = "",
    channel_name: str = "",
) -> Notification:
    """Wakes the agent when a moderator switches a new channel on."""
    body = (
        "You were just enabled in this channel. Get oriented: pull its "
        "recent history and see what the space is about. If a brief, "
        "natural introduction or contribution fits the room, send one — "
        "otherwise just take note of what you learned."
    )
    return Notification(
        kind="channel_enabled",
        created_at=created_at,
        body=body,
        wakes=True,
        channel_id=channel_id,
        channel_name=channel_name,
        ledger=_plain(body),
    )


@dataclass
class NotificationQueue:
    """Per-channel pending notifications, newest kept when over the limit."""

    limit: int = NOTIFICATION_QUEUE_LIMIT
    items: list[Notification] = field(default_factory=list)
    dropped: int = 0
    _wake_event: asyncio.Event = field(
        default_factory=asyncio.Event,
        init=False,
        repr=False,
        compare=False,
    )

    def push(self, notification: Notification) -> None:
        self.items.append(notification)
        if notification.wakes:
            self._wake_event.set()
        if len(self.items) > self.limit:
            overflow = len(self.items) - self.limit
            self.items = self.items[overflow:]
            self.dropped += overflow

    async def wait_for_wake(self) -> None:
        await self._wake_event.wait()

    def drain(self) -> tuple[list[Notification], int]:
        items, dropped = self.items, self.dropped
        self.items, self.dropped = [], 0
        self._wake_event.clear()
        return items, dropped


# Notifications quoting a member verbatim: their headers also carry the
# channel's stable id, so a reader can check the source without metadata.
CHANNEL_ID_HEADER_KINDS = frozenset({"mention", "reply_to_bot"})


def _channel_header(notification: Notification) -> str:
    """``[#name] `` (or ``[#id] ``), plus ``[channel_id=…] `` for mentions
    and replies whose channel name and id are both known."""
    channel = notification.channel_name or notification.channel_id
    if not channel:
        return ""
    names_id_separately = (
        notification.kind in CHANNEL_ID_HEADER_KINDS
        and notification.channel_name
        and notification.channel_id
    )
    if names_id_separately:
        return f"[#{channel}] [channel_id={notification.channel_id}] "
    return f"[#{channel}] "


def render_ledgered_notifications(
    items: list[Notification], dropped: int = 0
) -> LedgeredText:
    """The notifications as the agent reads them, with the ledger of every
    line: the header is plain, each notification keeps its own."""
    header = ["NOTIFICATIONS since your last wake (oldest first):"]
    if dropped:
        header.append(f"({dropped} older notifications were dropped)")
    if items:
        latest = utc_timestamp(max(as_utc(item.created_at) for item in items))
        header.append(
            f"Most recent notification: {latest} "
            "(approximate current time; delivery may be delayed)."
        )
    rendered = LedgeredText.plain("\n".join(header))
    for notification in items:
        rendered = rendered + render_ledgered_notification(notification)
    return rendered


def render_ledgered_notification(notification: Notification) -> LedgeredText:
    """One notification as the agent reads it (its channel, time and kind,
    then its body), with the body's ledger."""
    stamp = utc_timestamp(notification.created_at)
    body = notification.ledgered_body()
    return LedgeredText(
        text=f"{_channel_header(notification)}[{stamp}, {notification.kind}] {body.text}",
        segments=body.segments,
    )


def render_notifications(items: list[Notification], dropped: int = 0) -> str:
    return render_ledgered_notifications(items, dropped).text
