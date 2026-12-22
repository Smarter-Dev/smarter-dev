"""Scheduled scrubbing of the text our AI features derived from Discord.

Verbatim Discord message text does not reach these tables. Every row that
would otherwise carry it is written with the placeholder
:data:`~smarter_dev.shared.message_content.MESSAGE_CONTENT_PLACEHOLDER`
(``[message content]``) at write time, in the web tier, at the moment the row
is built — see ``docs/data-retention.md`` for the per-table list. Verbatim text
survives in the agents' own working history — the chat agent's Redis history
and the proactive agent's history, with a recovery copy in
``proactive_agent_histories`` — and in the Redis hand-offs that feed the
proactive agent and the handler workers. What bounds each of those, and what
does not, is ``docs/data-retention.md``'s to state; this docstring does not
repeat it. The proactive Redis streams that carry notification envelopes are
trimmed to the same
:data:`~smarter_dev.shared.message_content.CONTENT_RETENTION_WINDOW` (5 hours)
by the bot, not by this sweep.

The bot's own words are not kept either, because any of them can quote a
member. A chat turn's ``agent_output`` keeps the decision but not its reply,
voice text, topic, notes or ranking reasons; its transcript keeps no reply
text or tool-call arguments; the engagement's ``last_topic`` and
``last_notes``, a help ``bot_response`` and a forum agent's
``decision_reason`` and ``response_content`` are the placeholder. All are
written that way, and :func:`redact_bot_words` applies the same redaction on
every sweep to rows written before that landed, whatever their age.
``ai_context_summary`` keeps the same window. Text that retells what
members said — the compaction ``summary``, ``chat_agent_errors.provider_body``
and ``handler_runs.error`` — is written as the placeholder too, and the
window pass still clears those columns as the back-fill path for rows
written before write-time redaction landed, which is why it still nulls the
columns the write path now placeholders. Each scrubbed row is stamped ``content_purged_at``; the row
itself stays — timestamps, token counts, cost, model name, the decision the
agent took — so cost dashboards and abuse monitoring keep their long history
without keeping anyone's words.

Moderation auditing of what was actually said uses the audit log the bot posts
to the guild's activity channel, not these rows.

What is deliberately *not* swept here:

- ``quest_submissions`` / ``challenge_submissions`` — typed into one of our
  modals, an obvious submission to us.
- ``agent_messages`` / ``agent_conversations`` — the website's own agent chat,
  not Discord.
- ``research_sessions`` — the ``/scan`` query is an explicit command argument
  and the results are a user-facing artifact with its own lifecycle.
- ``proactive_agent_histories`` — the proactive agent's working history, bounded
  as ``docs/data-retention.md`` describes. Not on the 5-hour window, but not
  left to the worker either: :func:`scrub_proactive_histories` rewrites a row
  whose oldest verbatim message is 21 h 45 min old to its note pair.
- Identity fields (user ids, usernames, display names) and Discord snowflakes.
  Those come from the members intent, not the message-content intent, and the
  audit trail is worthless without knowing who an action was about.

The chat agent's three-layer memory — ``chat_agent_guild_memory``,
``chat_agent_memory_notes`` and ``chat_agent_memory_revisions`` — is exempt by
design, and the exemption is pinned by a test in ``tests/web/test_retention.py``.
The proactive agent's long-term references in ``proactive_files`` share the
blob's exemption, even in an unowned guild. The per-user purge edits them.
The blob and its revision history are prose the agent wrote *about itself*
rather than message text it read: no verbatim quotes, no private or sensitive
detail, only who these people are to it. Scrubbing that on the retention
window would not protect anyone's words, it would just give the bot amnesia
several times a day. The mid-term notes are exempt for a different reason — they are
deleted outright by the nightly dream that consumes them, so they live
well under a day by construction and never reach a retention cutoff. The one
exception is a guild the proactive agent does not own
(``PROACTIVE_AGENT_EXTERNAL_GUILD_IDS``): no dream runs there, so
``delete_unowned_memory_notes`` removes its notes after two days and clears
its scheduled wakes on the first sweep without an owner. Adding a
scrubber for any of the three needs the same explicit sign-off the exemption
got, plus a matching row in ``docs/data-retention.md``.

One table is deleted rather than scrubbed: ``spam_ring_incidents`` holds the
transcript the spam ring detector saves before it deletes a staged
conversation. The transcript is the whole point of the row, so there is
nothing to keep once it goes; each row is deleted
:data:`~smarter_dev.shared.retention_policy.MODERATION_TRANSCRIPT_MAX` (90
days) after it was written. The moderation gateway's incident entries follow
the same rule for evidence and transcripts, and the content window for a
model's assessment; its outbox and member leases are operational data, and
so are the moderation coordinator's shadow decisions (ids and labels, never
text), deleted after ``OPERATIONAL_MAX``.

Every scrubber is idempotent: rows already stamped ``content_purged_at`` are
skipped, so re-running the sweep costs one indexed lookup per table.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import case, delete, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from smarter_dev.bot.proactive.history_store import _is_note_message
from smarter_dev.bot.proactive.history_store import oldest_verbatim_at
from smarter_dev.shared.message_content import MESSAGE_CONTENT_PLACEHOLDER
from smarter_dev.shared.message_content import redact_trigger_context
from smarter_dev.shared.retention_policy import MODERATION_TRANSCRIPT_MAX
from smarter_dev.shared.retention_policy import OPERATIONAL_MAX
from smarter_dev.shared.retention_policy import PROACTIVE_HISTORY_SCRUB_AT
from smarter_dev.web.models import (
    CONTENT_RETENTION_WINDOW,
    ChatAgentCompactionEvent,
    ChatAgentEngagement,
    ChatAgentError,
    ChatAgentMemoryNote,
    ChatAgentTurn,
    ForumAgentResponse,
    HandlerRun,
    HelpConversation,
    ModerationAction,
    ModerationIncidentEntry,
    ModerationMemberLock,
    ModerationOutbox,
    ModerationShadowDecision,
    ProactiveAgentHistory,
    ProactiveScheduledWake,
    SpamRingIncident,
)
from smarter_dev.shared.message_content import redact_model_message_parts
from smarter_dev.shared.message_content import redact_turn_decision
from smarter_dev.web.wake_schedule import CATCH_UP_WINDOW

logger = logging.getLogger(__name__)

# How many handler_runs rows to rewrite per round trip. The trigger_context
# scrub is the one that cannot be expressed as a single UPDATE (it edits keys
# inside a JSON blob), so it streams in batches instead of loading a busy
# guild's full window into memory at once.
_HANDLER_RUN_BATCH = 500

# How many chat turns the bot's-words back-fill rewrites per round trip.
_TURN_BATCH = 500


def cutoff_for(now: datetime) -> datetime:
    """The timestamp at which content becomes due for scrubbing."""
    return now - CONTENT_RETENTION_WINDOW


@dataclass
class SweepResult:
    """Per-table counts of rows scrubbed by one sweep."""

    cutoff: datetime
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def __str__(self) -> str:
        if not self.total:
            return f"nothing due (cutoff {self.cutoff.isoformat()})"
        scrubbed = ", ".join(
            f"{table}={count}" for table, count in sorted(self.counts.items()) if count
        )
        return f"{self.total} rows scrubbed (cutoff {self.cutoff.isoformat()}): {scrubbed}"


async def _scrub(
    session: AsyncSession,
    model: Any,
    *,
    timestamp_column: Any,
    cutoff: datetime,
    now: datetime,
    values: dict[str, Any],
) -> int:
    """Blank ``values`` on every unpurged row older than ``cutoff``.

    Returns the number of rows touched. Does not commit — :func:`run_retention_sweep`
    owns the transaction boundary.
    """
    result = await session.execute(
        update(model)
        .where(
            timestamp_column <= cutoff,
            model.content_purged_at.is_(None),
        )
        .values(**values, content_purged_at=now)
    )
    return result.rowcount or 0


async def scrub_help_conversations(
    session: AsyncSession, cutoff: datetime, now: datetime
) -> int:
    """Drop the question, the answer and the surrounding channel context.

    Keeps the session/guild/user ids, the interaction type, token count and
    latency — everything the help-agent usage dashboards read.
    """
    return await _scrub(
        session,
        HelpConversation,
        timestamp_column=HelpConversation.created_at,
        cutoff=cutoff,
        now=now,
        values={
            "user_question": "",
            "bot_response": "",
            "context_messages": [],
        },
    )


async def scrub_chat_agent_turns(
    session: AsyncSession, cutoff: datetime, now: datetime
) -> int:
    """Drop the messages that fired a turn and the model transcript delta.

    ``agent_output`` goes too: it carries the reply text plus the agent's
    running topic/notes, all of it derived from what people said.
    """
    return await _scrub(
        session,
        ChatAgentTurn,
        timestamp_column=ChatAgentTurn.started_at,
        cutoff=cutoff,
        now=now,
        values={
            "triggering_messages": [],
            "agent_output": {},
            "model_messages_delta": None,
        },
    )


async def scrub_chat_agent_engagements(
    session: AsyncSession, cutoff: datetime, now: datetime
) -> int:
    """Drop the denormalised topic/notes an engagement carries for the list view.

    Every turn rewrites them, so they are due one window after the engagement's
    last turn, not its start, and cleared again whenever a later turn wrote
    them after an earlier sweep.
    """
    later_turn = select(ChatAgentTurn.id).where(
        ChatAgentTurn.engagement_id == ChatAgentEngagement.id,
        ChatAgentTurn.started_at > cutoff,
    )
    result = await session.execute(
        update(ChatAgentEngagement)
        .where(
            ChatAgentEngagement.started_at <= cutoff,
            or_(
                ChatAgentEngagement.last_topic.is_not(None),
                ChatAgentEngagement.last_notes.is_not(None),
                ChatAgentEngagement.content_purged_at.is_(None),
            ),
            ~exists(later_turn),
        )
        .values(last_topic=None, last_notes=None, content_purged_at=now)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0


async def scrub_chat_agent_compaction_events(
    session: AsyncSession, cutoff: datetime, now: datetime
) -> int:
    """Drop compacted content and its summary; keep the char-count arithmetic.

    Compaction events hang off a turn and have no timestamp of their own, so
    they inherit their turn's ``started_at``.
    """
    due_turns = select(ChatAgentTurn.id).where(ChatAgentTurn.started_at <= cutoff)
    result = await session.execute(
        update(ChatAgentCompactionEvent)
        .where(
            ChatAgentCompactionEvent.turn_id.in_(due_turns),
            ChatAgentCompactionEvent.content_purged_at.is_(None),
        )
        .values(original_content="", summary="", content_purged_at=now)
    )
    return result.rowcount or 0


async def scrub_chat_agent_errors(
    session: AsyncSession, cutoff: datetime, now: datetime
) -> int:
    """Redact every failed chat run's message, traceback and provider body.

    Any exception message can carry a member's words (a provider body that
    echoes the prompt, a validation error quoting its input, a Discord API
    error), and the traceback repeats them. The write path now stores only
    exception types and frames; a row it did not write, whatever its status
    or body, keeps no text past the window. That pass keys on the message
    rather than the purge stamp, so it also reaches rows an earlier sweep
    stamped after clearing only the body.
    """
    redacted = await session.execute(
        update(ChatAgentError)
        .where(
            ChatAgentError.occurred_at <= cutoff,
            ChatAgentError.error_message != MESSAGE_CONTENT_PLACEHOLDER,
        )
        .values(
            error_message=MESSAGE_CONTENT_PLACEHOLDER,
            traceback=MESSAGE_CONTENT_PLACEHOLDER,
            provider_body=None,
            content_purged_at=now,
        )
    )
    return (redacted.rowcount or 0) + await _scrub(
        session,
        ChatAgentError,
        timestamp_column=ChatAgentError.occurred_at,
        cutoff=cutoff,
        now=now,
        values={"provider_body": None},
    )


async def scrub_forum_agent_responses(
    session: AsyncSession, cutoff: datetime, now: datetime
) -> int:
    """Drop the evaluated forum post, its attachments and the agent's reply.

    A forum post is message content like any other — the agent sees it through
    the same intent — so it gets the same window. The confidence score, token
    count and whether the agent responded all survive.
    """
    return await _scrub(
        session,
        ForumAgentResponse,
        timestamp_column=ForumAgentResponse.created_at,
        cutoff=cutoff,
        now=now,
        values={
            "post_title": "",
            "post_content": "",
            "attachments": [],
            "decision_reason": "",
            "response_content": "",
        },
    )


async def scrub_moderation_actions(
    session: AsyncSession, cutoff: datetime, now: datetime
) -> int:
    """Drop the AI's narrative of the exchange; keep the action record.

    ``ai_context_summary`` is a retelling of what people said in the channel,
    so it goes. ``reason`` stays whoever wrote it: it is the justification for
    an action *we* took — DM'd to the target and posted to the mod log — not a
    chat message, and the moderation log is the one place that record has to
    survive.
    """
    return await _scrub(
        session,
        ModerationAction,
        timestamp_column=ModerationAction.created_at,
        cutoff=cutoff,
        now=now,
        values={"ai_context_summary": None},
    )


UNOWNED_NOTE_MAX = timedelta(days=2)


def _guild_ids(name: str) -> set[str]:
    return {v.strip() for v in os.getenv(name, "").split(",") if v.strip()}


async def delete_expired_wake_series(
    session: AsyncSession, cutoff: datetime, now: datetime
) -> int:
    """Bound note retention even with no worker or ownership configuration."""
    result = await session.execute(
        delete(ProactiveScheduledWake).where(
            ProactiveScheduledWake.repeat_until < now - CATCH_UP_WINDOW
        )
    )
    return result.rowcount or 0


async def delete_unowned_memory_notes(
    session: AsyncSession, cutoff: datetime, now: datetime
) -> int:
    """Delete unowned scheduled wakes and memory notes no dream will fold in.

    Only the proactive agent dreams, and only the guilds it runs. Which those
    are follows ``ProactiveAgentPlugin.execution_mode_for``: a guild on the
    embedded list is the bot's own, else one on the external list is the
    agent's, else one on the shadow list is not, else
    ``PROACTIVE_AGENT_EXECUTION_MODE`` decides. A guild the agent does not run
    has no consumer for its notes, so they would pile up.

    Ignores the in-flight ``cutoff``. Does nothing when the mode variable is
    unset or invalid, or when the mode is not ``external`` and no guild is on
    the external list: a job without the ConfigMap must not mistake every guild
    for an unowned one.
    """
    mode = os.getenv("PROACTIVE_AGENT_EXECUTION_MODE", "")
    embedded = _guild_ids("PROACTIVE_AGENT_EMBEDDED_GUILD_IDS")
    shadow = _guild_ids("PROACTIVE_AGENT_SHADOW_GUILD_IDS")
    external = _guild_ids("PROACTIVE_AGENT_EXTERNAL_GUILD_IDS") - embedded
    if mode == "external":
        # The agent runs every guild not pinned elsewhere.
        pinned = embedded | (shadow - external)
        if not pinned:
            return 0
        unowned_notes = ChatAgentMemoryNote.guild_id.in_(pinned)
        unowned_wakes = ProactiveScheduledWake.guild_id.in_(pinned)
    elif mode in ("embedded", "shadow") and external:
        unowned_notes = ChatAgentMemoryNote.guild_id.not_in(external)
        unowned_wakes = ProactiveScheduledWake.guild_id.not_in(external)
    else:
        return 0
    # A future or leased reminder must not fire if ownership changes back.
    wakes = await session.execute(delete(ProactiveScheduledWake).where(unowned_wakes))
    notes = await session.execute(
        delete(ChatAgentMemoryNote).where(
            unowned_notes, ChatAgentMemoryNote.created_at <= now - UNOWNED_NOTE_MAX
        )
    )
    return (notes.rowcount or 0) + (wakes.rowcount or 0)


async def delete_spam_ring_incidents(
    session: AsyncSession, cutoff: datetime, now: datetime
) -> int:
    """Delete spam ring transcripts older than ``MODERATION_TRANSCRIPT_MAX``.

    Ignores the in-flight ``cutoff``: a transcript is moderation evidence with
    its own, longer horizon. The per-account ``moderation_actions`` rows stay.
    """
    result = await session.execute(
        delete(SpamRingIncident).where(
            SpamRingIncident.created_at <= now - MODERATION_TRANSCRIPT_MAX
        )
    )
    return result.rowcount or 0


async def prune_moderation_incident_entries(
    session: AsyncSession, cutoff: datetime, now: datetime
) -> int:
    """Delete what members posted and what models wrote from incidents.

    Evidence and transcripts are moderation evidence, deleted
    ``MODERATION_TRANSCRIPT_MAX`` (90 days) after they were written, like
    ``spam_ring_incidents``. An assessment is a model's retelling (the triage
    agent's, a handler's report), deleted at the content ``cutoff`` like
    ``moderation_actions.ai_context_summary``. Reasons and notes (the system's
    own words about what fired and what it did) stay with the incident.
    """
    evidence = await session.execute(
        delete(ModerationIncidentEntry).where(
            ModerationIncidentEntry.kind.in_(("evidence", "transcript")),
            ModerationIncidentEntry.created_at <= now - MODERATION_TRANSCRIPT_MAX,
        )
    )
    assessments = await session.execute(
        delete(ModerationIncidentEntry).where(
            ModerationIncidentEntry.kind == "assessment",
            ModerationIncidentEntry.created_at <= cutoff,
        )
    )
    return (evidence.rowcount or 0) + (assessments.rowcount or 0)


async def prune_moderation_outbox(
    session: AsyncSession, cutoff: datetime, now: datetime
) -> int:
    """Delete gateway deliveries older than ``OPERATIONAL_MAX`` (30 days).

    A delivery's payload is cleared when it settles; one still unsettled after
    the in-flight window loses its payload too, so nothing it carries outlives
    in-flight work.
    """
    stale = await session.execute(
        update(ModerationOutbox)
        .where(
            ModerationOutbox.state.in_(("pending", "sending")),
            ModerationOutbox.created_at <= cutoff,
        )
        .values(payload=None, state="unknown", settled_at=now)
    )
    old = await session.execute(
        delete(ModerationOutbox).where(
            ModerationOutbox.created_at <= now - OPERATIONAL_MAX
        )
    )
    return (stale.rowcount or 0) + (old.rowcount or 0)


async def prune_moderation_member_locks(
    session: AsyncSession, cutoff: datetime, now: datetime
) -> int:
    """Delete member leases that ran out (a holder that died left them)."""
    result = await session.execute(
        delete(ModerationMemberLock).where(
            ModerationMemberLock.expires_at < now.timestamp()
        )
    )
    return result.rowcount or 0


async def prune_moderation_shadow_decisions(
    session: AsyncSession, cutoff: datetime, now: datetime
) -> int:
    """Delete the coordinator's shadow decisions older than ``OPERATIONAL_MAX``."""
    result = await session.execute(
        delete(ModerationShadowDecision).where(
            ModerationShadowDecision.created_at <= now - OPERATIONAL_MAX
        )
    )
    return result.rowcount or 0


_SCRIPT_AUTHORED_ERROR_OUTCOMES = ("error", "cap_exceeded")


async def scrub_handler_runs(
    session: AsyncSession, cutoff: datetime, now: datetime
) -> int:
    """Redact message text out of every due handler run's trigger context.

    Streams in batches: ``trigger_context`` is a JSON blob whose content keys
    have to be rewritten key-by-key, so this is a read-modify-write rather than
    a single UPDATE. Rows written since the write-time redaction landed already
    hold placeholders; re-redacting them is a no-op.

    ``error`` is cleared with it when a script wrote it. A script that trips
    over the message it is reacting to puts that text into its exception
    message, and nothing at write time can tell which errors quote a member —
    so it is treated like every other derived text the sweep owns. The
    host-authored explanations on ``skipped`` and ``rearmed`` rows name no
    member and stay: they are the only record of why a chain stalled. The
    outcome and every counter stay too, so a long-dead failure is still visible
    as a failure.
    """
    scrubbed = 0
    while True:
        due = await session.execute(
            select(HandlerRun.id, HandlerRun.trigger_context)
            .where(
                HandlerRun.fired_at <= cutoff,
                HandlerRun.content_purged_at.is_(None),
            )
            .limit(_HANDLER_RUN_BATCH)
        )
        rows = due.all()
        if not rows:
            return scrubbed

        for run_id, context in rows:
            await session.execute(
                update(HandlerRun)
                .where(HandlerRun.id == run_id)
                .values(
                    trigger_context=redact_trigger_context(context or {}),
                    error=case(
                        (HandlerRun.outcome.in_(_SCRIPT_AUTHORED_ERROR_OUTCOMES), None),
                        else_=HandlerRun.error,
                    ),
                    content_purged_at=now,
                )
            )
        scrubbed += len(rows)

        if len(rows) < _HANDLER_RUN_BATCH:
            return scrubbed


def _placeholder_unless_blank(column: Any) -> Any:
    """SQL for ``column`` with any text in it replaced by the placeholder."""
    return case(
        (or_(column.is_(None), column == ""), column),
        else_=MESSAGE_CONTENT_PLACEHOLDER,
    )


def _holds_text(column: Any) -> Any:
    """SQL true where ``column`` holds text other than the placeholder."""
    return (column != "") & (column != MESSAGE_CONTENT_PLACEHOLDER)


async def _redact_turn_text(session: AsyncSession) -> int:
    """Rewrite each unpurged turn's decision and transcript as written today.

    The window pass already emptied older turns. A turn written before the
    write path redacted the bot's words is rewritten in place; one written
    since comes out unchanged and is left alone.
    """
    rewritten = 0
    after = None
    while True:
        query = (
            select(
                ChatAgentTurn.id,
                ChatAgentTurn.agent_output,
                ChatAgentTurn.model_messages_delta,
            )
            .where(ChatAgentTurn.content_purged_at.is_(None))
            .order_by(ChatAgentTurn.id)
            .limit(_TURN_BATCH)
        )
        if after is not None:
            query = query.where(ChatAgentTurn.id > after)
        rows = (await session.execute(query)).all()
        if not rows:
            return rewritten
        for turn_id, output, delta in rows:
            redacted_output = redact_turn_decision(output or {})
            redacted_delta = redact_model_message_parts(delta)
            if redacted_output == (output or {}) and redacted_delta == delta:
                continue
            await session.execute(
                update(ChatAgentTurn)
                .where(ChatAgentTurn.id == turn_id)
                .values(
                    agent_output=redacted_output,
                    model_messages_delta=redacted_delta,
                )
            )
            rewritten += 1
        after = rows[-1][0]
        if len(rows) < _TURN_BATCH:
            return rewritten


async def redact_bot_words(
    session: AsyncSession, cutoff: datetime, now: datetime
) -> int:
    """Replace the bot's own words in rows already written, whatever their age.

    The write path stores these as the placeholder; this is the back-fill for
    rows written before it did. It leaves ``content_purged_at`` alone, so the
    window pass still runs on each row; a row that pass already emptied holds
    no text, so only unpurged rows are read. ``cutoff`` and ``now`` are
    unused: the redaction does not wait for a window.
    """
    del cutoff, now
    help_answers = await session.execute(
        update(HelpConversation)
        .where(
            HelpConversation.content_purged_at.is_(None),
            _holds_text(HelpConversation.bot_response),
        )
        .values(bot_response=MESSAGE_CONTENT_PLACEHOLDER)
    )
    forum_replies = await session.execute(
        update(ForumAgentResponse)
        .where(
            ForumAgentResponse.content_purged_at.is_(None),
            or_(
                _holds_text(ForumAgentResponse.decision_reason),
                _holds_text(ForumAgentResponse.response_content),
            )
        )
        .values(
            decision_reason=_placeholder_unless_blank(
                ForumAgentResponse.decision_reason
            ),
            response_content=_placeholder_unless_blank(
                ForumAgentResponse.response_content
            ),
        )
    )
    engagement_topics = await session.execute(
        update(ChatAgentEngagement)
        .where(
            or_(
                _holds_text(ChatAgentEngagement.last_topic),
                _holds_text(ChatAgentEngagement.last_notes),
            )
        )
        .values(
            last_topic=_placeholder_unless_blank(ChatAgentEngagement.last_topic),
            last_notes=_placeholder_unless_blank(ChatAgentEngagement.last_notes),
        )
        .execution_options(synchronize_session=False)
    )
    # The old format was always "Type: message"; a type name has no ": ".
    voice_errors = await session.execute(
        update(ChatAgentTurn)
        .where(ChatAgentTurn.voice_send_error.like("%: %"))
        .values(voice_send_error=MESSAGE_CONTENT_PLACEHOLDER)
    )
    return (
        (help_answers.rowcount or 0)
        + (forum_replies.rowcount or 0)
        + (engagement_topics.rowcount or 0)
        + (voice_errors.rowcount or 0)
        + await _redact_turn_text(session)
    )


# Pass name -> function. Mostly a table name -> scrubber; a pass that deletes
# rows outright (``unowned_memory_notes``, ``spam_ring_incidents``) is named for
# what it removes. Ordered as they run; the name is what shows up in the sweep
# log and in the operator-facing summary.
def proactive_history_checksum(history: list) -> str:
    """The checksum the proactive worker stores with a history.

    A copy of ``proactive_agent.history.history_checksum`` (sha256 of the
    canonical JSON: sorted keys, compact separators, no ASCII escaping). The
    worker refuses a recovery row whose checksum does not match, so a row this
    sweep rewrites must carry the worker's own number; ``tests/web/
    test_retention.py`` pins a history the worker produced to the hex the
    worker's repo pins for the same file.
    """
    canonical = json.dumps(
        history, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode()
    return hashlib.sha256(canonical).hexdigest()


def _note_pair(history: list) -> list:
    """The memory note and its acknowledgement at the head of a history, which
    are the agent's own summary rather than anyone's words; ``[]`` if none."""
    if (
        len(history) >= 2
        and _is_note_message(history[0])
        and isinstance(history[1], dict)
        and history[1].get("kind") == "response"
    ):
        return history[:2]
    return []


async def scrub_proactive_histories(session: AsyncSession, now: datetime) -> int:
    """Rewrite a guild's recovery history to its note once it is too old.

    The proactive worker folds a history to its memory note when the oldest
    verbatim message is :data:`AGENT_VERBATIM_AGE_FOLD_AT` old, but the worker
    can only fold what it holds in Redis. A row in ``proactive_agent_histories``
    that it did not fold (it was down, or the write after a fold failed) would
    otherwise stay verbatim until a wake reloads it. This keeps the 24-hour
    cap on the Postgres copy without the worker: a row whose oldest verbatim
    message is :data:`PROACTIVE_HISTORY_SCRUB_AT` old keeps only its leading
    note pair (no model call: the failed-summary path does the same), with the
    checksum recomputed and the revision bumped by one.

    One revision up is deliberate. The worker's next save (at the revision it
    holds) is refused by Postgres, and the refusal deletes the worker's Redis
    history only when it is *below* the row's revision, which it is not: Redis
    keeps its live history and the save after that lands. A bigger jump would
    make the worker drop Redis and reload this note over a live conversation.
    The update is conditional on the revision it read, so a worker flush or a
    privacy purge that lands first wins and this row is looked at again next
    hour. Rows with no verbatim message (or none dated) are left alone.
    """
    cutoff = now - PROACTIVE_HISTORY_SCRUB_AT
    scrubbed = 0
    rows = (
        await session.execute(
            select(
                ProactiveAgentHistory.guild_id,
                ProactiveAgentHistory.revision,
                ProactiveAgentHistory.history,
            )
        )
    ).all()
    for guild_id, revision, history in rows:
        if not isinstance(history, list):
            continue
        oldest = oldest_verbatim_at(history)
        if oldest is None or oldest > cutoff.timestamp():
            continue
        kept = _note_pair(history)
        result = await session.execute(
            update(ProactiveAgentHistory)
            .where(
                ProactiveAgentHistory.guild_id == guild_id,
                ProactiveAgentHistory.revision == revision,
            )
            .values(
                history=kept,
                checksum=proactive_history_checksum(kept),
                revision=revision + 1,
                updated_at=func.now(),
            )
        )
        scrubbed += result.rowcount or 0
    return scrubbed


SCRUBBERS: dict[str, Any] = {
    "help_conversations": scrub_help_conversations,
    "chat_agent_turns": scrub_chat_agent_turns,
    "chat_agent_engagements": scrub_chat_agent_engagements,
    "chat_agent_compaction_events": scrub_chat_agent_compaction_events,
    "chat_agent_errors": scrub_chat_agent_errors,
    "forum_agent_responses": scrub_forum_agent_responses,
    "moderation_actions": scrub_moderation_actions,
    "expired_wake_series": delete_expired_wake_series,
    "unowned_memory_notes": delete_unowned_memory_notes,
    "spam_ring_incidents": delete_spam_ring_incidents,
    "moderation_incident_entries": prune_moderation_incident_entries,
    "moderation_outbox": prune_moderation_outbox,
    "moderation_member_locks": prune_moderation_member_locks,
    "moderation_shadow_decisions": prune_moderation_shadow_decisions,
    "handler_runs": scrub_handler_runs,
}


async def run_retention_sweep(
    session: AsyncSession, now: datetime | None = None
) -> SweepResult:
    """Scrub every table whose retention window has elapsed.

    Commits per table rather than once at the end. Purging is monotonic — a
    scrubbed row never needs un-scrubbing — so there is nothing to gain from
    all-or-nothing, and plenty to lose: the very first run has to work through
    however much history predates the sweep, and a run that dies partway
    through should keep the tables it finished rather than roll them back and
    hand the next run the same oversized job.
    """
    now = now or datetime.now(UTC)
    cutoff = cutoff_for(now)
    result = SweepResult(cutoff=cutoff)

    # First: the 24-hour cap on the proactive history's recovery copy is the
    # one scrub whose lateness the privacy notice counts, so nothing that can
    # run long goes ahead of it.
    result.counts["proactive_agent_histories"] = await scrub_proactive_histories(
        session, now
    )
    await session.commit()
    result.counts["bot's own words, any age"] = await redact_bot_words(
        session, cutoff, now
    )
    await session.commit()
    for table, scrubber in SCRUBBERS.items():
        result.counts[table] = await scrubber(session, cutoff, now)
        await session.commit()

    logger.info("retention sweep: %s", result)
    return result
