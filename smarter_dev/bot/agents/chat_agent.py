"""Discord chat agent — single Pydantic AI agent driving every conversation turn.

Replaces the old classification/evaluation/response trio. One agent, one model
(GPT-6 Luna on medium reasoning by default; override with the
CHAT_AGENT_MODEL env var), one
structured return type.

Usage:
    from smarter_dev.bot.agents.chat_input_format import render_input_xml
    agent = get_chat_agent()
    result = await agent.run(
        user_prompt=render_input_xml(agent_input),
        deps=ChatDeps(bot=bot, channel_id=ch, guild_id=g),
    )
    output = result.output  # TurnDecision (response: ResponseBody | None)
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from pydantic_ai import Agent
from pydantic_ai import PromptedOutput
from pydantic_ai.capabilities import ProcessHistory
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models import Model
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.models.google import GoogleModelSettings
from pydantic_ai.providers.google import GoogleProvider
from pydantic_ai.settings import ModelSettings

from smarter_dev.bot.agents.chat_compaction import compact_history
from smarter_dev.bot.agents.chat_models import AgentReturn
from smarter_dev.bot.agents.chat_models import BriefingDecision
from smarter_dev.bot.agents.chat_tool_budget import budgeted_toolset
from smarter_dev.bot.agents.chat_tool_budget import tool_budget_notice
from smarter_dev.bot.agents.chat_tools import ChatDeps
from smarter_dev.bot.agents.chat_tools import chat_tool_functions
from smarter_dev.bot.agents.handler_tools import handler_tool_functions
from smarter_dev.bot.agents.model_router import build_model_for
from smarter_dev.bot.agents.model_router import model_settings_for
from smarter_dev.bot.privacy.gate import blank_model_messages
from smarter_dev.shared.model_catalog import MODEL_CATALOG
from smarter_dev.shared.model_catalog import CatalogModel
from smarter_dev.shared.model_catalog import direct_claude_model
from smarter_dev.shared.model_catalog import parse_reasoning_level
from smarter_dev.shared.model_catalog import resolve_reasoning_level
from smarter_dev.shared.model_router import agent_retries_for
from smarter_dev.shared.credentials import require_credential

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gpt-6-luna"
MODEL_ENV_VAR = "CHAT_AGENT_MODEL"

SYSTEM_PROMPT = (Path(__file__).parent / "prompts" / "chat_agent.md").read_text(
    encoding="utf-8"
)

# Two-stage WORKER prompt: same decision funnel as the chat agent, but the
# final step authors a context brief instead of writing the reply.
WORKER_SYSTEM_PROMPT = (
    Path(__file__).parent / "prompts" / "worker_agent.md"
).read_text(encoding="utf-8")


def _model_id() -> str:
    return os.getenv(MODEL_ENV_VAR, DEFAULT_MODEL)


def _catalog_model_for_id(model_id: str) -> CatalogModel | None:
    """Return the catalog model whose wire ``model_id`` matches, if any."""
    for model in MODEL_CATALOG:
        if model.model_id == model_id:
            return model
    return None


def build_agent_model(model_id: str) -> Model:
    """Build a Pydantic AI model for ``model_id``.

    Catalog models (the admin-selectable set) route through the shared
    :mod:`model_router`; anything else falls back to the historical prefix
    logic so ad-hoc ``CHAT_AGENT_MODEL`` ids keep working. Later stages call
    this to realize a per-channel override.
    """
    catalog_model = _catalog_model_for_id(model_id)
    if catalog_model is not None:
        return build_model_for(catalog_model)
    if model_id.startswith("claude-"):
        return build_model_for(direct_claude_model(model_id))
    if model_id.startswith(("gpt-", "openai/")):
        from pydantic_ai.models.openai import OpenAIResponsesModel
        from pydantic_ai.providers.openai import OpenAIProvider

        return OpenAIResponsesModel(
            model_id.removeprefix("openai/"),
            provider=OpenAIProvider(api_key=require_credential("openai")),
        )
    api_key = require_credential("gemini")
    return GoogleModel(model_id, provider=GoogleProvider(api_key=api_key))


def _output_type_for(
    model_id: str, output_type: type = AgentReturn
) -> type | PromptedOutput:
    """Structured-output mode for ``model_id`` returning ``output_type``.

    Gemini/OpenAI/Claude models return ``output_type`` via pydantic_ai's default
    tool-call output. Open-weight models get ``PromptedOutput`` (schema in the
    prompt, JSON text back): their OpenAI-compatible endpoints are uneven —
    tool_choice="required" 500s on Kimi/GLM and stalls Qwen, and with "auto"
    the reasoning models answer in plain text instead of calling the output
    tool; ``response_format`` json_schema is likewise only partially supported.
    Prompted JSON is the one mode every hosted model handles. The chat agent
    passes ``AgentReturn``; the worker agent passes ``BriefingDecision``.

    The test is ``CatalogModel.needs_prompted_output``, which follows the model
    rather than the endpoint — the same weights behave the same way whether
    Digital Ocean, Zen or an OpenRouter endpoint is serving them, and OpenRouter
    also carries Grok and Luna, which must keep native tool output.
    """
    catalog_model = _catalog_model_for_id(model_id)
    if catalog_model is not None and catalog_model.needs_prompted_output:
        return PromptedOutput(output_type)
    return output_type


def _model_settings_for(
    model_id: str, reasoning_level: str | None = None
) -> ModelSettings | None:
    """Per-provider model settings for ``model_id``.

    Catalog models route through the shared :mod:`model_router` so a per-channel
    override gets the reasoning/thinking config for ``reasoning_level`` (clamped
    to what the model supports, or the model default when unset); anything else
    falls back to the historical prefix logic used for ad-hoc
    ``CHAT_AGENT_MODEL`` ids.
    """
    catalog_model = _catalog_model_for_id(model_id)
    if catalog_model is not None:
        return model_settings_for(catalog_model, parse_reasoning_level(reasoning_level))
    if model_id.startswith("claude-"):
        # Anthropic's default effort; the cache breakpoints ride on the model.
        return None
    if model_id.startswith(("gpt-", "openai/")):
        from pydantic_ai.models.openai import OpenAIResponsesModelSettings

        return OpenAIResponsesModelSettings(openai_reasoning_effort="low")
    return GoogleModelSettings(
        google_thinking_config={"thinking_level": "MEDIUM"},
    )


def resolved_reasoning_level(
    model_id: str | None = None, reasoning_level: str | None = None
) -> str | None:
    """Return the ReasoningLevel wire value actually applied for a chat run.

    Mirrors the reasoning resolution in :func:`_model_settings_for`: a catalog
    model clamps the requested ``reasoning_level`` onto what it supports (or its
    ``default_reasoning`` when unset), and a model with no reasoning knob yields
    ``None``. A non-catalog ad-hoc ``CHAT_AGENT_MODEL`` id also yields ``None``
    (no channel level maps onto it — its provider default is applied implicitly).
    Used to persist the level in effect alongside the turn.
    """
    resolved_id = model_id or _model_id()
    catalog_model = _catalog_model_for_id(resolved_id)
    if catalog_model is None:
        return None
    effective = resolve_reasoning_level(
        catalog_model, parse_reasoning_level(reasoning_level)
    )
    return effective.value if effective is not None else None


async def history_by_current_choices(messages: list[ModelMessage]) -> list[ModelMessage]:
    """The run's history checked against the current list before each model
    request (a history processor), ahead of compaction so a fold summary is
    never written from what someone hid during the turn."""
    return blank_model_messages(messages)


# One agent per resolved (model id, reasoning level). A per-channel override
# means we can no longer share a single global agent, so agents are cached by the
# wire model id *and* reasoning level they were built for — two channels on the
# same model but different reasoning levels need distinct model_settings.
# ``get_chat_agent(None)`` resolves to the env/default id with no reasoning
# override, so a channel with no override keeps returning the same instance.
_chat_agents: dict[tuple[str, str | None], Agent[ChatDeps, AgentReturn]] = {}


def get_chat_agent(
    model_id: str | None = None, reasoning_level: str | None = None
) -> Agent[ChatDeps, AgentReturn]:
    """Return (building on first use) the chat agent for ``model_id``.

    ``model_id`` is the provider wire id (e.g. a catalog ``CatalogModel.model_id``);
    ``None`` uses the env/default model. ``reasoning_level`` is the channel
    override's chosen level (or ``None`` for the model default). Agents are cached
    per resolved (id, reasoning) pair, so a given configuration always reuses one
    ``Agent`` and the default path is singleton-equivalent to the previous
    behaviour.
    """
    resolved_id = model_id or _model_id()
    cache_key = (resolved_id, reasoning_level)
    agent = _chat_agents.get(cache_key)
    if agent is None:
        agent = Agent(
            build_agent_model(resolved_id),
            output_type=_output_type_for(resolved_id),
            deps_type=ChatDeps,
            system_prompt=SYSTEM_PROMPT,
            retries=agent_retries_for(_catalog_model_for_id(resolved_id)),
            toolsets=[
                budgeted_toolset(chat_tool_functions() + handler_tool_functions())
            ],
            model_settings=_model_settings_for(resolved_id, reasoning_level),
            capabilities=[
                ProcessHistory(history_by_current_choices),
                ProcessHistory(compact_history),
                ProcessHistory(tool_budget_notice),
            ],
        )
        _chat_agents[cache_key] = agent
    return agent


# The two-stage WORKER agent, cached per resolved (model id, reasoning level)
# just like the chat agent. Kept in a separate cache because the worker and the
# chat agent can share a wire model id yet differ in output type and prompt.
_worker_agents: dict[tuple[str, str | None], Agent[ChatDeps, BriefingDecision]] = {}


def get_worker_agent(
    model_id: str | None = None, reasoning_level: str | None = None
) -> Agent[ChatDeps, BriefingDecision]:
    """Return (building on first use) the two-stage WORKER agent for ``model_id``.

    The worker runs the same agentic turn as :func:`get_chat_agent` — same tools,
    same history processors, same model resolution and DigitalOcean
    ``PromptedOutput`` handling — but emits a :class:`BriefingDecision` (a context
    brief for the writer stage) instead of writing the reply itself, and loads its
    system prompt from ``prompts/worker_agent.md``. ``model_id`` is the WORKER wire
    id (the channel override's small model); ``None`` uses the env/default. Agents
    are cached per resolved (id, reasoning) pair, independent of the chat-agent
    cache.
    """
    resolved_id = model_id or _model_id()
    cache_key = (resolved_id, reasoning_level)
    agent = _worker_agents.get(cache_key)
    if agent is None:
        agent = Agent(
            build_agent_model(resolved_id),
            output_type=_output_type_for(resolved_id, BriefingDecision),
            deps_type=ChatDeps,
            system_prompt=WORKER_SYSTEM_PROMPT,
            retries=agent_retries_for(_catalog_model_for_id(resolved_id)),
            toolsets=[
                budgeted_toolset(chat_tool_functions() + handler_tool_functions())
            ],
            model_settings=_model_settings_for(resolved_id, reasoning_level),
            capabilities=[
                ProcessHistory(history_by_current_choices),
                ProcessHistory(compact_history),
                ProcessHistory(tool_budget_notice),
            ],
        )
        _worker_agents[cache_key] = agent
    return agent
