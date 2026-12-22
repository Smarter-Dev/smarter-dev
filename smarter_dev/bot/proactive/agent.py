"""Pass 2: the Kimi K3 chat agent — tools, budget, persistent history.

The agent keeps its conversation history across wakes (compacted around
100k tokens); the watcher is stateless, so the TTL'd set_watch_instruction
tool is the agent's only way to make sure a relevant follow-up wakes it
again. set_monitoring_mode lets it flip an enabled channel between fast
active ingest and the 15-minute passive sweep.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Awaitable
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from inspect import isawaitable
from pathlib import Path

from pydantic_ai import Agent
from pydantic_ai import RunContext
from pydantic_ai import ToolReturn
from pydantic_ai.capabilities import ProcessHistory
from pydantic_ai.messages import ModelMessage
from pydantic_ai.messages import ModelMessagesTypeAdapter
from pydantic_ai.messages import ModelRequest
from pydantic_ai.messages import ModelResponse
from pydantic_ai.messages import TextPart
from pydantic_ai.messages import UserPromptPart
from pydantic_ai.models import Model

from smarter_dev.bot.agents.response_fitting import SUMMARIZE_THRESHOLD
from smarter_dev.bot.privacy.addressed import identities_for
from smarter_dev.bot.privacy.attribution import ATTRIBUTION_MARK
from smarter_dev.bot.privacy.attribution import MEMORY_NOTE_PREFIX
from smarter_dev.bot.privacy.attribution import proactive_history_attributed
from smarter_dev.bot.privacy.gate import MEMBER_MESSAGE_TOOLS
from smarter_dev.bot.privacy.gate import blank_proactive_messages
from smarter_dev.bot.privacy.gate import checked_ledgered_text
from smarter_dev.bot.proactive.channel_labels import CHANNEL_LIST_TITLE
from smarter_dev.bot.proactive.channel_labels import channel_list_line
from smarter_dev.bot.proactive.environment import ChannelEnvironment
from smarter_dev.bot.proactive.environment import InstructionStore
from smarter_dev.bot.proactive.environment import WakeActions
from smarter_dev.bot.proactive.message_privacy import LedgeredText
from smarter_dev.bot.proactive.timestamps import utc_timestamp
from smarter_dev.bot.proactive.types import ProposedReaction
from smarter_dev.bot.proactive.types import ProposedResponse
from smarter_dev.bot.proactive.watcher import merge_usage
from smarter_dev.bot.proactive.watcher import meter_model
from smarter_dev.bot.proactive.watcher import meter_usage_dict
from smarter_dev.bot.proactive.watcher import new_messages
from smarter_dev.bot.proactive.watcher import usage_dict
from smarter_dev.shared.claude_thinking import drop_other_models_claude_thinking
from smarter_dev.shared.claude_thinking import strip_claude_thinking
from smarter_dev.shared.claude_thinking import without_thinking
from smarter_dev.shared.exception_logging import log_exception
from smarter_dev.shared.model_router import RejectSchemaFailure
from smarter_dev.shared.usage_meter import UsageMeter

TOOL_CALL_LIMIT = 8
MAX_SENDS_PER_WAKE = 2
logger = logging.getLogger(__name__)

HISTORY_TOKEN_LIMIT = 100_000
# After compaction, keep roughly this many trailing messages verbatim.
COMPACTION_KEEP_MESSAGES = 8

BUDGET_EXHAUSTED = "Tool budget exhausted — wrap up with your final note now."
# Discord caps messages at 2000 chars; dispatch splits anything up to
# SUMMARIZE_THRESHOLD into two messages. Above that the send tools refuse so
# the agent rewrites with its own context still in hand — the in-loop
# equivalent of the chat bot's shorten re-run, at no extra model call.
TOO_LONG_TEMPLATE = (
    "That message is too long to send: {length} characters, and anything over "
    "{limit} can't be delivered. Rewrite it under 1500 characters — keep the "
    "essential answer and any load-bearing code or links — then send again."
)

# Stated in the system prompt so the agent can reason about its own cadence;
# keep in sync with windows.PASSIVE_SECONDS and the plugin's active window.
PASSIVE_SWEEP_MINUTES = 15
ACTIVE_WINDOW_MINUTES = 10
MONITORING_MODES = ("active", "passive")


@dataclass
class ToolBudget:
    limit: int = TOOL_CALL_LIMIT
    used: int = 0

    def try_spend(self) -> bool:
        if self.used >= self.limit:
            return False
        self.used += 1
        return True


@dataclass(kw_only=True)
class AgentDeps:
    actions: WakeActions
    skim_transcript: Callable[[str], Awaitable[str]]
    budget: ToolBudget
    enabled_channels: dict[str, str] = field(default_factory=dict)
    channel_envs: (
        Callable[[str], ChannelEnvironment | Awaitable[ChannelEnvironment]]
        | dict[str, ChannelEnvironment]
        | None
    ) = None
    instruction_stores: dict[str, InstructionStore] = field(
        default_factory=dict
    )
    # Transitional aliases keep the still-single-channel plugin and replay
    # harness constructible until the guild runtime lands.
    env: ChannelEnvironment | None = None
    instruction_store: InstructionStore | None = None
    # Live runtimes inject a callable(channel_id, mode, minutes) ->
    # confirmation string; None means mode control is unavailable (replay
    # evals).
    request_mode: Callable[[str, str, int], str] | None = None
    # Drains the channel's notification queue mid-run (rendered text, marks
    # the covered messages consumed); None means nothing queues mid-run.
    # The guild consumer's is async: it reads a forum post's own settings
    # before letting the agent act there (#248).
    drain_notifications: (
        Callable[[], str | LedgeredText | Awaitable[str | LedgeredText]] | None
    ) = None
    # The wake brief's ledger (message_privacy), stored on the brief's model
    # request so every later read of the history checks it message by
    # message. None for a brief built without one (read the strict way).
    brief_ledger: LedgeredText | None = None
    # Environments already resolved from a callable provider this wake; in
    # production the provider hits Discord REST, so each channel is fetched
    # at most once no matter how many tools read it.
    resolved_channel_envs: dict[str, ChannelEnvironment] = field(
        default_factory=dict, init=False, repr=False
    )

    def __post_init__(self) -> None:
        if (
            self.env is not None or self.instruction_store is not None
        ) and not self.enabled_channels:
            raise ValueError(
                "enabled_channels is required with legacy env or "
                "instruction_store"
            )
        if (
            self.env is not None or self.instruction_store is not None
        ) and len(self.enabled_channels) != 1:
            raise ValueError(
                "legacy env or instruction_store requires exactly one "
                "enabled channel"
            )
        legacy_channel_id = next(iter(self.enabled_channels), "")
        if self.env is not None and self.channel_envs is None:
            self.channel_envs = {legacy_channel_id: self.env}
        if self.instruction_store is not None and not self.instruction_stores:
            self.instruction_stores = {
                legacy_channel_id: self.instruction_store
            }
        if self.env is None and isinstance(self.channel_envs, dict):
            self.env = next(iter(self.channel_envs.values()), None)
        if self.instruction_store is None:
            self.instruction_store = next(
                iter(self.instruction_stores.values()), None
            )

    async def channel_env(self, channel_id: str) -> ChannelEnvironment:
        return await fetch_channel_env(
            self.channel_envs, channel_id, self.resolved_channel_envs
        )

    def channel_instruction_store(self, channel_id: str) -> InstructionStore:
        return self.instruction_stores[channel_id]


async def fetch_channel_env(
    channel_envs: (
        Callable[[str], ChannelEnvironment | Awaitable[ChannelEnvironment]]
        | dict[str, ChannelEnvironment]
        | None
    ),
    channel_id: str,
    resolved_channel_envs: dict[str, ChannelEnvironment],
) -> ChannelEnvironment:
    if not callable(channel_envs):
        if channel_envs is None:
            raise KeyError(channel_id)
        return channel_envs[channel_id]
    if channel_id not in resolved_channel_envs:
        fetched = channel_envs(channel_id)
        if isawaitable(fetched):
            fetched = await fetched
        resolved_channel_envs[channel_id] = fetched
    return resolved_channel_envs[channel_id]


def disabled_channel_error(deps: AgentDeps, channel_id: str) -> str | None:
    if channel_id not in deps.enabled_channels:
        return f"Channel {channel_id} is not enabled for the proactive bot."
    return None


# Condensed operating rules — the full rationale lives in
# scripts/proactive_eval/response-policy.md; keep the two in sync.
OPERATING_POLICY_BRIEF = (
    Path(__file__).parent / "prompts" / "agent_operating_policy_brief.md"
).read_text(encoding="utf-8")

AGENT_SYSTEM_PROMPT = (
    Path(__file__).parent / "prompts" / "agent_agent_system_prompt.md"
).read_text(encoding="utf-8")


def tool_errors_returned(tool_function):
    """Timestamp every tool result and turn crashes into actionable feedback.

    An uncaught tool exception would abort the whole wake; the agent can
    usually correct course (wrong id, transient API failure) if it is told
    what went wrong instead.
    """

    reads_member_messages = tool_function.__name__ in MEMBER_MESSAGE_TOOLS

    @functools.wraps(tool_function)
    async def guarded_tool(ctx, *args, **kwargs):
        try:
            result = await tool_function(ctx, *args, **kwargs)
        except Exception as error:  # noqa: BLE001 — surfaced to the agent
            log_exception(logger, "proactive tool %s failed", tool_function.__name__)
            failure = (
                f"Tool {tool_function.__name__} failed: "
                f"{type(error).__name__}: {error}. Adjust your approach or "
                "try another tool."
            )
            # A member-message tool's text without a ledger is withheld
            # while anyone is restricted; this one quotes no message.
            result = LedgeredText.plain(failure) if reads_member_messages else failure
        completed_at = utc_timestamp(datetime.now(UTC))
        if isinstance(result, LedgeredText):
            # Checked now, after any await in the tool: a member who changed
            # their choice while the tool ran (or since the channel copy
            # was cached) is read by the choice they hold now. The ledger
            # rides on the tool return's own metadata, so the stored history
            # keeps it (message_privacy).
            stamped = checked_ledgered_text(
                LedgeredText.plain(f"[tool_completed_at={completed_at}]") + result
            )
            return ToolReturn(return_value=stamped.text, metadata=stamped.metadata())
        if isinstance(result, str):
            return f"[tool_completed_at={completed_at}]\n{result}"
        return {"tool_completed_at": completed_at, "result": result}

    return guarded_tool


def with_brief_ledger(
    messages: list[ModelMessage], brief: str, brief_ledger: LedgeredText
) -> list[ModelMessage]:
    """The wake's messages with the brief's ledger on the request that
    carries it, so the stored history is checked message by message.

    A ledger whose text differs from the brief describes something else;
    the request is left without one and read the strict way.
    """
    if brief_ledger.text != brief:
        return messages
    for message_index, message in enumerate(messages):
        if not isinstance(message, ModelRequest):
            continue
        for part_index, part in enumerate(message.parts):
            if isinstance(part, UserPromptPart) and part.content == brief:
                ledgered_request = replace(
                    message,
                    metadata={
                        **(message.metadata or {}),
                        **brief_ledger.request_metadata(part_index),
                    },
                )
                return [
                    *messages[:message_index],
                    ledgered_request,
                    *messages[message_index + 1 :],
                ]
    return messages


async def history_by_current_choices(
    ctx: RunContext[AgentDeps], messages: list[ModelMessage]
) -> list[ModelMessage]:
    """The run's history checked against the current list before each model
    request (a history processor).

    A tool return read earlier in this wake, and the brief, are read by the
    choice each member holds now, not the one they held when it was built.
    The brief's ledger is attached first, so its lines are checked message
    by message instead of the strict way.
    """
    brief_ledger = ctx.deps.brief_ledger if ctx.deps is not None else None
    if brief_ledger is not None:
        messages = with_brief_ledger(messages, brief_ledger.text, brief_ledger)
    return blank_proactive_messages(messages)


def render_channel_list(enabled_channels: dict[str, str]) -> str:
    if not enabled_channels:
        return "You are not enabled in any channels."
    lines = "\n".join(
        channel_list_line(channel_id, channel_name)
        for channel_id, channel_name in enabled_channels.items()
    )
    return f"{CHANNEL_LIST_TITLE}\n{lines}"


def build_agent_system_prompt(
    *,
    bot_display_name: str,
    bot_user_id: str,
    channel_name: str,
    guild_name: str,
    response_policy: str | None = None,
) -> str:
    identity = identities_for(bot_user_id).for_prompt(bot_display_name)
    return AGENT_SYSTEM_PROMPT.format(
        bot_display_name=identity.name,
        bot_user_id=identity.user_id,
        identity_note=identity.note,
        channel_name=channel_name,
        guild_name=guild_name,
        max_sends=MAX_SENDS_PER_WAKE,
        passive_minutes=PASSIVE_SWEEP_MINUTES,
        active_minutes=ACTIVE_WINDOW_MINUTES,
        response_policy=response_policy or OPERATING_POLICY_BRIEF,
    )


GUILD_AGENT_SYSTEM_PROMPT = (
    Path(__file__).parent / "prompts" / "agent_guild_agent_system_prompt.md"
).read_text(encoding="utf-8")


def build_guild_agent_system_prompt(
    *, bot_display_name: str, bot_user_id: str, guild_name: str
) -> str:
    identity = identities_for(bot_user_id).for_prompt(bot_display_name)
    return GUILD_AGENT_SYSTEM_PROMPT.format(
        bot_display_name=identity.name,
        bot_user_id=identity.user_id,
        identity_note=identity.note,
        guild_name=guild_name,
        max_sends=MAX_SENDS_PER_WAKE,
        response_policy=OPERATING_POLICY_BRIEF,
    )


def build_kimi_agent(
    model: Model | str,
    *,
    system_prompt: str,
    extra_tools: list = (),
    deps_type: type = AgentDeps,
) -> Agent:
    agent = Agent(
        model,
        deps_type=deps_type,
        output_type=str,
        system_prompt=system_prompt,
        capabilities=[ProcessHistory(history_by_current_choices), RejectSchemaFailure()],
    )

    @agent.tool
    @tool_errors_returned
    async def lookup_message(
        ctx: RunContext[AgentDeps], channel_id: str, message_id: str
    ) -> LedgeredText:
        """Fetch one channel message verbatim by its message id."""
        if error := disabled_channel_error(ctx.deps, channel_id):
            return LedgeredText.plain(error)
        if not ctx.deps.budget.try_spend():
            return LedgeredText.plain(BUDGET_EXHAUSTED)
        env = await ctx.deps.channel_env(channel_id)
        message = env.lookup(message_id)
        if message is None:
            return LedgeredText.plain(f"No message with id {message_id} is visible.")
        return env.render_ledgered([message])

    @agent.tool
    @tool_errors_returned
    async def channel_history(
        ctx: RunContext[AgentDeps],
        channel_id: str,
        limit: int = 20,
        before_message_id: str | None = None,
    ) -> LedgeredText:
        """Pull the last `limit` channel messages, optionally before a given
        message id."""
        if error := disabled_channel_error(ctx.deps, channel_id):
            return LedgeredText.plain(error)
        if not ctx.deps.budget.try_spend():
            return LedgeredText.plain(BUDGET_EXHAUSTED)
        env = await ctx.deps.channel_env(channel_id)
        return env.render_ledgered(env.history(limit, before_id=before_message_id))

    @agent.tool
    @tool_errors_returned
    async def skim_messages(
        ctx: RunContext[AgentDeps],
        channel_id: str,
        around_message_id: str,
        radius: int = 40,
    ) -> LedgeredText:
        """Have the fast watcher model skim the messages around an id,
        returning a summary with verbatim snippets and message/user ids."""
        if error := disabled_channel_error(ctx.deps, channel_id):
            return LedgeredText.plain(error)
        if not ctx.deps.budget.try_spend():
            return LedgeredText.plain(BUDGET_EXHAUSTED)
        env = await ctx.deps.channel_env(channel_id)
        messages = env.slice_around(around_message_id, radius=radius)
        if not messages:
            return LedgeredText.plain(f"No message with id {around_message_id} is visible.")
        # The skim model reads only what the current list allows; its
        # summary may draw on any message it read.
        transcript = checked_ledgered_text(env.render_ledgered(messages))
        summary = await ctx.deps.skim_transcript(transcript.text)
        return LedgeredText.from_parts([(summary, transcript.message_facts())])

    @agent.tool
    @tool_errors_returned
    async def send_channel_message(
        ctx: RunContext[AgentDeps], channel_id: str, content: str
    ) -> str:
        """Send a standalone message to the channel."""
        if error := disabled_channel_error(ctx.deps, channel_id):
            return error
        if not ctx.deps.budget.try_spend():
            return BUDGET_EXHAUSTED
        if len(ctx.deps.actions.sent) >= MAX_SENDS_PER_WAKE:
            return f"Send limit of {MAX_SENDS_PER_WAKE} per wake reached."
        if len(content) > SUMMARIZE_THRESHOLD:
            return TOO_LONG_TEMPLATE.format(
                length=len(content), limit=SUMMARIZE_THRESHOLD
            )
        ctx.deps.actions.sent.append(
            ProposedResponse(
                reply_to_id=None, content=content, channel_id=channel_id
            )
        )
        return "Message sent."

    @agent.tool
    @tool_errors_returned
    async def reply_to_message(
        ctx: RunContext[AgentDeps],
        channel_id: str,
        message_id: str,
        content: str,
    ) -> str:
        """Reply to a specific channel message by id."""
        if error := disabled_channel_error(ctx.deps, channel_id):
            return error
        if not ctx.deps.budget.try_spend():
            return BUDGET_EXHAUSTED
        if len(ctx.deps.actions.sent) >= MAX_SENDS_PER_WAKE:
            return f"Send limit of {MAX_SENDS_PER_WAKE} per wake reached."
        if (await ctx.deps.channel_env(channel_id)).lookup(message_id) is None:
            return f"No message with id {message_id} is visible."
        if len(content) > SUMMARIZE_THRESHOLD:
            return TOO_LONG_TEMPLATE.format(
                length=len(content), limit=SUMMARIZE_THRESHOLD
            )
        ctx.deps.actions.sent.append(
            ProposedResponse(
                reply_to_id=message_id,
                content=content,
                channel_id=channel_id,
            )
        )
        return "Reply sent."

    @agent.tool
    @tool_errors_returned
    async def react_to_message(
        ctx: RunContext[AgentDeps],
        channel_id: str,
        message_id: str,
        emoji: str,
    ) -> str:
        """Add an emoji reaction to a channel message."""
        if error := disabled_channel_error(ctx.deps, channel_id):
            return error
        if not ctx.deps.budget.try_spend():
            return BUDGET_EXHAUSTED
        if (await ctx.deps.channel_env(channel_id)).lookup(message_id) is None:
            return f"No message with id {message_id} is visible."
        ctx.deps.actions.reactions.append(
            ProposedReaction(
                message_id=message_id, emoji=emoji, channel_id=channel_id
            )
        )
        return "Reaction added."

    @agent.tool
    @tool_errors_returned
    async def set_watch_instruction(
        ctx: RunContext[AgentDeps],
        channel_id: str,
        instruction: str,
        ttl_minutes: int = 60,
    ) -> str:
        """Add a TTL'd wake criterion for the stateless watcher (e.g. "watch
        for tech news questions", 60 minutes). The only way a follow-up gets
        watched for."""
        if error := disabled_channel_error(ctx.deps, channel_id):
            return error
        if not ctx.deps.budget.try_spend():
            return BUDGET_EXHAUSTED
        try:
            entry = ctx.deps.channel_instruction_store(channel_id).set_instruction(
                instruction, ttl_seconds=max(1, ttl_minutes) * 60
            )
        except ValueError as error:
            return str(error)
        return (
            f"Watch instruction {entry.instruction_id} set, expires "
            f"{entry.expires_at:%H:%M} UTC."
        )

    @agent.tool
    @tool_errors_returned
    async def clear_watch_instruction(
        ctx: RunContext[AgentDeps], channel_id: str, instruction_id: str
    ) -> str:
        """Remove one of your watch instructions by its id (e.g. "w1")."""
        if error := disabled_channel_error(ctx.deps, channel_id):
            return error
        if not ctx.deps.budget.try_spend():
            return BUDGET_EXHAUSTED
        store = ctx.deps.channel_instruction_store(channel_id)
        if store.clear_instruction(instruction_id):
            return f"Watch instruction {instruction_id} cleared."
        return f"No watch instruction with id {instruction_id}."

    @agent.tool
    @tool_errors_returned
    async def list_watch_instructions(
        ctx: RunContext[AgentDeps], channel_id: str
    ) -> str:
        """List your active watch instructions with their ids and expiries."""
        if error := disabled_channel_error(ctx.deps, channel_id):
            return error
        if not ctx.deps.budget.try_spend():
            return BUDGET_EXHAUSTED
        entries = ctx.deps.channel_instruction_store(channel_id).entries
        if not entries:
            return "No active watch instructions."
        return "\n".join(
            f"{e.instruction_id}: {e.text} (expires {e.expires_at:%H:%M} UTC)"
            for e in entries
        )

    @agent.tool
    @tool_errors_returned
    async def read_notifications(ctx: RunContext[AgentDeps]) -> str | LedgeredText:
        """Read notifications that queued while you've been working: new
        mentions verbatim, other new messages as grouped summaries. Free —
        never spends your tool budget. Check before you finish a wake."""
        if ctx.deps.drain_notifications is None:
            return LedgeredText.plain("No new notifications.")
        drained = ctx.deps.drain_notifications()
        if isawaitable(drained):
            drained = await drained
        return drained

    @agent.tool
    @tool_errors_returned
    async def set_monitoring_mode(
        ctx: RunContext[AgentDeps],
        channel_id: str,
        mode: str,
        minutes: int = 10,
    ) -> str:
        """Switch one enabled channel between active (fast ingest) and
        passive (15-minute batch review) monitoring for the given duration.
        Jev uses its fixed 10-message / 5-minute / 10-minute schedule in
        either mode, so this control reports that timing instead."""
        if error := disabled_channel_error(ctx.deps, channel_id):
            return error
        if not ctx.deps.budget.try_spend():
            return BUDGET_EXHAUSTED
        if mode not in MONITORING_MODES:
            return f"Unknown mode {mode!r}; use one of {MONITORING_MODES}."
        if ctx.deps.request_mode is None:
            return "Mode control is unavailable in this environment."
        return ctx.deps.request_mode(channel_id, mode, minutes)

    @agent.tool
    @tool_errors_returned
    async def list_channels(ctx: RunContext[AgentDeps]) -> str:
        """List every channel you are enabled in, with its channel_id. Free —
        never spends your tool budget."""
        return render_channel_list(ctx.deps.enabled_channels)

    # Parity tools (web search, code run, …) register here; in replay evals
    # the Discord/API-bound ones are stubbed by the caller.
    for tool_function in extra_tools:
        agent.tool(tool_errors_returned(tool_function))

    return agent


def estimated_history_tokens(history: list[ModelMessage]) -> int:
    if not history:
        return 0
    return len(ModelMessagesTypeAdapter.dump_json(history)) // 4


COMPACTION_PROMPT = (
    Path(__file__).parent / "prompts" / "agent_compaction_prompt.md"
).read_text(encoding="utf-8")


async def self_compaction_summary(
    model: Model | str, messages: list[ModelMessage]
) -> tuple[str, dict]:
    """The agent's own carry-forward memory, written by its own model.

    The transcript being folded rides as message history, so the model
    decides what its future self most needs to keep.
    """
    compaction_agent = Agent(model, output_type=str)
    # This request has no tools, so no thinking block signed with the agent's
    # tool set would match it: none is sent, from any provider, and a turn
    # that held only thinking goes with it. It is also one request whose
    # prefix no later request shares, so a message cache breakpoint would only
    # bill the folded transcript at Claude's 1-hour write rate.
    result = await compaction_agent.run(
        COMPACTION_PROMPT,
        message_history=without_thinking(messages),
        model_settings={"anthropic_cache_messages": False},
    )
    return result.output, usage_dict(result.usage, new_messages(result))


async def compact_agent_history(
    history: list[ModelMessage],
    *,
    token_limit: int,
    summarize: Callable[[list[ModelMessage]], Awaitable[str]],
    keep_messages: int = COMPACTION_KEEP_MESSAGES,
) -> list[ModelMessage]:
    """Fold old wakes into a summary once the history outgrows the limit.

    The kept tail always starts at a ModelRequest so the sequence stays
    valid for the API.
    """
    if estimated_history_tokens(history) <= token_limit:
        return history
    cut = max(0, len(history) - keep_messages)
    while cut < len(history) and not isinstance(history[cut], ModelRequest):
        cut += 1
    old, tail = history[:cut], history[cut:]
    if not old:
        return history
    summary = await summarize(old)
    # A note written from attributed input is attributed too; one written
    # from pre-attribution lines (or an unmarked note) never is.
    attributed = proactive_history_attributed(old)
    # The kept tail's Claude thinking was signed with the folded turns in its
    # prefix; behind the note it would no longer match.
    return [
        *memory_note_pair(summary, attributed=attributed),
        *strip_claude_thinking(tail),
    ]


async def fold_whole_history(
    history: list[ModelMessage],
    *,
    summarize: Callable[[list[ModelMessage]], Awaitable[str]],
) -> list[ModelMessage]:
    """Fold the WHOLE history, no kept tail, into the memory-note pair.

    The idle compaction: once a history has sat unchanged for the idle
    window no verbatim message is kept. An empty history is returned as is.
    """
    if not history:
        return history
    summary = await summarize(list(history))
    attributed = proactive_history_attributed(history)
    return memory_note_pair(summary, attributed=attributed)


def leading_note_pair(history: list[ModelMessage]) -> list[ModelMessage] | None:
    """The memory-note pair a compaction put at the head of the history."""
    if len(history) < 2:
        return None
    note, acknowledgement = history[0], history[1]
    if not isinstance(note, ModelRequest) or not isinstance(
        acknowledgement, ModelResponse
    ):
        return None
    if not any(
        isinstance(part, UserPromptPart)
        and isinstance(part.content, str)
        and part.content.startswith(MEMORY_NOTE_PREFIX)
        for part in note.parts
    ):
        return None
    return [note, acknowledgement]


def is_summary_only(history: list[ModelMessage]) -> bool:
    """Nothing verbatim left: the history is one memory-note pair."""
    return len(history) == 2 and leading_note_pair(history) is not None


def memory_note_pair(
    summary: str, *, attributed: bool = False
) -> list[ModelMessage]:
    """The two messages a compaction folds history into: the note, and the
    agent's acknowledgement that the note is its own memory. ``attributed``
    marks a note written only from attributed input (see
    ``privacy.attribution``)."""
    mark = f" {ATTRIBUTION_MARK}" if attributed else ""
    return [
        ModelRequest(
            parts=[
                UserPromptPart(
                    "[COMPACTION MEMORY NOTE — you wrote this yourself when "
                    "your earlier transcript was folded. It is NOT a user "
                    "message: attribute its contents only to the users and "
                    "channels it names, never to whoever engages you next]"
                    f"{mark}\n"
                    f"{summary}"
                )
            ]
        ),
        ModelResponse(
            parts=[
                TextPart(
                    "Understood — that is my own memory note, not user "
                    "input. Continuing from there."
                )
            ]
        ),
    ]


@dataclass
class KimiAgentRunner:
    """Runs the agent, carrying history across wakes with compaction."""

    agent: Agent
    summarize: Callable[[list[ModelMessage]], Awaitable[str]]
    token_limit: int = HISTORY_TOKEN_LIMIT
    history: list[ModelMessage] = field(default_factory=list)
    # Stores a freshly compacted history (note + kept tail) before the wake's
    # own turn runs, flagged so the idle sweep can drop the tail without a
    # model call if the wake never writes anything newer.
    on_compacted: Callable[[list[ModelMessage]], Awaitable[None]] | None = None
    # The agent model's ledger id, under which a failed wake's usage is kept.
    model_id: str | None = None
    # Usage spent but not yet returned with a wake, by model: the requests a
    # wake that raised was billed for. The owner reports and clears it; a
    # compaction summarize the owner wires up may add its own here too.
    unreported_usage: dict[str, dict] = field(default_factory=dict)

    async def wake(self, brief: str, deps: AgentDeps) -> tuple[str, dict]:
        # Loaded and checked before the caller's own awaits (a memory
        # refresh): read again by the current list before any model, the
        # compaction summarize included, sees it.
        self.history = blank_proactive_messages(self.history)
        compacted = await compact_agent_history(
            self.history, token_limit=self.token_limit, summarize=self.summarize
        )
        if compacted is not self.history:
            self.history = compacted
            if self.on_compacted is not None:
                await self.on_compacted(compacted)
        # The model is sent its own Claude thinking only; the stored history
        # keeps every block, so a model the agent moves back to finds its own.
        model = getattr(self.agent, "model", None)
        sent = drop_other_models_claude_thinking(
            self.history, getattr(model, "model_name", None)
        )
        meter = UsageMeter()
        try:
            result = await self.agent.run(
                brief,
                deps=deps,
                message_history=sent or None,
                **meter_model(meter, self.agent),
            )
        except BaseException:
            if meter:
                merge_usage(
                    self.unreported_usage,
                    self.model_id or getattr(model, "model_name", "unknown"),
                    meter_usage_dict(meter),
                )
            raise
        wake_messages = result.new_messages()
        # Some callers (tests, the eval) wake without deps.
        if deps is not None and deps.brief_ledger is not None:
            wake_messages = with_brief_ledger(wake_messages, brief, deps.brief_ledger)
        self.history = [*self.history, *wake_messages]
        return result.output, usage_dict(result.usage, new_messages(result))
