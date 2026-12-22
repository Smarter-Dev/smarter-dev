"""Handler firing as a Skrift worker job (agent-worker tier).

A trigger (event dispatch or a scheduled time) enqueues ``HandlerFirePayload``;
this job loads the handler, runs its script under all the rails, writes a durable
:class:`~smarter_dev.web.models.HandlerRun`, and — for recurring schedules —
enqueues the next occurrence.

pydantic-ai and Monty are imported lazily inside the job, never at module
load. ``app.yaml`` lists this module under the worker ``imports`` block so the
web tier imports it to register the job type, and only the agent-worker should
pay for the inference stack — the same discipline as ``resources_jobs``. The
payload itself lives in ``handler_fire_payloads``; dispatch, the recurring
chain and the timer scheduler import it from there.
"""

from __future__ import annotations

import logging
from copy import deepcopy
from functools import partial
from uuid import UUID

from skrift.workers import RetryPolicy, WorkerContext, handler

from smarter_dev.shared.config import get_settings
from smarter_dev.shared.database import get_db_session_context
from smarter_dev.shared.qubit import posts_as_qubit
from smarter_dev.shared.redis_client import get_redis_client
from smarter_dev.web.handler_budget import HandlerBudget
from smarter_dev.web.handler_caps import (
    ERROR_NOTICE_WINDOW_SECONDS,
    TIMER_ARMING_WINDOW_SECONDS,
    WindowedLimiter,
    claim_fire_attempt,
    claim_handler_key,
    handler_key_claimed,
)
from smarter_dev.web.handler_emitter import DiscordEmitter
from smarter_dev.web.handler_fire_context import discard_fire_context
from smarter_dev.web.handler_fire_context import load_fire_context
from smarter_dev.web.handler_fire_payloads import HandlerFirePayload
from smarter_dev.web.handler_memory import persist_handler_memory
from smarter_dev.web.handler_notify import notify_handler_error
from smarter_dev.web.handler_trigger_authors import trigger_author_ids
from smarter_dev.web.handler_recurrence import RECURRING_CHAINS
from smarter_dev.web.handler_run_audit import EXPIRED_CONTEXT_ERROR
from smarter_dev.web.handler_run_audit import record_completed_run, record_skipped_run
from smarter_dev.web.handler_script_services import HandlerTimerScheduler
from smarter_dev.web.job_errors import redacted_job_errors
from smarter_dev.web.models import ChannelHandler

__all__ = ["HandlerFirePayload", "run_handler_fire"]

logger = logging.getLogger(__name__)

HANDLER_KIND = "standard"

_recurring_chain = RECURRING_CHAINS[HANDLER_KIND]


@handler(
    "handlers.fire",
    queue="agents",
    # Retries exist so a transient failure can't dead-letter a fire — which for
    # a recurring schedule ends the chain outright, since the running fire is
    # the only thing that enqueues its successor. Script side effects are made
    # at-most-once by the claim_fire_attempt marker below, so a retry can never
    # double-post. Backoff is generous: the failures worth retrying (a deploy
    # rolling, a DB blip) resolve on the order of tens of seconds.
    retry_policy=RetryPolicy(max_attempts=3, backoff_seconds=30.0, jitter_seconds=10.0),
    # A fire may spawn an agent that web-searches/reads; keep a generous claim.
    visibility_timeout=180.0,
)
async def run_handler_fire(payload: HandlerFirePayload, context: WorkerContext) -> dict:
    """Load, run, audit one handler firing; reschedule recurring schedules.

    An error leaves without its message text (``redacted_job_errors``): Skrift
    keeps it for 7 days, and the fire holds a member's message.
    """
    redis = get_redis_client()
    try:
        with redacted_job_errors():
            outcome = await _run_handler_fire(payload, context)
    except Exception:
        # A retry reads the hand-off again; only the last attempt deletes it.
        if context.job.attempt >= context.job.max_attempts:
            await discard_fire_context(redis, payload.context_ref)
        raise
    await discard_fire_context(redis, payload.context_ref)
    return outcome


async def _run_handler_fire(payload: HandlerFirePayload, context: WorkerContext) -> dict:
    settings = get_settings()
    if not settings.handlers_enabled:
        return {"status": "disabled"}

    handler_id = UUID(payload.handler_id)
    async with get_db_session_context() as session:
        record = await session.get(ChannelHandler, handler_id)
        if record is None or not record.enabled:
            # Missing/disabled also breaks any recurring schedule chain.
            return {"status": "missing"}
        script = record.script
        channel_id = record.channel_id
        guild_id = record.guild_id
        trigger_type = record.trigger_type
        handler_settings = dict(record.settings or {})
        memory = dict(record.memory or {})

    # Lazy: these pull pydantic-ai / Monty, kept out of web-tier import.
    from smarter_dev.web.handler_agent import GatherUsage
    from smarter_dev.web.handler_agent import gathering_agent_for
    from smarter_dev.web.handler_runtime import run_handler_script

    budget = HandlerBudget()
    # The emitter carries the fire's guild so list_threads() can hit the
    # guild-scoped active-threads endpoint; without it the URL is malformed.
    redis = get_redis_client()
    # A handler has one sender: its own channel decides, also for the threads it
    # posts in, though a test channel's threads are not listed themselves.
    emitter = DiscordEmitter(
        bot_token=settings.discord_bot_token,
        guild_id=guild_id,
        redis=redis,
        sends_as_qubit=posts_as_qubit(channel_id),
    )
    limiter = WindowedLimiter(redis=redis)
    # The timer limiter is a separate 3600s window (self.limiter is fixed at 60s).
    timer_limiter = WindowedLimiter(
        redis=redis, window_seconds=TIMER_ARMING_WINDOW_SECONDS
    )
    timer_scheduler = HandlerTimerScheduler(
        chain=_recurring_chain,
        handler_id=str(handler_id),
        chain_depth=payload.chain_depth,
    )

    # The payload carries the redacted context; the script runs against the
    # verbatim one dispatch handed off in Redis. Gone means the fire waited
    # past the hand-off, and a script given the placeholder could act on it.
    trigger_context = await load_fire_context(
        redis, payload.trigger_context, payload.context_ref
    )
    if trigger_context is None:
        logger.warning(
            "handler fire job %s found its trigger context expired; skipping",
            context.job.id,
        )
        async with get_db_session_context() as session:
            record_skipped_run(
                session,
                handler_id=handler_id,
                handler_kind=HANDLER_KIND,
                trigger_context=payload.trigger_context,
                error=EXPIRED_CONTEXT_ERROR,
            )
            await session.commit()
        return {"status": "skipped"}
    # Snapshot: the script is handed this same dict and may write into it.
    # What may be KEPT of it is handler_run_audit's call, not this job's.
    trigger_context_at_fire = deepcopy(trigger_context)

    # At-most-once side effects across retries. Claimed as late as possible —
    # everything above (the lazy import, the record load, emitter setup) is
    # side-effect free, so a failure there leaves the claim unset and the retry
    # runs the fire properly.
    if not await claim_fire_attempt(redis, context.job.id):
        logger.warning(
            "handler fire job %s retried after an earlier attempt already entered "
            "the script; skipping execution so emits aren't duplicated",
            context.job.id,
        )
        async with get_db_session_context() as session:
            record_skipped_run(
                session,
                handler_id=handler_id,
                handler_kind=HANDLER_KIND,
                trigger_context=trigger_context_at_fire,
            )
            await session.commit()
        await _recurring_chain.rearm_after_fire(
            handler_id=handler_id,
            trigger_type=trigger_type,
            trigger_context=payload.trigger_context,
            handler_settings=handler_settings,
            fire_job_id=context.job.id,
        )
        return {"status": "skipped"}

    # The script-facing `claim(key, ttl)`: SET NX EX with the handler id bound
    # host-side, so a raw script key is namespaced per handler and one handler's
    # claims can never suppress another's. This is what dedupes CONCURRENT fires
    # (memory_* can't — it's read at fire start and written at fire end).
    claimer = partial(claim_handler_key, redis, str(handler_id))
    claim_reader = partial(handler_key_claimed, redis, str(handler_id))

    result = await run_handler_script(
        script,
        trigger_context,
        channel_id=channel_id,
        guild_id=guild_id,
        emitter=emitter,
        limiter=limiter,
        agent_runner=gathering_agent_for(
            trigger_context,
            get_db_session_context,
            usage=GatherUsage(
                session_factory=get_db_session_context,
                job_id=str(context.job.id),
                handler_id=str(handler_id),
                handler_kind=HANDLER_KIND,
                guild_id=guild_id,
                channel_id=channel_id,
            ),
        ),
        handler_id=str(handler_id),
        timer_scheduler=timer_scheduler.schedule_timer,
        claimer=claimer,
        claim_reader=claim_reader,
        timer_limiter=timer_limiter,
        budget=budget,
        memory=memory,
    )

    async with get_db_session_context() as session:
        record_completed_run(
            session,
            handler_id=handler_id,
            handler_kind=HANDLER_KIND,
            trigger_context=trigger_context_at_fire,
            result=result,
        )
        await persist_handler_memory(
            session,
            ChannelHandler,
            handler_id,
            result.memory,
            changed=result.memory_changed,
            trigger_author_ids=trigger_author_ids(trigger_context_at_fire),
        )
        await session.commit()

    # On an error (not a cap breach), tell the channel so it can be fixed.
    if result.outcome == "error":
        await notify_handler_error(
            emitter=emitter,
            limiter=WindowedLimiter(
                redis=redis, window_seconds=ERROR_NOTICE_WINDOW_SECONDS
            ),
            handler_id=str(handler_id),
            channel_id=channel_id,
            error=result.error,
        )

    await _recurring_chain.rearm_after_fire(
        handler_id=handler_id,
        trigger_type=trigger_type,
        trigger_context=payload.trigger_context,
        handler_settings=handler_settings,
        fire_job_id=context.job.id,
    )

    return {"status": result.outcome, "cap": result.cap}
