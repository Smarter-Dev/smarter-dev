"""Admin ``/chat-bot-settings`` slash command — per-channel LLM configuration.

Admin-gated (ADMINISTRATOR). Opens a model string-select for the current
channel; picking a model swaps the ephemeral message for one settings panel
(reasoning level for reasoning-capable models, a fallback model, and an
auto-respond toggle), and a "Budgets & filter…" button opens a modal for the
daily/hourly token budgets and an optional response filter. A separate Save
button persists panel changes immediately while retaining the stored budgets
and filter; modal submit persists everything in one call via
:class:`~smarter_dev.bot.services.model_override_service.ModelOverrideService`.
Picking the "server default" sentinel opens the same panel minus the reasoning
select and persists a NULL ``model_key`` (budgets/behaviour still apply); the
panel's "Reset all" button deletes the whole override.

The interaction handlers here are dispatched from
:mod:`smarter_dev.bot.plugins.events` by ``custom_id``: the model select
(``handle_model_override_select``), the panel re-render handlers
(``handle_model_override_reasoning_select`` / ``_fallback_select`` /
``_drafter_select`` / ``_auto_toggle``), the quick-save handler
(``handle_model_override_save``), the
modal opener (``handle_model_override_continue``), and the modal submit
(``handle_model_override_modal_submit``). The chat runtime consumes the stored settings via
:func:`~smarter_dev.bot.agents.chat_agent.get_chat_agent`.
"""

from __future__ import annotations

import logging
from datetime import UTC
from datetime import datetime
from typing import Any

import hikari
import lightbulb
from redis.exceptions import RedisError

from smarter_dev.bot.plugins.admin_gate import deny_if_not_admin
from smarter_dev.bot.plugins.admin_gate import is_admin
from smarter_dev.bot.services.channel_token_budget import fallback_ended_key
from smarter_dev.bot.services.channel_token_budget import fallback_flag_key
from smarter_dev.bot.services.chat_engine_registry import get_chat_engine_registry
from smarter_dev.bot.services.default_model_override import DefaultModelOverride
from smarter_dev.bot.services.default_model_override import parse_end_date_utc
from smarter_dev.bot.services.default_model_override import set_default_model_override
from smarter_dev.bot.services.exceptions import APIError
from smarter_dev.bot.services.model_override_service import ModelOverrideService
from smarter_dev.bot.services.models import ChannelModelOverride
from smarter_dev.bot.views.model_override_views import AUTO_TOGGLE_CUSTOM_ID_PREFIX
from smarter_dev.bot.views.model_override_views import CONTINUE_CUSTOM_ID_PREFIX
from smarter_dev.bot.views.model_override_views import FALLBACK_SELECT_CUSTOM_ID_PREFIX
from smarter_dev.bot.views.model_override_views import MODAL_CUSTOM_ID_PREFIX
from smarter_dev.bot.views.model_override_views import MODEL_NEXT_CUSTOM_ID_PREFIX
from smarter_dev.bot.views.model_override_views import REASONING_SELECT_CUSTOM_ID_PREFIX
from smarter_dev.bot.views.model_override_views import SAVE_CUSTOM_ID_PREFIX
from smarter_dev.bot.views.model_override_views import SENTINEL_DEFAULT
from smarter_dev.bot.views.model_override_views import SENTINEL_MODEL_DEFAULT
from smarter_dev.bot.views.model_override_views import SENTINEL_NO_FALLBACK
from smarter_dev.bot.views.model_override_views import SENTINEL_NO_DRAFTER
from smarter_dev.bot.views.model_override_views import DRAFTER_SELECT_CUSTOM_ID_PREFIX
from smarter_dev.bot.views.model_override_views import PanelState
from smarter_dev.bot.views.model_override_views import create_model_select_message
from smarter_dev.bot.views.model_override_views import create_settings_modal
from smarter_dev.bot.views.model_override_views import create_settings_panel
from smarter_dev.bot.views.model_override_views import parse_budget
from smarter_dev.bot.views.model_override_views import parse_panel_state
from smarter_dev.shared.model_catalog import ALL_REASONING_LEVELS
from smarter_dev.shared.model_catalog import MODEL_CATALOG
from smarter_dev.shared.model_catalog import CatalogModel
from smarter_dev.shared.model_catalog import get_model
from smarter_dev.shared.model_catalog import is_valid_model_key
from smarter_dev.shared.model_catalog import parse_reasoning_level
from smarter_dev.shared.model_catalog import resolve_reasoning_level

logger = logging.getLogger(__name__)

plugin = lightbulb.Plugin("model_override")


ADMIN_DENIAL_MESSAGE = (
    "You need the Administrator permission to change chat-bot settings."
)


async def _deny_interaction_if_not_admin(
    event: hikari.InteractionCreateEvent,
) -> bool:
    """Re-check admin on a select/button/modal interaction (defense in depth — a
    raw custom_id could be replayed by a non-admin). Respond ephemerally on
    denial."""
    member = event.interaction.member
    if not isinstance(member, hikari.InteractionMember) or not is_admin(
        lightbulb.utils.permissions_for(member)
    ):
        await event.interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_CREATE,
            content=ADMIN_DENIAL_MESSAGE,
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return True
    return False


def _get_override_service(bot: Any) -> ModelOverrideService:
    """Resolve the model-override service from bot data (dict or DataStore)."""
    data = bot.d
    service = None
    if isinstance(data, dict):
        service = data.get("model_override_service")
        if service is None:
            service = data.get("_services", {}).get("model_override_service")
    else:
        service = getattr(data, "model_override_service", None)
        if service is None:
            services = getattr(data, "_services", None) or {}
            service = services.get("model_override_service")
    if service is None:
        raise RuntimeError("model_override_service is not registered on the bot")
    return service


def _render_budget(tokens: int) -> str:
    """Human-render a token budget; ``0`` means unlimited."""
    return "unlimited" if tokens == 0 else f"{tokens:,} tokens"


def _render_reasoning(model: CatalogModel, reasoning_level: str | None) -> str:
    """Human-render the effective reasoning level for the confirmation message.

    Shows the level actually applied (clamped to what ``model`` supports), noting
    when it falls back to the model default or the model has no reasoning knob.
    """
    if not model.supports_reasoning:
        return "not applicable for this model"
    requested = parse_reasoning_level(reasoning_level)
    effective = resolve_reasoning_level(model, requested)
    if requested is None:
        return f"{effective.label} (model default)"
    if effective is not requested:
        return f"{effective.label} (adjusted to fit {model.label})"
    return effective.label


def _render_fallback(fallback_model_key: str | None) -> str:
    """Human-render the fallback model for the confirmation message."""
    if fallback_model_key is None:
        return "none"
    fallback = get_model(fallback_model_key)
    return fallback.label if fallback is not None else fallback_model_key


def _render_drafter_model(drafter_model: str | None) -> str:
    """Human-render the cheap two-stage drafter model for the confirmation message.

    ``None`` means single-stage mode; a set value names the cheap drafter that
    gathers context before the channel's primary model writes the answer.
    """
    if drafter_model is None:
        return "single-stage (no drafter model)"
    drafter = get_model(drafter_model)
    label = drafter.label if drafter is not None else drafter_model
    return f"two-stage — drafter {label}"


def _confirmation_message(
    model: CatalogModel | None,
    state: PanelState,
    response_filter: str | None,
    daily_budget: int,
    hourly_budget: int,
    drafter_model: str | None,
) -> str:
    """Render the saved-settings confirmation (``model`` None = server default)."""
    model_line = (
        f"✅ This channel now uses **{model.label}**."
        if model is not None
        else "✅ This channel keeps the **server default model**."
    )
    reasoning = (
        _render_reasoning(model, state.reasoning_level)
        if model is not None
        else "model default"
    )
    return (
        f"{model_line}\n"
        f"• Reasoning: {reasoning}\n"
        f"• Auto-respond: {'on' if state.auto_respond else 'off'}\n"
        f"• Fallback model: {_render_fallback(state.fallback_model_key)}\n"
        f"• Chat mode: {_render_drafter_model(drafter_model)}\n"
        f"• Response filter: {'set' if response_filter else 'none'}\n"
        f"• Daily budget: {_render_budget(daily_budget)}\n"
        f"• Hourly budget: {_render_budget(hourly_budget)}"
    )


def _read_modal_text_values(
    interaction: hikari.ModalInteraction,
) -> dict[str, str]:
    """Collect ``custom_id -> value`` for every text input in a modal submit."""
    values: dict[str, str] = {}
    for action_row in interaction.components:
        for component in action_row:
            component_id = getattr(component, "custom_id", None)
            if component_id is not None:
                values[component_id] = component.value
    return values


async def _load_current_override(
    app: Any, guild_id: str, channel_id: str
) -> ChannelModelOverride | None:
    """Load the channel's current override for prefilling, degrading to ``None``
    on a read failure so a transient API error never blocks configuring."""
    try:
        service = _get_override_service(app)
        return await service.get_override(guild_id, channel_id)
    except APIError as exc:
        logger.warning("Could not load current model override for prefill: %s", exc)
        return None


def _stored_model_key(state: PanelState) -> str | None:
    """The ``model_key`` to persist for ``state`` — ``None`` for the sentinel."""
    return None if state.model_key == SENTINEL_DEFAULT else state.model_key


def _panel_model(state: PanelState) -> tuple[CatalogModel | None, bool]:
    """Resolve the panel's model: ``(model, is_valid)``.

    The server-default sentinel resolves to ``(None, True)``; an unknown
    catalog key to ``(None, False)`` so callers can reject stale state.
    """
    if state.model_key == SENTINEL_DEFAULT:
        return None, True
    model = get_model(state.model_key)
    return model, model is not None


async def _render_panel(
    interaction: hikari.ComponentInteraction, state: PanelState
) -> None:
    """Re-render the settings panel for ``state`` as a message update."""
    model, is_valid = _panel_model(state)
    if not is_valid:
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_UPDATE,
            content="❌ That model is no longer available. Please run `/chat-bot-settings` again.",
            components=[],
        )
        return
    configuring = (
        f"**{model.label}**"
        if model is not None
        else "the **server default model**"
    )
    await interaction.create_initial_response(
        hikari.ResponseType.MESSAGE_UPDATE,
        content=(
            f"Configuring {configuring} for this channel. Adjust the settings "
            "below, then choose **Save** or open **Budgets & filter…**. "
            "**Reset all** removes every stored setting."
        ),
        components=create_settings_panel(
            model,
            state.reasoning_level,
            state.auto_respond,
            state.fallback_model_key,
            state.drafter_model_key,
        ),
    )


@plugin.command
@lightbulb.command(
    "chat-bot-settings",
    "Configure the LLM model, budgets and behaviour for this channel (admin only)",
)
@lightbulb.implements(lightbulb.SlashCommand)
async def chat_bot_settings(ctx: lightbulb.Context) -> None:
    """Open the model-selection dropdown for the current channel."""
    if await deny_if_not_admin(ctx, ADMIN_DENIAL_MESSAGE):
        return

    guild_id = str(ctx.guild_id)
    channel_id = str(ctx.channel_id)

    current: ChannelModelOverride | None = None
    try:
        service = _get_override_service(ctx.bot)
        current = await service.get_override(guild_id, channel_id)
    except APIError as exc:
        # A read failure shouldn't block configuring — show the menu unprefilled.
        logger.warning("Could not load current model override for prefill: %s", exc)

    await ctx.respond(
        "Select a model for this channel — **Server default** keeps the default "
        "model while still letting you set budgets and behaviour.",
        components=create_model_select_message(current),
        flags=hikari.MessageFlag.EPHEMERAL,
    )


@plugin.command
@lightbulb.option(
    "end_date",
    "UTC end — YYYY-MM-DD (lasts through that day) or YYYY-MM-DD HH:MM",
    type=hikari.OptionType.STRING,
    required=True,
)
@lightbulb.option(
    "reasoning",
    "Reasoning level (clamped to what the model supports)",
    type=hikari.OptionType.STRING,
    choices=[
        hikari.CommandChoice(name=level.label, value=level.value)
        for level in ALL_REASONING_LEVELS
    ],
    required=True,
)
@lightbulb.option(
    "model",
    "Model to run as the temporary default",
    type=hikari.OptionType.STRING,
    choices=[
        hikari.CommandChoice(name=catalog_model.label, value=catalog_model.key)
        for catalog_model in MODEL_CATALOG
    ],
    required=True,
)
@lightbulb.command(
    "chat-default-model-override",
    "Temporarily switch the default chat model until a UTC end date (admin only)",
)
@lightbulb.implements(lightbulb.SlashCommand)
async def chat_default_model_override(ctx: lightbulb.Context) -> None:
    """Store a self-expiring bot-wide default-model override in Redis.

    Applies to every channel *without* its own ``/chat-bot-settings`` override;
    the chat engine reads it per turn, and the Redis ``EXAT`` reverts the
    default automatically at the end date.
    """
    if await deny_if_not_admin(ctx, ADMIN_DENIAL_MESSAGE):
        return

    model = get_model(ctx.options.model)
    if model is None:
        await ctx.respond(
            "❌ That model is no longer available.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return

    try:
        expires_at = parse_end_date_utc(ctx.options.end_date, datetime.now(UTC))
    except ValueError as exc:
        await ctx.respond(f"❌ {exc}", flags=hikari.MessageFlag.EPHEMERAL)
        return

    redis = _budget_redis(ctx.bot)
    if redis is None:
        await ctx.respond(
            "❌ Couldn't reach the override store — please try again shortly.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return

    expires_at_epoch = int(expires_at.timestamp())
    try:
        await set_default_model_override(
            redis,
            DefaultModelOverride(
                model_key=model.key,
                reasoning_level=ctx.options.reasoning,
                expires_at_epoch=expires_at_epoch,
            ),
        )
    except RedisError:
        logger.exception("Failed to store the temporary default-model override")
        await ctx.respond(
            "❌ Couldn't save the override — please try again shortly.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return

    await ctx.respond(
        f"✅ Default chat model is temporarily **{model.label}** until "
        f"<t:{expires_at_epoch}:f> (<t:{expires_at_epoch}:R>).\n"
        f"• Reasoning: {_render_reasoning(model, ctx.options.reasoning)}\n"
        "• Channels with their own `/chat-bot-settings` override are unaffected.",
        flags=hikari.MessageFlag.EPHEMERAL,
    )


async def handle_model_override_select(
    event: hikari.InteractionCreateEvent,
) -> None:
    """Handle the model string-select: clear on the sentinel, otherwise swap the
    message for the settings panel prefilled from the stored override."""
    interaction = event.interaction
    if not isinstance(interaction, hikari.ComponentInteraction):
        return
    if await _deny_interaction_if_not_admin(event):
        return

    selected = interaction.values[0] if interaction.values else None
    await _advance_from_model_selection(event, interaction, selected)


async def handle_model_override_next(
    event: hikari.InteractionCreateEvent,
) -> None:
    """Advance with the model already selected when the command was opened."""
    interaction = event.interaction
    if not isinstance(interaction, hikari.ComponentInteraction):
        return
    if await _deny_interaction_if_not_admin(event):
        return

    prefix, separator, selected = interaction.custom_id.partition(":")
    if not separator or prefix != MODEL_NEXT_CUSTOM_ID_PREFIX:
        selected = None
    await _advance_from_model_selection(event, interaction, selected)


async def _advance_from_model_selection(
    event: hikari.InteractionCreateEvent,
    interaction: hikari.ComponentInteraction,
    selected: str | None,
) -> None:
    """Render the settings panel for a selected model (or the server default).

    Picking the server-default sentinel no longer clears the override — it
    opens the same panel (minus the reasoning select) so budgets, auto-respond,
    fallback, and the response filter stay configurable for a default-model
    channel. The panel's "Reset all" button is what deletes the override now.
    """
    guild_id = str(interaction.guild_id)
    channel_id = str(interaction.channel_id)

    if not selected or (
        selected != SENTINEL_DEFAULT and not is_valid_model_key(selected)
    ):
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_UPDATE,
            content="❌ That model is no longer available. Please run `/chat-bot-settings` again.",
            components=[],
        )
        return

    current = await _load_current_override(event.app, guild_id, channel_id)
    # A stored fallback equal to the newly chosen primary is meaningless (a model
    # never falls back to itself), so drop it — otherwise it would be excluded
    # from the select yet still ride in the panel state.
    fallback_key = current.fallback_model_key if current is not None else None
    if fallback_key == selected:
        fallback_key = None
    # A stored drafter equal to the newly chosen primary is meaningless (the
    # answering model is never its own drafter), so drop it — otherwise it would
    # be excluded from the select yet still ride in the panel state.
    drafter_key = current.drafter_model if current is not None else None
    if drafter_key == selected:
        drafter_key = None
    # The server default carries no pinned reasoning level: the underlying
    # default model can change, so a stored level would silently stop matching.
    reasoning_level = (
        current.reasoning_level
        if current is not None and selected != SENTINEL_DEFAULT
        else None
    )
    state = PanelState(
        model_key=selected,
        reasoning_level=reasoning_level,
        auto_respond=current.auto_respond if current is not None else False,
        fallback_model_key=fallback_key,
        drafter_model_key=drafter_key,
    )
    await _render_panel(interaction, state)


async def handle_model_override_reasoning_select(
    event: hikari.InteractionCreateEvent,
) -> None:
    """Handle the reasoning string-select: re-render the panel with the chosen
    reasoning level (or unset for the model default)."""
    interaction = event.interaction
    if not isinstance(interaction, hikari.ComponentInteraction):
        return
    if await _deny_interaction_if_not_admin(event):
        return

    state = parse_panel_state(interaction.custom_id, REASONING_SELECT_CUSTOM_ID_PREFIX)
    if state is None:
        logger.error("Invalid reasoning select custom_id: %s", interaction.custom_id)
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_UPDATE,
            content="❌ Invalid request. Please run `/chat-bot-settings` again.",
            components=[],
        )
        return

    chosen = interaction.values[0] if interaction.values else SENTINEL_MODEL_DEFAULT
    reasoning_level = None if chosen == SENTINEL_MODEL_DEFAULT else chosen
    await _render_panel(
        interaction,
        PanelState(
            model_key=state.model_key,
            reasoning_level=reasoning_level,
            auto_respond=state.auto_respond,
            fallback_model_key=state.fallback_model_key,
            drafter_model_key=state.drafter_model_key,
        ),
    )


async def handle_model_override_fallback_select(
    event: hikari.InteractionCreateEvent,
) -> None:
    """Handle the fallback string-select: re-render the panel with the chosen
    fallback model (or unset for no fallback)."""
    interaction = event.interaction
    if not isinstance(interaction, hikari.ComponentInteraction):
        return
    if await _deny_interaction_if_not_admin(event):
        return

    state = parse_panel_state(interaction.custom_id, FALLBACK_SELECT_CUSTOM_ID_PREFIX)
    if state is None:
        logger.error("Invalid fallback select custom_id: %s", interaction.custom_id)
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_UPDATE,
            content="❌ Invalid request. Please run `/chat-bot-settings` again.",
            components=[],
        )
        return

    chosen = interaction.values[0] if interaction.values else SENTINEL_NO_FALLBACK
    fallback_model_key = None if chosen == SENTINEL_NO_FALLBACK else chosen
    await _render_panel(
        interaction,
        PanelState(
            model_key=state.model_key,
            reasoning_level=state.reasoning_level,
            auto_respond=state.auto_respond,
            fallback_model_key=fallback_model_key,
            drafter_model_key=state.drafter_model_key,
        ),
    )


async def handle_model_override_drafter_select(
    event: hikari.InteractionCreateEvent,
) -> None:
    """Handle the drafter-model string-select: re-render the panel with the chosen
    cheap two-stage drafter model (or unset for single-stage mode)."""
    interaction = event.interaction
    if not isinstance(interaction, hikari.ComponentInteraction):
        return
    if await _deny_interaction_if_not_admin(event):
        return

    state = parse_panel_state(interaction.custom_id, DRAFTER_SELECT_CUSTOM_ID_PREFIX)
    if state is None:
        logger.error("Invalid drafter select custom_id: %s", interaction.custom_id)
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_UPDATE,
            content="❌ Invalid request. Please run `/chat-bot-settings` again.",
            components=[],
        )
        return

    chosen = interaction.values[0] if interaction.values else SENTINEL_NO_DRAFTER
    drafter_model_key = None if chosen == SENTINEL_NO_DRAFTER else chosen
    await _render_panel(
        interaction,
        PanelState(
            model_key=state.model_key,
            reasoning_level=state.reasoning_level,
            auto_respond=state.auto_respond,
            fallback_model_key=state.fallback_model_key,
            drafter_model_key=drafter_model_key,
        ),
    )


async def handle_model_override_auto_toggle(
    event: hikari.InteractionCreateEvent,
) -> None:
    """Handle the auto-respond toggle button: flip the flag and re-render."""
    interaction = event.interaction
    if not isinstance(interaction, hikari.ComponentInteraction):
        return
    if await _deny_interaction_if_not_admin(event):
        return

    state = parse_panel_state(interaction.custom_id, AUTO_TOGGLE_CUSTOM_ID_PREFIX)
    if state is None:
        logger.error("Invalid auto-toggle custom_id: %s", interaction.custom_id)
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_UPDATE,
            content="❌ Invalid request. Please run `/chat-bot-settings` again.",
            components=[],
        )
        return

    await _render_panel(
        interaction,
        PanelState(
            model_key=state.model_key,
            reasoning_level=state.reasoning_level,
            auto_respond=not state.auto_respond,
            fallback_model_key=state.fallback_model_key,
            drafter_model_key=state.drafter_model_key,
        ),
    )


async def handle_model_override_continue(
    event: hikari.InteractionCreateEvent,
) -> None:
    """Handle the "Budgets & filter…" button: open the settings modal carrying
    the full panel state, budget/filter inputs prefilled from the stored value."""
    interaction = event.interaction
    if not isinstance(interaction, hikari.ComponentInteraction):
        return
    if await _deny_interaction_if_not_admin(event):
        return

    state = parse_panel_state(interaction.custom_id, CONTINUE_CUSTOM_ID_PREFIX)
    if state is None or not _panel_model(state)[1]:
        logger.error("Invalid continue custom_id: %s", interaction.custom_id)
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_UPDATE,
            content="❌ Invalid request. Please run `/chat-bot-settings` again.",
            components=[],
        )
        return

    guild_id = str(interaction.guild_id)
    channel_id = str(interaction.channel_id)
    current = await _load_current_override(event.app, guild_id, channel_id)

    modal = create_settings_modal(state, current)
    await interaction.create_modal_response(
        modal.title,
        modal.custom_id,
        components=modal.components,
    )


async def handle_model_override_save(
    event: hikari.InteractionCreateEvent,
) -> None:
    """Save panel settings without opening the budgets/filter modal.

    Existing budgets and response filter are retained; a new override starts
    with unlimited budgets and no filter.
    """
    interaction = event.interaction
    if not isinstance(interaction, hikari.ComponentInteraction):
        return
    if await _deny_interaction_if_not_admin(event):
        return

    state = parse_panel_state(interaction.custom_id, SAVE_CUSTOM_ID_PREFIX)
    model, is_valid = _panel_model(state) if state is not None else (None, False)
    if state is None or not is_valid:
        logger.error("Invalid save custom_id: %s", interaction.custom_id)
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_UPDATE,
            content="❌ Invalid request. Please run `/chat-bot-settings` again.",
            components=[],
        )
        return

    service = _get_override_service(event.app)
    guild_id = str(interaction.guild_id)
    channel_id = str(interaction.channel_id)
    try:
        current = await service.get_override(guild_id, channel_id)
        daily_budget = current.daily_token_budget if current is not None else 0
        hourly_budget = current.hourly_token_budget if current is not None else 0
        response_filter = current.response_filter if current is not None else None
        # The panel's drafter-model select is the source of truth, not the stored
        # value, so a panel change persists even without opening the modal.
        drafter_model = state.drafter_model_key
        await service.set_override(
            guild_id,
            channel_id,
            _stored_model_key(state),
            daily_budget,
            hourly_budget,
            reasoning_level=state.reasoning_level,
            auto_respond=state.auto_respond,
            fallback_model_key=state.fallback_model_key,
            response_filter=response_filter,
            drafter_model=drafter_model,
        )
    except APIError as exc:
        logger.error(
            "Failed to save model override for channel %s: %s", channel_id, exc
        )
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_UPDATE,
            content="❌ Couldn't save the override — please try again shortly.",
            components=[],
        )
        return

    await interaction.create_initial_response(
        hikari.ResponseType.MESSAGE_UPDATE,
        content=_confirmation_message(
            model, state, response_filter, daily_budget, hourly_budget, drafter_model
        ),
        components=[],
    )


async def handle_model_override_reset(
    event: hikari.InteractionCreateEvent,
) -> None:
    """Handle the panel's "Reset all" button: delete the whole override row so
    the channel returns to server defaults (model, budgets, and behaviour)."""
    interaction = event.interaction
    if not isinstance(interaction, hikari.ComponentInteraction):
        return
    if await _deny_interaction_if_not_admin(event):
        return

    service = _get_override_service(event.app)
    guild_id = str(interaction.guild_id)
    channel_id = str(interaction.channel_id)
    try:
        await service.clear_override(guild_id, channel_id)
    except APIError as exc:
        logger.error(
            "Failed to reset chat-bot settings for channel %s: %s", channel_id, exc
        )
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_UPDATE,
            content="❌ Couldn't reset the settings — please try again shortly.",
            components=[],
        )
        return

    await interaction.create_initial_response(
        hikari.ResponseType.MESSAGE_UPDATE,
        content=(
            "✅ Reset this channel's chat-bot settings — model, budgets, and "
            "behaviour are back to the server defaults."
        ),
        components=[],
    )


async def handle_model_override_modal_submit(
    event: hikari.InteractionCreateEvent,
) -> None:
    """Handle the settings modal submit: validate, persist everything, confirm."""
    interaction = event.interaction
    if not isinstance(interaction, hikari.ModalInteraction):
        return
    if await _deny_interaction_if_not_admin(event):
        return

    state = parse_panel_state(interaction.custom_id, MODAL_CUSTOM_ID_PREFIX)
    if state is None:
        logger.error(
            "Invalid model override modal custom_id: %s", interaction.custom_id
        )
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_CREATE,
            content="❌ Invalid request. Please run `/chat-bot-settings` again.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return

    model, is_valid = _panel_model(state)
    if not is_valid:
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_CREATE,
            content="❌ That model is no longer available. Please run `/chat-bot-settings` again.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return

    values = _read_modal_text_values(interaction)
    try:
        daily_budget = parse_budget(values.get("daily_budget"))
        hourly_budget = parse_budget(values.get("hourly_budget"))
    except ValueError as exc:
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_CREATE,
            content=f"❌ {exc}",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return

    filter_text = (values.get("response_filter") or "").strip()
    response_filter = filter_text or None
    # The drafter model is chosen on the panel and carried in the modal's
    # custom_id state — the modal has no drafter input to read here.
    drafter_model = state.drafter_model_key

    service = _get_override_service(event.app)
    try:
        await service.set_override(
            str(interaction.guild_id),
            str(interaction.channel_id),
            _stored_model_key(state),
            daily_budget,
            hourly_budget,
            reasoning_level=state.reasoning_level,
            auto_respond=state.auto_respond,
            fallback_model_key=state.fallback_model_key,
            response_filter=response_filter,
            drafter_model=drafter_model,
        )
    except APIError as exc:
        # Without this, the failure surfaces as Discord's generic
        # "This interaction failed" (the events.py fallback responder is
        # broken) and the admin gets no explanation.
        logger.error(
            "Failed to save model override for channel %s: %s",
            interaction.channel_id,
            exc,
        )
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_CREATE,
            content="❌ Couldn't save the override — please try again shortly.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return

    await interaction.create_initial_response(
        hikari.ResponseType.MESSAGE_CREATE,
        content=_confirmation_message(
            model, state, response_filter, daily_budget, hourly_budget, drafter_model
        ),
        flags=hikari.MessageFlag.EPHEMERAL,
    )


def _budget_redis(app: Any) -> Any | None:
    """The bot's shared chat-memory Redis (used for the per-channel budgets), or
    ``None`` when unavailable/tests use a non-dict ``bot.d``."""
    data = getattr(app, "d", None)
    if not isinstance(data, dict):
        return None
    return data.get("chat_memory_redis")


# Seconds the "primary is back" marker outlives the budget reset — one day, so a
# channel still learns its primary returned even if it goes quiet after opting in.
_FALLBACK_ENDED_MARKER_TTL_SECONDS = 86400


async def handle_model_budget_fallback(
    event: hikari.InteractionCreateEvent,
    app: Any | None = None,
) -> None:
    """Handle the "Answer with <fallback> instead" button on a budget-exhausted
    notice.

    Member-facing with NO admin gate — any member may opt the channel into the
    free fallback model while the primary's budget is spent. On press: re-read
    the override; if no fallback is configured any more, say so; otherwise mark
    the channel's fallback active in Redis (both keys expire around the budget
    reset the button was minted with), update the notice to confirm and drop the
    button, and fire the channel's engine so pending conversation resumes.

    ``app`` is the main bot when the press arrived on Qubit's connection,
    whose own app holds no services.
    """
    app = event.app if app is None else app
    interaction = event.interaction
    if not isinstance(interaction, hikari.ComponentInteraction):
        return

    parts = interaction.custom_id.split(":")
    if len(parts) != 2:
        logger.error(
            "Invalid model-budget-fallback custom_id: %s", interaction.custom_id
        )
        return
    try:
        reset_epoch = int(parts[1])
    except ValueError:
        logger.error(
            "Non-numeric reset epoch in model-budget-fallback custom_id: %s",
            interaction.custom_id,
        )
        return

    guild_id = str(interaction.guild_id)
    channel_id = str(interaction.channel_id)

    override = await _load_current_override(app, guild_id, channel_id)
    if override is None or override.fallback_model_key is None:
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_CREATE,
            content="This channel no longer has a fallback model configured.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return

    now_epoch = int(datetime.now(UTC).timestamp())
    if reset_epoch <= now_epoch:
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_CREATE,
            content="The budget has already reset — the primary model is answering again.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return

    redis = _budget_redis(app)
    if redis is None:
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_CREATE,
            content="Sorry, couldn't switch to the fallback model right now — please try again shortly.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return

    try:
        await redis.set(fallback_flag_key(channel_id), "1", exat=reset_epoch)
        await redis.set(
            fallback_ended_key(channel_id),
            "1",
            exat=reset_epoch + _FALLBACK_ENDED_MARKER_TTL_SECONDS,
        )
    except Exception as exc:
        logger.warning(
            "Failed to set fallback keys for channel %s: %s", channel_id, exc
        )
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_CREATE,
            content="Sorry, couldn't switch to the fallback model right now — please try again shortly.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return

    fallback_model = get_model(override.fallback_model_key)
    label = (
        fallback_model.label
        if fallback_model is not None
        else override.fallback_model_key
    )
    await interaction.create_initial_response(
        hikari.ResponseType.MESSAGE_UPDATE,
        content=(
            f"Switched to **{label}** while the primary model's budget is spent — "
            "it'll answer pending messages now."
        ),
        components=[],
    )

    # Resume any active engagement so queued messages get answered immediately
    # rather than waiting on the next message to fire the engine.
    try:
        engine = await get_chat_engine_registry().get(int(channel_id))
    except Exception:
        logger.debug(
            "could not resolve chat engine for channel %s", channel_id, exc_info=True
        )
        engine = None
    if engine is not None and engine.active:
        engine.fire_now()


def load(bot: lightbulb.BotApp) -> None:
    """Load the model-override plugin."""
    bot.add_plugin(plugin)


def unload(bot: lightbulb.BotApp) -> None:
    """Unload the model-override plugin."""
    bot.remove_plugin(plugin)
