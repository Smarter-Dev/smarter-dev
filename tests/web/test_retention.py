"""Tests for the Discord content retention sweep."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from smarter_dev.bot.agents.chat_compaction import KEEP_RECENT_CHARS
from smarter_dev.bot.proactive.agent import (
    COMPACTION_KEEP_MESSAGES,
    HISTORY_TOKEN_LIMIT,
)
from smarter_dev.bot.proactive.redis_queue import (
    PENDING_LIMIT,
    SHADOW_STREAM_MAX_ENTRIES,
)
from smarter_dev.bot.services.chat_memory import HISTORY_TTL_SECONDS
from smarter_dev.shared.retention_policy import AGENT_VERBATIM_AGE_FOLD_AT
from smarter_dev.shared.retention_policy import AGENT_VERBATIM_MAX_AGE
from smarter_dev.shared.retention_policy import PROACTIVE_IDLE_WINDOW
from smarter_dev.shared.retention_policy import IN_FLIGHT_MAX
from smarter_dev.shared.retention_policy import PROACTIVE_HISTORY_SCRUB_AT
from smarter_dev.shared.retention_policy import PROACTIVE_IDLE_SWEEP_TICK
from smarter_dev.shared.retention_policy import (
    RETENTION_JOB_DEADLINE,
    RETENTION_SWEEP_PERIOD,
)
from smarter_dev.bot.proactive.history_store import oldest_verbatim_at

from smarter_dev.web.models import (
    CONTENT_RETENTION_WINDOW,
    ChatAgentCompactionEvent,
    ChatAgentEngagement,
    ChatAgentError,
    ChatAgentGuildMemory,
    ProactiveFile,
    ChatAgentMemoryNote,
    ChatAgentMemoryRevision,
    ChatAgentTurn,
    ForumAgent,
    ForumAgentResponse,
    HandlerRun,
    HelpConversation,
    ModerationAction,
    ProactiveAgentHistory,
    ProactiveScheduledWake,
    ChannelHandler,
)
from smarter_dev.shared import message_content
from smarter_dev.shared.message_content import MESSAGE_CONTENT_PLACEHOLDER
from smarter_dev.web import retention
from smarter_dev.web.handler_fire_context import FIRE_CONTEXT_TTL_SECONDS
from smarter_dev.web.retention import SCRUBBERS, proactive_history_checksum, run_retention_sweep
from smarter_dev.web.worker_retention import WORKER_RETENTION

NOW = datetime(2026, 7, 26, 12, 0, tzinfo=UTC)
STALE = NOW - CONTENT_RETENTION_WINDOW - timedelta(minutes=1)
FRESH = NOW - CONTENT_RETENTION_WINDOW + timedelta(minutes=1)


def purged_at(value: datetime | None) -> datetime | None:
    """Normalise a stamp read back from the test DB.

    The test suite runs on SQLite, which drops tzinfo on round-trip; production
    is Postgres with ``timestamptz``. Compare in UTC either way.
    """
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _help_conversation(created_at: datetime, **overrides) -> HelpConversation:
    fields = {
        "session_id": uuid4().hex,
        "guild_id": "111",
        "channel_id": "222",
        "user_id": "333",
        "user_username": "someone",
        "interaction_type": "slash_command",
        "context_messages": [{"author": "someone", "content": "hi there"}],
        "user_question": "how do I center a div",
        "bot_response": "flexbox",
        "tokens_used": 120,
        "created_at": created_at,
        "started_at": created_at,
        "last_activity_at": created_at,
    }
    fields.update(overrides)
    return HelpConversation(**fields)


async def _engagement(session, started_at: datetime) -> ChatAgentEngagement:
    engagement = ChatAgentEngagement(
        guild_id="111",
        channel_id="222",
        activation_user_id="333",
        activation_username="someone",
        activation_message_id="444",
        started_at=started_at,
        last_topic="what the channel was talking about",
        last_notes="notes the agent kept about the humans",
        total_chat_tokens_input=1000,
        total_cost_usd=Decimal("0.0042"),
    )
    session.add(engagement)
    await session.flush()
    return engagement


async def _turn(session, engagement, started_at: datetime) -> ChatAgentTurn:
    turn = ChatAgentTurn(
        engagement_id=engagement.id,
        request_id="req123",
        turn_kind="initial",
        output_kind="send_response",
        triggering_messages=[{"author": "someone", "content": "hey bot"}],
        agent_output={"response": "hey yourself", "topic": "greetings"},
        model_messages_delta=[{"parts": [{"content": "hey bot"}]}],
        started_at=started_at,
        chat_tokens_input=900,
        chat_tokens_output=120,
        chat_model_name="gemini-3.1-flash-lite",
        chat_cost_usd=Decimal("0.0011"),
    )
    session.add(turn)
    await session.flush()
    return turn


class TestHelpConversations:
    async def test_scrubs_text_past_the_window(self, db_session):
        db_session.add(_help_conversation(STALE))
        await db_session.flush()

        result = await run_retention_sweep(db_session, now=NOW)

        conversation = (
            await db_session.execute(select(HelpConversation))
        ).scalar_one()
        assert conversation.user_question == ""
        assert conversation.bot_response == ""
        assert conversation.context_messages == []
        assert purged_at(conversation.content_purged_at) == NOW
        assert result.counts["help_conversations"] == 1

    async def test_keeps_usage_metrics(self, db_session):
        db_session.add(_help_conversation(STALE))
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        conversation = (
            await db_session.execute(select(HelpConversation))
        ).scalar_one()
        assert conversation.tokens_used == 120
        assert conversation.guild_id == "111"
        assert conversation.user_id == "333"
        assert conversation.interaction_type == "slash_command"

    async def test_leaves_conversations_inside_the_window(self, db_session):
        db_session.add(_help_conversation(FRESH))
        await db_session.flush()

        result = await run_retention_sweep(db_session, now=NOW)

        conversation = (
            await db_session.execute(select(HelpConversation))
        ).scalar_one()
        assert conversation.user_question == "how do I center a div"
        assert conversation.content_purged_at is None
        assert result.counts["help_conversations"] == 0

    async def test_expires_at_defaults_to_the_window(self):
        conversation = _help_conversation(NOW, retention_policy="standard")
        assert conversation.expires_at == conversation.created_at + CONTENT_RETENTION_WINDOW


class TestChatAgent:
    async def test_scrubs_turn_content_and_keeps_cost(self, db_session):
        engagement = await _engagement(db_session, STALE)
        await _turn(db_session, engagement, STALE)

        await run_retention_sweep(db_session, now=NOW)

        turn = (await db_session.execute(select(ChatAgentTurn))).scalar_one()
        assert turn.triggering_messages == []
        assert turn.agent_output == {}
        assert turn.model_messages_delta is None
        assert purged_at(turn.content_purged_at) == NOW
        # The numbers the operator dashboard runs on survive untouched.
        assert turn.chat_tokens_input == 900
        assert turn.chat_tokens_output == 120
        assert turn.chat_cost_usd == Decimal("0.0011")
        assert turn.chat_model_name == "gemini-3.1-flash-lite"

    async def test_scrubs_engagement_topic_and_notes(self, db_session):
        await _engagement(db_session, STALE)

        await run_retention_sweep(db_session, now=NOW)

        engagement = (
            await db_session.execute(select(ChatAgentEngagement))
        ).scalar_one()
        assert engagement.last_topic is None
        assert engagement.last_notes is None
        assert engagement.total_chat_tokens_input == 1000
        assert engagement.total_cost_usd == Decimal("0.0042")
        # Identity fields stay — an abuse report is useless without them.
        assert engagement.activation_user_id == "333"

    async def test_engagement_text_is_due_from_its_last_turn(self, db_session):
        engagement = await _engagement(db_session, STALE)
        await _turn(db_session, engagement, FRESH)

        await run_retention_sweep(db_session, now=NOW)

        await db_session.refresh(engagement)
        # Not yet due, so not cleared; the any-age pass still redacts it.
        assert engagement.last_topic == MESSAGE_CONTENT_PLACEHOLDER

    async def test_engagement_text_rewritten_after_a_sweep_is_cleared_again(
        self, db_session
    ):
        engagement = await _engagement(db_session, STALE)
        await run_retention_sweep(db_session, now=STALE + timedelta(days=3))
        # A later turn writes the topic again, then goes stale itself.
        later = STALE + timedelta(days=4)
        await _turn(db_session, engagement, later)
        engagement.last_topic = "a newer topic"
        engagement.last_notes = "newer notes"
        await db_session.flush()

        await run_retention_sweep(
            db_session, now=later + CONTENT_RETENTION_WINDOW + timedelta(minutes=1)
        )

        await db_session.refresh(engagement)
        assert engagement.last_topic is None
        assert engagement.last_notes is None

    async def test_compaction_events_follow_their_turn(self, db_session):
        engagement = await _engagement(db_session, STALE)
        turn = await _turn(db_session, engagement, STALE)
        db_session.add(
            ChatAgentCompactionEvent(
                turn_id=turn.id,
                event_kind="tool_result",
                original_content="a long stretch of what people said",
                summary="they said things",
                original_chars=34,
                summary_chars=16,
                chars_saved=18,
            )
        )
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        event = (
            await db_session.execute(select(ChatAgentCompactionEvent))
        ).scalar_one()
        assert event.original_content == ""
        assert event.summary == ""
        assert purged_at(event.content_purged_at) == NOW
        # Ratio arithmetic survives so the compaction dashboards keep working.
        assert (event.original_chars, event.summary_chars) == (34, 16)

    async def test_fresh_compaction_events_are_untouched(self, db_session):
        engagement = await _engagement(db_session, FRESH)
        turn = await _turn(db_session, engagement, FRESH)
        db_session.add(
            ChatAgentCompactionEvent(
                turn_id=turn.id,
                event_kind="tool_result",
                original_content="still inside the window",
                summary="recent",
                original_chars=23,
                summary_chars=6,
                chars_saved=17,
            )
        )
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        event = (
            await db_session.execute(select(ChatAgentCompactionEvent))
        ).scalar_one()
        assert event.original_content == "still inside the window"

    @staticmethod
    def _error(**overrides):
        values = {
            "request_id": "req123",
            "guild_id": "111",
            "channel_id": "222",
            "error_type": "pydantic_ai.exceptions.ModelHTTPError",
            "error_message": "status_code: 400, body: the prompt, with message text in it",
            "traceback": (
                "Traceback (most recent call last):\n"
                '  File "engine.py", line 1, in run\n'
                "ModelHTTPError: status_code: 400, body: the prompt, with message text in it\n"
            ),
            "provider_status_code": 400,
            "provider_body": '{"echo": "the prompt, with message text in it"}',
            "occurred_at": STALE,
        }
        return ChatAgentError(**{**values, **overrides})

    async def test_an_old_provider_error_keeps_no_text(self, db_session):
        db_session.add(self._error())
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        error = (await db_session.execute(select(ChatAgentError))).scalar_one()
        assert error.error_message == MESSAGE_CONTENT_PLACEHOLDER
        assert error.traceback == MESSAGE_CONTENT_PLACEHOLDER
        assert error.provider_body is None
        assert error.error_type == "pydantic_ai.exceptions.ModelHTTPError"
        assert error.provider_status_code == 400
        assert error.content_purged_at is not None

    async def test_an_error_with_no_status_or_body_is_redacted_too(self, db_session):
        # A validation or Discord error quotes text without any provider body.
        db_session.add(
            self._error(
                error_type="pydantic_core._pydantic_core.ValidationError",
                error_message="input_value='what someone said'",
                traceback="ValidationError: input_value='what someone said'\n",
                provider_status_code=None,
                provider_body=None,
            )
        )
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        error = (await db_session.execute(select(ChatAgentError))).scalar_one()
        assert error.error_message == MESSAGE_CONTENT_PLACEHOLDER
        assert error.traceback == MESSAGE_CONTENT_PLACEHOLDER

    async def test_an_already_purged_row_is_redacted(self, db_session):
        """Rows an earlier sweep stamped kept the copies the body left behind."""
        db_session.add(self._error(provider_body=None, content_purged_at=STALE))
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        error = (await db_session.execute(select(ChatAgentError))).scalar_one()
        assert error.error_message == MESSAGE_CONTENT_PLACEHOLDER
        assert error.traceback == MESSAGE_CONTENT_PLACEHOLDER

    async def test_a_row_written_redacted_keeps_its_frames(self, db_session):
        trace = (
            "Traceback (most recent call last):\n"
            '  File "engine.py", line 1, in run\n'
            f"ModelHTTPError: {MESSAGE_CONTENT_PLACEHOLDER}\n"
        )
        db_session.add(
            self._error(
                error_message=MESSAGE_CONTENT_PLACEHOLDER,
                traceback=trace,
                provider_body=MESSAGE_CONTENT_PLACEHOLDER,
            )
        )
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        error = (await db_session.execute(select(ChatAgentError))).scalar_one()
        assert error.traceback == trace
        assert error.provider_body is None

    async def test_a_recent_error_is_left_for_now(self, db_session):
        db_session.add(self._error(occurred_at=NOW))
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        error = (await db_session.execute(select(ChatAgentError))).scalar_one()
        assert "message text" in error.error_message


class TestForumAgentResponses:
    async def _agent(self, session) -> ForumAgent:
        agent = ForumAgent(
            guild_id="111",
            name="helper",
            system_prompt="be helpful",
            monitored_forums=["222"],
            created_by="333",
        )
        session.add(agent)
        await session.flush()
        return agent

    async def test_scrubs_post_and_response(self, db_session):
        agent = await self._agent(db_session)
        db_session.add(
            ForumAgentResponse(
                agent_id=agent.id,
                guild_id="111",
                channel_id="222",
                thread_id="333",
                post_title="how do I deploy this",
                post_content="here is my whole forum post",
                author_display_name="someone",
                decision_reason="looked answerable",
                response_content="try this",
                confidence_score=0.9,
                tokens_used=500,
                response_time_ms=1200,
                responded=True,
                created_at=STALE,
            )
        )
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        response = (
            await db_session.execute(select(ForumAgentResponse))
        ).scalar_one()
        assert response.post_title == ""
        assert response.post_content == ""
        assert response.decision_reason == ""
        assert response.response_content == ""
        assert purged_at(response.content_purged_at) == NOW
        # Evaluation metrics survive.
        assert response.confidence_score == 0.9
        assert response.tokens_used == 500
        assert response.responded is True


class TestBotWordsAnyAge:
    """The bot's own words in rows written before write-time redaction."""

    async def test_a_fresh_help_answer_is_redacted_now(self, db_session):
        db_session.add(_help_conversation(FRESH))
        await db_session.flush()

        result = await run_retention_sweep(db_session, now=NOW)

        conversation = (
            await db_session.execute(select(HelpConversation))
        ).scalar_one()
        assert conversation.bot_response == MESSAGE_CONTENT_PLACEHOLDER
        assert conversation.content_purged_at is None
        assert conversation.tokens_used == 120
        assert result.counts["bot's own words, any age"] == 1

    async def test_a_fresh_forum_reply_and_reason_are_redacted_now(self, db_session):
        agent = await TestForumAgentResponses()._agent(db_session)
        db_session.add(
            ForumAgentResponse(
                agent_id=agent.id,
                guild_id="111",
                channel_id="222",
                thread_id="333",
                post_title=MESSAGE_CONTENT_PLACEHOLDER,
                post_content=MESSAGE_CONTENT_PLACEHOLDER,
                author_display_name="someone",
                decision_reason="they asked how to deploy",
                response_content="",
                confidence_score=0.4,
                responded=False,
                created_at=FRESH,
            )
        )
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        response = (
            await db_session.execute(select(ForumAgentResponse))
        ).scalar_one()
        assert response.decision_reason == MESSAGE_CONTENT_PLACEHOLDER
        assert response.response_content == ""
        assert response.confidence_score == 0.4

    async def test_a_fresh_turn_keeps_its_decision_without_its_words(
        self, db_session
    ):
        engagement = await _engagement(db_session, FRESH)
        turn = await _turn(db_session, engagement, FRESH)
        turn.agent_output = {
            "topic": "greetings",
            "notes": None,
            "continue_watching": True,
            "response": {"target_message_id": "444", "message": "hey yourself"},
        }
        turn.model_messages_delta = [
            {
                "kind": "response",
                "parts": [
                    {"part_kind": "text", "content": "hey yourself"},
                    {
                        "part_kind": "tool-call",
                        "tool_name": "web_search",
                        "tool_call_id": "c1",
                        "args": {"query": "what they asked"},
                    },
                ],
            }
        ]
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        await db_session.refresh(turn)
        await db_session.refresh(engagement)
        assert turn.agent_output == {
            "topic": MESSAGE_CONTENT_PLACEHOLDER,
            "notes": None,
            "continue_watching": True,
            "response": {
                "target_message_id": "444",
                "message": MESSAGE_CONTENT_PLACEHOLDER,
            },
        }
        assert turn.model_messages_delta == [
            {
                "kind": "response",
                "parts": [
                    {"part_kind": "text", "content": MESSAGE_CONTENT_PLACEHOLDER},
                    {
                        "part_kind": "tool-call",
                        "tool_name": "web_search",
                        "tool_call_id": "c1",
                        "args": {},
                    },
                ],
            }
        ]
        assert turn.content_purged_at is None
        assert turn.chat_tokens_input == 900
        assert engagement.last_topic == MESSAGE_CONTENT_PLACEHOLDER
        assert engagement.last_notes == MESSAGE_CONTENT_PLACEHOLDER

    async def test_an_old_voice_error_keeps_no_text(self, db_session):
        engagement = await _engagement(db_session, STALE - timedelta(days=90))
        old = await _turn(db_session, engagement, STALE - timedelta(days=90))
        old.voice_sent_ok = False
        old.voice_send_error = "BadRequestError: could not say hey yourself"
        typed = await _turn(db_session, engagement, STALE)
        typed.voice_sent_ok = False
        typed.voice_send_error = "hikari.errors.BadRequestError"
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        await db_session.refresh(old)
        await db_session.refresh(typed)
        assert old.voice_send_error == MESSAGE_CONTENT_PLACEHOLDER
        assert typed.voice_send_error == "hikari.errors.BadRequestError"

    async def test_a_redacted_row_is_left_alone(self, db_session):
        db_session.add(
            _help_conversation(FRESH, bot_response=MESSAGE_CONTENT_PLACEHOLDER)
        )
        engagement = await _engagement(db_session, FRESH)
        engagement.last_topic = MESSAGE_CONTENT_PLACEHOLDER
        engagement.last_notes = None
        turn = await _turn(db_session, engagement, FRESH)
        turn.agent_output = {"topic": MESSAGE_CONTENT_PLACEHOLDER}
        turn.model_messages_delta = None
        await db_session.flush()

        result = await run_retention_sweep(db_session, now=NOW)

        assert result.counts["bot's own words, any age"] == 0


class TestModerationActions:
    def _action(self, source: str, created_at: datetime) -> ModerationAction:
        return ModerationAction(
            guild_id="111",
            target_user_id="333",
            target_username="someone",
            action_type="timeout",
            reason="timed out for repeatedly posting scam links",
            source=source,
            ai_context_summary="the AI's narrative of the exchange",
            created_at=created_at,
        )

    async def test_drops_the_ai_narrative_of_the_exchange(self, db_session):
        db_session.add(self._action("ai", STALE))
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        action = (await db_session.execute(select(ModerationAction))).scalar_one()
        assert action.ai_context_summary is None
        # The action itself is the moderation audit trail — it stays.
        assert action.action_type == "timeout"
        assert action.target_user_id == "333"
        assert purged_at(action.content_purged_at) == NOW

    @pytest.mark.parametrize("source", ["ai", "handler", "manual", "audit_log"])
    async def test_reason_survives_whoever_wrote_it(self, db_session, source):
        # A reason justifies an action we took and is already published in the
        # mod log and the target's DM. It is not a chat message.
        db_session.add(self._action(source, STALE))
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        action = (await db_session.execute(select(ModerationAction))).scalar_one()
        assert action.reason == "timed out for repeatedly posting scam links"


class TestHandlerRuns:
    async def _run(self, session, fired_at: datetime, context: dict) -> HandlerRun:
        handler = ChannelHandler(
            guild_id="111",
            channel_id="222",
            name=f"handler-{uuid4().hex[:8]}",
            description="a test handler",
            trigger_type="message",
            script="pass",
            created_by="333",
        )
        session.add(handler)
        await session.flush()
        run = HandlerRun(
            handler_id=handler.id,
            fired_at=fired_at,
            trigger_context=context,
            handler_kind="channel",
            outcome="ok",
            messages_sent=1,
            duration_ms=42,
        )
        session.add(run)
        await session.flush()
        return run

    async def test_redacts_content_in_trigger_context(self, db_session):
        await self._run(
            db_session,
            STALE,
            {
                "trigger_type": "message",
                "message_content": "what someone said",
                "author_id": "333",
            },
        )

        await run_retention_sweep(db_session, now=NOW)

        run = (await db_session.execute(select(HandlerRun))).scalar_one()
        assert run.trigger_context == {
            "trigger_type": "message",
            "message_content": MESSAGE_CONTENT_PLACEHOLDER,
            "author_id": "333",
        }
        assert purged_at(run.content_purged_at) == NOW
        assert run.messages_sent == 1
        assert run.duration_ms == 42

    async def test_leaves_fresh_runs_alone(self, db_session):
        context = {"trigger_type": "message", "message_content": "recent"}
        await self._run(db_session, FRESH, context)

        await run_retention_sweep(db_session, now=NOW)

        run = (await db_session.execute(select(HandlerRun))).scalar_one()
        assert run.trigger_context == context
        assert run.content_purged_at is None

    async def test_clears_the_script_error_message(self, db_session):
        # A script that trips over the message it is reacting to puts that text
        # into its exception message, which lands in `error` — derived text the
        # sweep owns, exactly like an agent's output.
        run = await self._run(db_session, STALE, {"trigger_type": "message"})
        run.outcome = "error"
        run.error = "runtime: ValueError: what someone said"
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        run = (await db_session.execute(select(HandlerRun))).scalar_one()
        assert run.error is None
        # The row still says the fire failed, and how much it spent doing it.
        assert run.outcome == "error"
        assert run.messages_sent == 1

    @pytest.mark.parametrize("outcome", ["error", "cap_exceeded"])
    async def test_clears_every_script_authored_error(self, db_session, outcome):
        run = await self._run(db_session, STALE, {"trigger_type": "message"})
        run.outcome = outcome
        run.error = "runtime: ValueError: what someone said"
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        run = (await db_session.execute(select(HandlerRun))).scalar_one()
        assert run.error is None

    @pytest.mark.parametrize("outcome", ["rearmed", "skipped"])
    async def test_keeps_a_host_authored_explanation(self, db_session, outcome):
        # The sweep's re-arm note and the skipped-retry note are written by us,
        # never by a script, so they cannot quote a member. Clearing them would
        # lose the only record of why a chain stalled, for no retention gain.
        explanation = "schedule chain had stopped firing; re-armed"
        run = await self._run(db_session, STALE, {"trigger_type": "sweep"})
        run.outcome = outcome
        run.error = explanation
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        run = (await db_session.execute(select(HandlerRun))).scalar_one()
        assert run.error == explanation
        assert purged_at(run.content_purged_at) == NOW

    async def test_leaves_a_fresh_error_readable(self, db_session):
        run = await self._run(db_session, FRESH, {"trigger_type": "message"})
        run.error = "runtime: ValueError: what someone said"
        await db_session.flush()

        await run_retention_sweep(db_session, now=NOW)

        run = (await db_session.execute(select(HandlerRun))).scalar_one()
        assert run.error == "runtime: ValueError: what someone said"

    async def test_handles_an_empty_context(self, db_session):
        await self._run(db_session, STALE, {})

        await run_retention_sweep(db_session, now=NOW)

        run = (await db_session.execute(select(HandlerRun))).scalar_one()
        assert run.trigger_context == {}
        assert purged_at(run.content_purged_at) == NOW


class TestChatAgentMemoryIsExempt:
    """The bot's own three-layer memory is deliberately outside the sweep.

    The blob and its revision history are prose the agent wrote about itself,
    not message content it read; the notes are deleted by the nightly dream
    long before the 48-hour window elapses, except in a guild no dream covers
    (``unowned_memory_notes``, tested below). Naming all three tables here
    means a future scrubber cannot be added without a test author noticing.
    """

    EXEMPT_TABLES = (
        "chat_agent_guild_memory",
        "chat_agent_memory_notes",
        "chat_agent_memory_revisions",
    )

    @pytest.mark.parametrize("table_name", EXEMPT_TABLES)
    def test_table_has_no_scrubber(self, table_name):
        assert table_name not in SCRUBBERS

    @staticmethod
    def _note(guild_id, created_at):
        return ChatAgentMemoryNote(
            guild_id=guild_id,
            channel_id="222",
            channel_name="dev-help",
            content="a note",
            engagement_id=uuid4(),
            created_at=created_at,
            updated_at=created_at,
        )

    @staticmethod
    def _ownership(monkeypatch, mode="embedded", external="", embedded="", shadow=""):
        for name, value in (
            ("PROACTIVE_AGENT_EXECUTION_MODE", mode),
            ("PROACTIVE_AGENT_EXTERNAL_GUILD_IDS", external),
            ("PROACTIVE_AGENT_EMBEDDED_GUILD_IDS", embedded),
            ("PROACTIVE_AGENT_SHADOW_GUILD_IDS", shadow),
        ):
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)

    async def _surviving(self, db_session, notes):
        db_session.add_all(self._note(guild, age) for guild, age in notes)
        await db_session.flush()
        result = await run_retention_sweep(db_session, now=NOW)
        left = (await db_session.execute(select(ChatAgentMemoryNote))).scalars().all()
        return sorted((n.guild_id, NOW - n.created_at.replace(tzinfo=UTC)) for n in left), result

    OLD = NOW - timedelta(days=2, minutes=1)
    RECENT = NOW - timedelta(days=1)

    @pytest.mark.parametrize(
        ("settings", "kept"),
        [
            ({"mode": "external", "embedded": "222", "shadow": "333"}, ["111"]),
            ({"mode": "shadow", "external": "111,222", "embedded": "222"}, ["111"]),
            ({"mode": None}, ["111", "222", "333"]),
        ],
    )
    async def test_unowned_wakes_removed_even_if_future_or_claimed(
        self, db_session, monkeypatch, settings, kept
    ):
        self._ownership(monkeypatch, **settings)
        for guild in ("111", "222", "333"):
            claimed = guild == "333"
            db_session.add(
                ProactiveScheduledWake(
                    guild_id=guild,
                    channel_id="444",
                    note="Check on the build",
                    run_id=uuid4() if claimed else None,
                    repeat_until=NOW + timedelta(days=10) if claimed else None,
                    repeat_every_seconds=3600 if claimed else None,
                    runs_left=10 if claimed else None,
                    due_at=NOW if claimed else NOW + timedelta(days=30),
                    attempts=int(claimed),
                    claimed_until=NOW + timedelta(minutes=10) if claimed else None,
                )
            )
        await db_session.flush()
        result = await run_retention_sweep(db_session, now=NOW)
        remaining = await db_session.scalars(select(ProactiveScheduledWake.guild_id))
        assert sorted(remaining) == kept
        assert result.counts["unowned_memory_notes"] == 3 - len(kept)

    async def test_notes_of_unowned_guilds_go_after_two_days(
        self, db_session, monkeypatch
    ):
        self._ownership(monkeypatch, external="111, 333")
        left, result = await self._surviving(
            db_session,
            [
                ("111", self.OLD),  # owned: the dream's to delete
                ("333", self.OLD),  # owned, listed after ", ": strip() matters
                ("999", self.OLD),  # unowned, past two days: deleted
                ("999", self.RECENT),  # unowned, inside two days: kept
            ],
        )

        assert [g for g, _ in left] == ["111", "333", "999"]
        assert left[-1][1] == NOW - self.RECENT
        assert result.counts["unowned_memory_notes"] == 1

    async def test_global_external_mode_owns_every_guild_not_pinned_elsewhere(
        self, db_session, monkeypatch
    ):
        self._ownership(
            monkeypatch, mode="external", embedded="444", shadow="555", external="555"
        )
        left, _ = await self._surviving(
            db_session,
            [
                ("111", self.OLD),  # unlisted: the agent's under global external
                ("444", self.OLD),  # pinned embedded: no dream, deleted
                ("555", self.OLD),  # shadow list but external list wins: kept
                ("666", self.OLD),  # unlisted: kept
            ],
        )

        assert [g for g, _ in left] == ["111", "555", "666"]

    async def test_embedded_list_beats_the_external_list(self, db_session, monkeypatch):
        self._ownership(monkeypatch, external="111,222", embedded="222")
        left, _ = await self._surviving(
            db_session, [("111", self.OLD), ("222", self.OLD)]
        )

        assert [g for g, _ in left] == ["111"]

    @pytest.mark.parametrize(
        "settings",
        [
            {"mode": None, "external": "111"},  # no ConfigMap
            {"mode": "bogus", "external": "111"},
            {"mode": "embedded", "external": ""},
            {"mode": "embedded", "external": " , "},
            {"mode": "external", "external": ""},  # nothing pinned elsewhere
        ],
    )
    async def test_ambiguous_ownership_deletes_nothing(
        self, db_session, monkeypatch, settings
    ):
        self._ownership(monkeypatch, **settings)
        left, _ = await self._surviving(db_session, [("999", NOW - timedelta(days=30))])

        assert len(left) == 1

    def test_exempt_tables_carry_no_purge_marker(self):
        for model in (
            ChatAgentGuildMemory,
            ProactiveFile,
            ChatAgentMemoryNote,
            ChatAgentMemoryRevision,
        ):
            assert not hasattr(model, "content_purged_at")

    async def test_sweep_leaves_stale_memory_untouched(self, db_session, monkeypatch):
        self._ownership(monkeypatch, external="111")
        db_session.add(ProactiveFile(
            guild_id="999", path="old", content="keep", created_at=STALE, updated_at=STALE
        ))
        db_session.add(
            ChatAgentGuildMemory(
                guild_id="111",
                content="## Who's here\nkai (id 7) is deep in embedded rust.",
                revision=4,
                last_dream_at=STALE,
                notes_consumed=12,
                model_name="anthropic/claude-opus-4",
                created_at=STALE,
                updated_at=STALE,
            )
        )
        db_session.add(
            ChatAgentMemoryNote(
                guild_id="111",
                channel_id="222",
                channel_name="dev-help",
                content="alice (id 1) got soft shadows working and was giddy.",
                engagement_id=uuid4(),
                created_at=STALE,
                updated_at=STALE,
            )
        )
        db_session.add(
            ChatAgentMemoryRevision(
                guild_id="111",
                content="## Who's here\nkai (id 7) builds firmware.",
                revision=3,
                notes_consumed=8,
                model_name="anthropic/claude-opus-4",
                created_at=STALE,
                updated_at=STALE,
            )
        )
        await db_session.flush()

        result = await run_retention_sweep(db_session, now=NOW)

        blob = (await db_session.execute(select(ChatAgentGuildMemory))).scalar_one()
        note = (await db_session.execute(select(ChatAgentMemoryNote))).scalar_one()
        revision = (
            await db_session.execute(select(ChatAgentMemoryRevision))
        ).scalar_one()
        reference = (await db_session.scalars(select(ProactiveFile))).one()
        assert (reference.path, reference.content) == ("old", "keep")
        assert blob.content.startswith("## Who's here")
        assert note.content.startswith("alice (id 1)")
        assert revision.content.startswith("## Who's here")
        assert result.total == 0


class TestSweepBehaviour:
    async def test_is_idempotent(self, db_session):
        db_session.add(_help_conversation(STALE))
        engagement = await _engagement(db_session, STALE)
        await _turn(db_session, engagement, STALE)
        await db_session.flush()

        first = await run_retention_sweep(db_session, now=NOW)
        second = await run_retention_sweep(db_session, now=NOW + timedelta(hours=1))

        assert first.total > 0
        assert second.total == 0

    async def test_reports_the_cutoff(self, db_session):
        result = await run_retention_sweep(db_session, now=NOW)
        assert result.cutoff == NOW - CONTENT_RETENTION_WINDOW

    async def test_empty_database_is_a_no_op(self, db_session):
        result = await run_retention_sweep(db_session, now=NOW)
        assert result.total == 0
        assert "nothing due" in str(result)


REPO_ROOT = Path(__file__).resolve().parents[2]
RETENTION_DOC = REPO_ROOT / "docs" / "data-retention.md"
EXTENSION_CATALOG = REPO_ROOT / "smarter_dev" / "extensions" / "catalog"

CHAT_MEMORY_TABLES = (
    "chat_agent_guild_memory",
    "chat_agent_memory_revisions",
    "chat_agent_memory_notes",
)
DERIVED_TEXT_COLUMNS = (
    "agent_output",
    "summary",
    "ai_context_summary",
    "bot_response",
    "response_content",
    "decision_reason",
)
RETENTION_WINDOW_HOURS = int(CONTENT_RETENTION_WINDOW.total_seconds() // 3600)
IN_FLIGHT_HOURS = int(IN_FLIGHT_MAX.total_seconds() // 3600)


HANDLER_LINT_MODULE = REPO_ROOT / "smarter_dev" / "web" / "handler_lint.py"


# -- the proactive history's recovery copy (#532) --------------------------------

# A history the proactive worker produced (note pair, thinking, a tool call and
# its return, two wakes); proactive-agent carries the same file and pins the same
# hexes. The oldest verbatim message is 2026-11-30 09:00 UTC.
WORKER_HISTORY = json.loads(
    (Path(__file__).parent.parent / "fixtures" / "proactive_worker_history_v1.json")
    .read_text()
)
WORKER_HISTORY_CHECKSUM = (
    "e14aa95fd6271ee4f90b457cc36808183f4863d4f16e0e4bdc819797a4ac77c7"
)
NOTE_PAIR_CHECKSUM = "09109bc7d760a797586cd87c5a945023f8c468d0e2f4fa9208a1684d2e6af6cb"
EMPTY_CHECKSUM = "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"
OLDEST = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)


async def _history_row(session, history, *, revision=7, guild_id="111"):
    session.add(
        ProactiveAgentHistory(
            guild_id=guild_id,
            revision=revision,
            history=history,
            checksum=proactive_history_checksum(history),
        )
    )
    await session.flush()


async def _history_rows(session):
    session.expire_all()
    return {
        row.guild_id: row
        for row in (await session.execute(select(ProactiveAgentHistory))).scalars()
    }


class TestProactiveHistoryScrub:
    def test_the_checksum_is_the_workers_on_a_history_it_produced(self):
        assert proactive_history_checksum(WORKER_HISTORY) == WORKER_HISTORY_CHECKSUM
        assert proactive_history_checksum(WORKER_HISTORY[:2]) == NOTE_PAIR_CHECKSUM
        assert proactive_history_checksum([]) == EMPTY_CHECKSUM
        # Non-ASCII is not escaped and key order does not matter.
        assert proactive_history_checksum([{"b": "é", "a": 1}]) == (
            proactive_history_checksum([{"a": 1, "b": "é"}])
        )
        assert '"é"' in json.dumps(["é"], ensure_ascii=False)

    def test_the_age_reader_reads_what_the_worker_writes(self):
        assert oldest_verbatim_at(WORKER_HISTORY) == OLDEST.timestamp()
        assert oldest_verbatim_at(WORKER_HISTORY[:2]) is None

    async def test_a_row_past_the_scrub_age_keeps_only_its_note_pair(
        self, db_session
    ):
        await _history_row(db_session, WORKER_HISTORY)

        result = await run_retention_sweep(
            db_session, now=OLDEST + PROACTIVE_HISTORY_SCRUB_AT + timedelta(minutes=1)
        )

        assert result.counts["proactive_agent_histories"] == 1
        row = (await _history_rows(db_session))["111"]
        assert row.history == WORKER_HISTORY[:2]
        assert "Miso" not in json.dumps(row.history)
        assert row.checksum == NOTE_PAIR_CHECKSUM
        assert row.revision == 8  # one up, never more: see the docstring
        assert row.schema_version == 1

    async def test_a_row_under_the_scrub_age_is_untouched(self, db_session):
        await _history_row(db_session, WORKER_HISTORY)

        result = await run_retention_sweep(
            db_session, now=OLDEST + PROACTIVE_HISTORY_SCRUB_AT - timedelta(minutes=1)
        )

        assert result.counts["proactive_agent_histories"] == 0
        row = (await _history_rows(db_session))["111"]
        assert row.history == WORKER_HISTORY
        assert (row.revision, row.checksum) == (7, WORKER_HISTORY_CHECKSUM)

    async def test_a_row_with_no_verbatim_message_is_untouched(self, db_session):
        await _history_row(db_session, WORKER_HISTORY[:2])
        await _history_row(db_session, [], guild_id="222")

        result = await run_retention_sweep(db_session, now=OLDEST + timedelta(days=30))

        assert result.counts["proactive_agent_histories"] == 0
        rows = await _history_rows(db_session)
        assert rows["111"].history == WORKER_HISTORY[:2]
        assert rows["111"].revision == rows["222"].revision == 7

    async def test_a_history_with_no_note_pair_is_scrubbed_to_nothing(
        self, db_session
    ):
        await _history_row(db_session, WORKER_HISTORY[2:])

        await run_retention_sweep(db_session, now=OLDEST + timedelta(hours=23))

        row = (await _history_rows(db_session))["111"]
        assert row.history == []
        assert row.checksum == EMPTY_CHECKSUM
        assert row.revision == 8

    async def test_only_the_old_guilds_row_is_scrubbed(self, db_session):
        await _history_row(db_session, WORKER_HISTORY, guild_id="111")
        newer = json.loads(json.dumps(WORKER_HISTORY).replace("2026-11-30T09", "2026-11-30T20"))
        await _history_row(db_session, newer, guild_id="222")

        result = await run_retention_sweep(db_session, now=OLDEST + timedelta(hours=23))

        assert result.counts["proactive_agent_histories"] == 1
        rows = await _history_rows(db_session)
        assert rows["111"].history == WORKER_HISTORY[:2]
        assert rows["222"].history == newer

    async def test_a_write_that_lands_first_wins_and_the_row_waits_for_next_hour(
        self, db_session
    ):
        """The update is conditional on the revision it read: a worker flush or
        a purge in between is not overwritten."""
        await _history_row(db_session, WORKER_HISTORY)
        newer = [*WORKER_HISTORY[:2], WORKER_HISTORY[4]]

        class Racing:
            def __init__(self, inner):
                self.inner, self.raced = inner, False

            async def execute(self, statement, *args, **kwargs):
                result = await self.inner.execute(statement, *args, **kwargs)
                if not self.raced:
                    self.raced = True
                    await self.inner.execute(
                        update(ProactiveAgentHistory).values(
                            revision=9,
                            history=newer,
                            checksum=proactive_history_checksum(newer),
                        )
                    )
                return result

        count = await retention.scrub_proactive_histories(
            Racing(db_session), OLDEST + timedelta(hours=23)
        )

        assert count == 0
        row = (await _history_rows(db_session))["111"]
        assert (row.revision, row.history) == (9, newer)

    async def test_the_scrub_runs_before_everything_that_can_run_long(
        self, db_session, monkeypatch
    ):
        order: list[str] = []
        real_scrub = retention.scrub_proactive_histories

        async def scrub(session, now):
            order.append("histories")
            return await real_scrub(session, now)

        async def redact(session, cutoff, now):
            order.append("redact")
            return 0

        monkeypatch.setattr(retention, "scrub_proactive_histories", scrub)
        monkeypatch.setattr(retention, "redact_bot_words", redact)

        await run_retention_sweep(db_session, now=NOW)

        assert order == ["histories", "redact"]

    def test_the_worst_case_age_of_a_verbatim_message_is_under_24_hours(self):
        """The arithmetic behind "at most 24 hours" for the Postgres copy (the
        worker's repo pins the same numbers for its side)."""
        debounce = timedelta(seconds=5)
        worker_fold_done = (
            AGENT_VERBATIM_AGE_FOLD_AT
            + PROACTIVE_IDLE_SWEEP_TICK
            + timedelta(seconds=120)  # the summary's bound
            + timedelta(seconds=600)  # a busy fence
            + debounce
        )
        assert AGENT_VERBATIM_AGE_FOLD_AT == timedelta(hours=21)
        assert PROACTIVE_HISTORY_SCRUB_AT == timedelta(hours=21, minutes=45)
        assert worker_fold_done < PROACTIVE_HISTORY_SCRUB_AT
        # One skipped run is budgeted: two periods, then the Job's whole life.
        skipped_runs = 1
        scrub_lands = (
            PROACTIVE_HISTORY_SCRUB_AT
            + (1 + skipped_runs) * RETENTION_SWEEP_PERIOD
            + RETENTION_JOB_DEADLINE
        )
        assert scrub_lands == timedelta(hours=23, minutes=55)
        assert scrub_lands < AGENT_VERBATIM_MAX_AGE
        assert AGENT_VERBATIM_MAX_AGE - scrub_lands >= timedelta(minutes=5)

    def test_the_cron_runs_hourly_and_cannot_overlap_itself(self):
        manifest = (
            Path(__file__).parent.parent.parent / "k8s" / "cron-retention-sweep.yaml"
        ).read_text()
        assert 'schedule: "0 * * * *"' in manifest
        assert RETENTION_SWEEP_PERIOD == timedelta(hours=1)
        assert "concurrencyPolicy: Forbid" in manifest

    def test_the_cron_ends_a_job_at_the_allowance_the_arithmetic_uses(self):
        """The 10 minutes in the 23 h 55 min sum is enforced, not assumed: the
        CronJob's ``activeDeadlineSeconds`` ends the Job at it, and it is far
        enough under the period that a Job never holds ``Forbid`` into the next
        tick."""
        manifest = (
            Path(__file__).parent.parent.parent / "k8s" / "cron-retention-sweep.yaml"
        ).read_text()
        found = re.search(r"^\s+activeDeadlineSeconds:\s*(\d+)\s*$", manifest, re.M)
        assert found is not None
        deadline = timedelta(seconds=int(found.group(1)))
        assert deadline == RETENTION_JOB_DEADLINE
        assert deadline < RETENTION_SWEEP_PERIOD


def states_hours(text: str, hours: int) -> bool:
    """Whether ``text`` states a duration of ``hours`` in either spelling.

    The number has to stand on its own: a doc that says "48 hours" does not
    thereby state 8 hours, so a constant that shrinks to a tail of a number
    already in the prose still fails its pin.
    """
    return re.search(rf"\b{hours}[ -]hours?\b", text) is not None


def table_row(doc: str, prefix: str) -> str:
    """The markdown table row of ``doc`` starting with ``prefix``."""
    row = next((line for line in doc.splitlines() if line.startswith(prefix)), None)
    assert row is not None, f"no table row starts with {prefix!r}"
    return row


def table_cells(row: str) -> list[str]:
    return [cell.strip() for cell in row.strip().strip("|").split("|")]


def paragraph_containing(doc: str, needle: str) -> str:
    block = next((block for block in doc.split("\n\n") if needle in block), None)
    assert block is not None, f"no paragraph contains {needle!r}"
    return block


def section(doc: str, heading: str) -> str:
    parts = doc.split(heading, 1)
    assert len(parts) == 2, f"no section headed {heading!r}"
    return parts[1].split("\n## ", 1)[0]


def modules_running_the_handler_lint() -> set[str]:
    """Repo-relative paths of the modules that call ``lint_script``."""
    return {
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "smarter_dev").rglob("*.py")
        if path != HANDLER_LINT_MODULE and "lint_script(" in path.read_text()
    }


@pytest.fixture(scope="module")
def retention_doc() -> str:
    return RETENTION_DOC.read_text()


@pytest.fixture(scope="module")
def module_docstring() -> str:
    return retention.__doc__ or ""


@pytest.fixture(scope="module")
def primitive_docstring() -> str:
    return message_content.__doc__ or ""


class TestDocumentedBehaviour:
    """The doc and the module docstring are the privileged-intent justification.

    Every assertion here reads its expected value out of the code, so a
    constant that moves without the prose moving with it fails the suite.
    """

    def test_documents_every_scrubbed_table(self, retention_doc):
        for table in SCRUBBERS:
            assert f"`{table}`" in retention_doc

    def test_documents_the_derived_text_the_sweep_still_owns(self, retention_doc):
        for column in DERIVED_TEXT_COLUMNS:
            assert f"`{column}`" in retention_doc

    def test_documents_the_tables_that_keep_their_text(self, retention_doc):
        for table in (*CHAT_MEMORY_TABLES, "proactive_agent_histories"):
            assert f"`{table}`" in retention_doc

    def test_states_the_placeholder_written_in_place_of_message_text(
        self, retention_doc
    ):
        assert MESSAGE_CONTENT_PLACEHOLDER in retention_doc
        assert "write time" in retention_doc

    def test_states_the_retention_window(self, retention_doc):
        assert states_hours(retention_doc, RETENTION_WINDOW_HOURS)

    def test_states_how_long_chat_working_history_keeps_verbatim_text(
        self, retention_doc
    ):
        chat_history_row = table_row(retention_doc, "| Chat agent working history")
        assert states_hours(chat_history_row, HISTORY_TTL_SECONDS // 3600)
        assert f"{KEEP_RECENT_CHARS:,}" in chat_history_row

    def test_states_that_the_chat_verbatim_tail_is_a_floor(self, retention_doc):
        """``KEEP_RECENT_CHARS`` is what is never folded, not a ceiling on the tail."""
        _, _, _, bound = table_cells(
            table_row(retention_doc, "| Chat agent working history")
        )
        assert "at most" not in bound
        assert "TTL is the bound" in bound

    def test_states_how_much_proactive_history_stays_verbatim(self, retention_doc):
        history_row = table_row(retention_doc, "| Proactive agent history")
        assert f"{COMPACTION_KEEP_MESSAGES} messages" in history_row

    def test_states_when_proactive_compaction_fires(self, retention_doc):
        """The trailing tail only bounds a history that compacted at all."""
        history_row = table_row(retention_doc, "| Proactive agent history")
        assert f"{HISTORY_TOKEN_LIMIT:,}" in history_row

    def test_states_the_proactive_idle_bound_and_its_tick(self, retention_doc):
        """#89, #532: summary only once the history is idle for the window,
        checked every tick; the doc's numbers are the constants'."""
        history_row = table_row(retention_doc, "| Proactive agent history")
        window_minutes = PROACTIVE_IDLE_WINDOW.total_seconds() / 60
        tick_minutes = PROACTIVE_IDLE_SWEEP_TICK.total_seconds() / 60
        assert window_minutes.is_integer() and tick_minutes.is_integer()
        assert (
            f"at most {int(window_minutes)} minutes, one {int(tick_minutes)}-minute "
            "tick, the fold's own model call (bounded at 2 minutes per model) and "
            "the wait on a running wake or purge after the last write"
        ) in history_row
        assert f"not been written for {int(window_minutes)} minutes" in history_row
        assert not re.search(
            rf"\b(?!{int(window_minutes)}\b)\d+ minutes idle", history_row
        )
        assert "PROACTIVE_IDLE_WINDOW" in history_row
        assert "PROACTIVE_IDLE_SWEEP_TICK" in history_row
        assert "no verbatim message" in history_row
        assert "proactive_agent_histories" in history_row

    def test_states_the_24_hour_cap_on_both_agents(self, retention_doc):
        """#532: no verbatim message outlives the cap, however busy."""
        cap_hours = int(AGENT_VERBATIM_MAX_AGE.total_seconds() // 3600)
        fold_at = AGENT_VERBATIM_AGE_FOLD_AT.total_seconds() / 3600
        assert fold_at == 21
        history_row = table_row(retention_doc, "| Proactive agent history")
        assert states_hours(history_row, cap_hours)
        assert "21 hours old (`AGENT_VERBATIM_AGE_FOLD_AT`" in history_row
        # The Postgres copy's backstop and the two stated exceptions.
        assert "scrub_proactive_histories" in history_row
        assert "PROACTIVE_HISTORY_SCRUB_AT" in history_row
        assert "21 hours 45 minutes" in history_row
        assert "23 hours 55 minutes" in history_row
        assert "not budgeted" not in history_row
        assert "`activeDeadlineSeconds` is 600" in history_row
        assert "While the proactive worker is down" in history_row or (
            "while the worker is down" in history_row
        )
        assert "first sweep after it starts" in history_row
        assert "There are two stated exceptions" in history_row
        assert "missing two runs in a row" in history_row
        assert "in every case" not in history_row
        assert "AGENT_VERBATIM_MAX_AGE" in history_row
        assert "a failed summary still drops the verbatim text" in history_row
        notice_row = table_row(
            retention_doc, "| Messages the AI assistant has read: at most 24 hours |"
        )
        assert "in every case" not in notice_row
        assert "21 hours old" in notice_row
        assert "PROACTIVE_HISTORY_SCRUB_AT" in notice_row
        chat_row = table_row(retention_doc, "| Chat agent working history")
        assert states_hours(chat_row, cap_hours)
        assert "CHAT_MEMORY_MAX_AGE_SECONDS" in chat_row

    def test_conversation_row_states_the_quiet_server_bound(self, retention_doc):
        """#89: the row quoting the notice carries its new bound, and says a
        purge does not restart the clock."""
        row = table_row(
            retention_doc,
            "| Messages the AI assistant has read: at most 24 hours |",
        )
        assert "A privacy purge's rewrite restarts neither clock" in row
        assert "The chat bot's conversations" not in retention_doc

    def test_states_unreadable_histories_are_deleted(self, retention_doc):
        history_row = table_row(retention_doc, "| Proactive agent history")
        assert "no longer parse is deleted when it reaches the idle point" in (
            history_row
        )
        assert "A privacy purge's rewrite keeps the clock where it was" in (
            history_row
        )

    def test_states_the_legacy_channel_histories_are_swept(self, retention_doc):
        """#89: every proactive history key is in the doc, the per-channel
        ones from before the guild key as deleted by the sweep."""
        history_row = table_row(retention_doc, "| Proactive agent history")
        assert "`proactive:{channel}:history`" in history_row
        assert "first sweep after it starts deletes every one" in history_row

    def test_names_each_place_with_no_age_bound(self, retention_doc):
        """The pending list is bounded now, blog ideas are dropped and the
        proactive history has its idle bound (#89); handler script memory is
        the gap left."""
        gaps = paragraph_containing(retention_doc, "One place has no age bound")
        assert "Handler script memory" in gaps
        assert "idle bound" in gaps
        assert "dropped the table" in gaps
        assert "pending" not in gaps

    def test_states_each_proactive_bound_in_one_place(self, retention_doc):
        """The table owns every bound; prose that restates one can drift from it."""
        assert retention_doc.count("folded into the agent's own memory note") == 1
        assert retention_doc.count("after its oldest envelope was written") == 1
        out_of_scope = section(retention_doc, "## What is out of scope, and why")
        assert "compaction" not in out_of_scope

    def test_the_rule_names_the_durable_copy_of_the_proactive_history(
        self, retention_doc
    ):
        """The carve-out cannot claim working history is Redis-only."""
        rule = section(retention_doc, "## The rule")
        assert "`proactive_agent_histories`" in rule

    def test_the_rule_leaves_the_enumeration_of_verbatim_text_to_the_table(
        self, retention_doc
    ):
        """The streams and the handler hand-off are not working history."""
        rule = section(retention_doc, "## The rule")
        assert "only place" not in rule

    def test_no_database_column_is_listed_as_keeping_verbatim_text(
        self, retention_doc
    ):
        """Provider bodies and script errors are written as the placeholder now."""
        survivors = section(
            retention_doc, "## Where verbatim message text still exists"
        )
        assert "| `chat_agent_errors" not in survivors
        assert "| `handler_runs.error`" not in survivors
        rule = section(retention_doc, "## The rule")
        assert "database columns" not in rule

    def test_states_the_handler_fire_hand_off_ttl(self, retention_doc):
        row = table_row(retention_doc, "| Handler fire hand-off")
        assert states_hours(row, FIRE_CONTEXT_TTL_SECONDS // 3600)
        assert "`skipped`" in row

    def test_states_that_handler_timer_payloads_are_not_bounded_by_us(
        self, retention_doc
    ):
        row = table_row(retention_doc, "| Handler timer payloads")
        assert "Until the timer fires" in row

    def test_states_the_worker_table_windows(self, retention_doc):
        days = WORKER_RETENTION.days
        for table in ("`worker_dead_letters`", "`worker_queue`"):
            assert f"{days} days" in table_row(retention_doc, f"| {table} |")
        events_row = table_row(retention_doc, "| `worker_events`")
        assert f"{days} days" in events_row
        assert "live work" in events_row
        assert "expiry" in table_row(retention_doc, "| `worker_state` |")

    def test_the_write_path_rows_name_what_retells_members(self, retention_doc):
        _, placeholdered, _ = table_cells(
            table_row(retention_doc, "| `chat_agent_compaction_events` |")
        )
        assert "`summary`" in placeholdered
        _, placeholdered, _ = table_cells(
            table_row(retention_doc, "| `chat_agent_errors` |")
        )
        assert "provider body" in placeholdered
        _, placeholdered, _ = table_cells(
            table_row(retention_doc, "| `handler_runs` |")
        )
        assert "error message" in placeholdered

    def test_the_chat_turn_write_row_names_everything_the_keep_list_keeps(
        self, retention_doc
    ):
        """Claiming to store less than the code stores is the wrong direction of error."""
        _, placeholdered, _ = table_cells(
            table_row(retention_doc, "| `chat_agent_turns` |")
        )
        assert "timestamp" in placeholdered
        assert "tool kind" in placeholdered
        assert "outcome" in placeholdered

    def test_the_chat_turn_write_row_describes_the_keep_list(self, retention_doc):
        """The row must describe what is kept, not a closed list of what is not."""
        _, placeholdered, _ = table_cells(
            table_row(retention_doc, "| `chat_agent_turns` |")
        )
        assert "except" in placeholdered
        assert "user-prompt" not in placeholdered
        assert "tool-return" not in placeholdered

    def test_the_chat_turn_write_row_states_that_model_reasoning_is_redacted(
        self, retention_doc
    ):
        """Reasoning can retell a member, so it is written as the placeholder."""
        _, placeholdered, as_sent = table_cells(
            table_row(retention_doc, "| `chat_agent_turns` |")
        )
        assert "reasoning" in placeholdered
        assert "reasoning" not in as_sent

    def test_the_help_conversation_write_row_describes_the_keep_list(
        self, retention_doc
    ):
        """Only a slash-command question is kept; every other type is redacted."""
        _, placeholdered, as_sent = table_cells(
            table_row(retention_doc, "| `help_conversations` |")
        )
        assert "except" in placeholdered
        assert "slash-command" in as_sent

    def test_states_that_the_proactive_streams_are_trimmed_by_age(self, retention_doc):
        assert "wake stream" in retention_doc
        assert "shadow stream" in retention_doc

    def test_states_the_shadow_stream_cap(self, retention_doc):
        assert f"{SHADOW_STREAM_MAX_ENTRIES:,}-entry" in retention_doc

    def test_states_the_pending_list_cap(self, retention_doc):
        """The survivors table owns the cap; nothing else in the doc restates it."""
        _, _, _, bound = table_cells(
            table_row(retention_doc, "| Proactive pending list")
        )
        assert f"{PENDING_LIMIT} envelopes" in bound
        assert states_hours(bound, RETENTION_WINDOW_HOURS)
        assert "`pending-dropped`" in bound
        assert "15 minutes" in bound
        assert retention_doc.count(f"{PENDING_LIMIT} envelopes") == 1

    def test_states_that_a_claimed_batch_is_bounded_from_its_oldest_envelope(
        self, retention_doc
    ):
        claimed_batch_row = table_row(retention_doc, "| A claimed proactive")
        assert "after its oldest envelope was written" in claimed_batch_row
        assert states_hours(claimed_batch_row, IN_FLIGHT_HOURS)

    def test_states_that_a_handler_run_stores_no_timer_payload(self, retention_doc):
        handler_run_row = table_row(retention_doc, "| `handler_runs` |")
        assert "`payload`" in handler_run_row

    def test_names_every_module_that_runs_the_handler_lint(self, retention_doc):
        lint_modules = modules_running_the_handler_lint()
        assert lint_modules, (
            "the doc claims the lint runs where scripts are produced; "
            "no module calls lint_script"
        )
        for module in lint_modules:
            assert module in retention_doc

    def test_states_that_moderation_auditing_uses_the_activity_audit_log(
        self, retention_doc
    ):
        assert "activity channel" in retention_doc
        assert "audit log" in retention_doc

    def test_states_that_prefix_commands_are_prohibited(self, retention_doc):
        assert "prefix command" in retention_doc
        assert "prohibited" in retention_doc

    def test_names_the_extensions_the_prohibition_removed(self, retention_doc):
        assert "`!sus`" in retention_doc
        assert "`disboard-bumping`" in retention_doc

    def test_the_named_removals_match_the_shipped_catalog(self):
        assert not (EXTENSION_CATALOG / "sus").exists()
        assert (EXTENSION_CATALOG / "disboard_bumping").exists()
        assert not (EXTENSION_CATALOG / "disboard_bumping" / "bump_commands.monty").exists()

    def test_module_docstring_states_the_write_time_placeholder(
        self, module_docstring
    ):
        assert MESSAGE_CONTENT_PLACEHOLDER in module_docstring
        assert "write time" in module_docstring

    def test_module_docstring_names_the_derived_text_the_sweep_owns(
        self, module_docstring
    ):
        for column in DERIVED_TEXT_COLUMNS:
            assert f"``{column}``" in module_docstring

    def test_module_docstring_keeps_the_memory_exemption(self, module_docstring):
        for table in CHAT_MEMORY_TABLES:
            assert f"``{table}``" in module_docstring

    def test_module_docstring_states_the_retention_window(self, module_docstring):
        assert states_hours(module_docstring, RETENTION_WINDOW_HOURS)

    def test_module_docstring_names_the_columns_it_only_back_fills(
        self, module_docstring
    ):
        assert "``chat_agent_errors.provider_body``" in module_docstring
        assert "``handler_runs.error``" in module_docstring
        assert "back-fill" in module_docstring

    def test_module_docstring_leaves_the_history_bounds_to_the_doc(
        self, module_docstring
    ):
        assert "docs/data-retention.md" in module_docstring
        assert not states_hours(module_docstring, HISTORY_TTL_SECONDS // 3600)
        assert f"{KEEP_RECENT_CHARS:,}" not in module_docstring
        assert "no key TTL" not in module_docstring
        assert f"{HISTORY_TOKEN_LIMIT:,}" not in module_docstring
        assert f"{COMPACTION_KEEP_MESSAGES} messages" not in module_docstring

    def test_primitive_docstring_leaves_the_verbatim_survivors_to_the_doc(
        self, primitive_docstring
    ):
        """One owner per bound: the primitive names none and points at the doc."""
        assert "docs/data-retention.md" in primitive_docstring
        assert "exactly two places" not in primitive_docstring
        assert not states_hours(primitive_docstring, HISTORY_TTL_SECONDS // 3600)
        assert f"{KEEP_RECENT_CHARS:,}" not in primitive_docstring
        assert f"{COMPACTION_KEEP_MESSAGES} messages" not in primitive_docstring


class TestMarkdownHelpers:
    """A renamed row, paragraph or heading must be named, not raise a bare error."""

    def test_table_row_returns_the_first_row_with_the_prefix(self):
        doc = "| a | 1 |\n| b | 2 |\n| b | 3 |"
        assert table_row(doc, "| b") == "| b | 2 |"

    def test_table_row_names_the_missing_prefix(self):
        with pytest.raises(AssertionError, match=re.escape("'| missing'")):
            table_row("| a | 1 |", "| missing")

    def test_paragraph_containing_returns_the_first_block_with_the_needle(self):
        doc = "first block\n\nsecond block with needle\n\nthird needle block"
        assert paragraph_containing(doc, "needle") == "second block with needle"

    def test_paragraph_containing_names_the_missing_needle(self):
        with pytest.raises(AssertionError, match=re.escape("'missing needle'")):
            paragraph_containing("one\n\ntwo", "missing needle")

    def test_section_returns_the_text_up_to_the_next_heading(self):
        doc = "intro\n## First\nbody\n## Second\nother"
        assert section(doc, "## First") == "\nbody"

    def test_section_names_the_missing_heading(self):
        with pytest.raises(AssertionError, match=re.escape("'## Missing'")):
            section("## First\nbody", "## Missing")


class TestStatesHours:
    """The pin itself: a number only counts when it stands on its own."""

    def test_matches_either_spelling(self):
        assert states_hours("refreshed on a 2-hour TTL", 2)
        assert states_hours("trimmed after 48 hours", 48)

    def test_rejects_a_number_that_only_ends_the_stated_one(self):
        assert not states_hours("trimmed after 48 hours", 8)

    def test_rejects_a_number_that_only_starts_the_stated_one(self):
        assert not states_hours("held for 480 hours", 48)
