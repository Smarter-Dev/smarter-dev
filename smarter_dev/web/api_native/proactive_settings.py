"""Per-channel proactive-bot settings API.

Mirrors the model-override controller's shape (one row per channel, PUT
upserts) for the two-pass proactive bot:

- ``GET    /api/guilds/{guild_id}/channels/{channel_id}/proactive-settings`` → row or 404.
- ``GET    /api/guilds/{guild_id}/proactive-settings`` → enabled channel summaries
  (whole-forum rows only with ``?forums=true``).
- ``PUT    /api/guilds/{guild_id}/channels/{channel_id}/proactive-settings`` → upsert, 200.
- ``POST   /api/guilds/{guild_id}/channels/{channel_id}/proactive-settings/usage``
  → append one wake's per-model spend to the usage ledger, 200.

The bot treats a GET 404 as "disabled, no addendum" — the default for every
channel — so no DELETE is needed; disabling writes ``enabled=false``.
"""

from __future__ import annotations

import logging
from decimal import Decimal

from litestar import Controller
from litestar import get
from litestar import post
from litestar import put
from litestar.status_codes import HTTP_200_OK
from pydantic import ValidationError
from skrift.auth.guards import APIKeyOnly
from skrift.auth.guards import Permission
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from smarter_dev.shared.request_usage import RequestTokens
from smarter_dev.web.api_native.auth import bot_api_auth_guard
from smarter_dev.web.api_native.chat_conversations import _normalized_model_identity
from smarter_dev.web.api_native.errors import BOT_API_EXCEPTION_HANDLERS
from smarter_dev.web.api_native.errors import nested_not_found_error
from smarter_dev.web.api_native.schemas import EnabledProactiveChannelRead
from smarter_dev.web.api_native.schemas import ProactiveAgentHistoryRead
from smarter_dev.web.api_native.schemas import ProactiveAgentHistoryWrite
from smarter_dev.web.api_native.schemas import ProactiveChannelSettingsRead
from smarter_dev.web.api_native.schemas import ProactiveChannelSettingsWrite
from smarter_dev.web.api_native.schemas import ProactiveUsageEntry
from smarter_dev.web.api_native.schemas import ProactiveWakeDetails
from smarter_dev.web.api_native.schemas import ProactiveWakeUsageRead
from smarter_dev.web.api_native.schemas import ProactiveWakeUsageWrite
from smarter_dev.web.crud import get_proactive_agent_history
from smarter_dev.web.crud import get_proactive_channel_settings
from smarter_dev.web.crud import list_enabled_proactive_channel_settings
from smarter_dev.web.crud import upsert_proactive_agent_history
from smarter_dev.web.crud import upsert_proactive_channel_settings
from smarter_dev.web.llm_pricing import calc_cost
from smarter_dev.web.llm_pricing import calc_cost_by_request
from smarter_dev.web.models import UsageCostRow

BOT_API_PERMISSION = "bot-api"


def _entry_cost(entry: ProactiveUsageEntry) -> Decimal:
    total = RequestTokens(
        entry.input_tokens,
        entry.output_tokens,
        entry.cache_read_tokens,
        entry.cache_write_tokens,
    )
    if entry.requests is None:
        return calc_cost(
            total.input_tokens,
            total.output_tokens,
            entry.model_id,
            total.cache_read_tokens,
            total.cache_write_tokens,
        )
    return calc_cost_by_request(
        entry.model_id,
        total,
        [RequestTokens(**request.model_dump()) for request in entry.requests],
    )

# Guards are declared PER ROUTE — Skrift's auth_guard inspects
# route_handler.guards for the APIKeyOnly marker (see model_overrides.py).
BOT_API_GUARDS = [bot_api_auth_guard, APIKeyOnly(), Permission(BOT_API_PERMISSION)]


class ProactiveGuildSettingsController(Controller):
    """Guild-level proactive settings endpoints."""

    path = "/api/guilds/{guild_id:str}/proactive-settings"
    exception_handlers = BOT_API_EXCEPTION_HANDLERS

    @get(status_code=HTTP_200_OK, guards=BOT_API_GUARDS)
    async def list_enabled_channels(
        self,
        db_session: AsyncSession,
        guild_id: str,
        forums: bool = False,
    ) -> list[EnabledProactiveChannelRead]:
        """Return every channel where proactive watching is enabled.

        A whole forum's row (#248) is listed only for a consumer that says
        it runs forum posts (``forums=true``); one that does not, like a
        proactive-agent worker from before forums, would take the forum for
        a channel and its posts for none.
        """
        records = await list_enabled_proactive_channel_settings(
            db_session, guild_id, include_forums=forums
        )
        return [
            EnabledProactiveChannelRead.model_validate(record)
            for record in records
        ]


class ProactiveAgentHistoryController(Controller):
    """Durable recovery history for one guild-scoped proactive agent."""

    path = "/api/guilds/{guild_id:str}/proactive-agent/history"
    exception_handlers = BOT_API_EXCEPTION_HANDLERS

    @get(status_code=HTTP_200_OK, guards=BOT_API_GUARDS)
    async def get_history(
        self,
        db_session: AsyncSession,
        guild_id: str,
    ) -> ProactiveAgentHistoryRead:
        record = await get_proactive_agent_history(db_session, guild_id)
        if record is None:
            raise nested_not_found_error(
                f"Proactive agent history for guild '{guild_id}' not found"
            )
        return ProactiveAgentHistoryRead.model_validate(record)

    @put(status_code=HTTP_200_OK, guards=BOT_API_GUARDS)
    async def put_history(
        self,
        db_session: AsyncSession,
        guild_id: str,
        data: ProactiveAgentHistoryWrite,
    ) -> ProactiveAgentHistoryRead:
        record = await upsert_proactive_agent_history(
            db_session,
            guild_id=guild_id,
            schema_version=data.schema_version,
            revision=data.revision,
            checksum=data.checksum,
            history=data.history,
        )
        response = ProactiveAgentHistoryRead.model_validate(record)
        await db_session.commit()
        return response


logger = logging.getLogger(__name__)


def _wake_details(data: ProactiveWakeUsageWrite) -> dict:
    """The ``details`` keys of a report's ``wake`` object (#528).

    Spend is the ledger's job and the wake object is an extra: one that does
    not validate (a stray character in an id, a key from a newer worker with a
    bad value) is dropped whole, and the rows are written without it. Only
    the offending top-level fields are logged, never their values and never a
    deeper path: below the top level a path element can be a dict key the
    worker took from the model.
    """
    if not data.wake:
        return {}
    if not isinstance(data.wake, dict):
        logger.warning(
            "proactive usage report wake=%s dropped details: not an object",
            data.wake_id,
        )
        return {}
    try:
        return ProactiveWakeDetails.model_validate(data.wake).ledger_details()
    except ValidationError as error:
        logger.warning(
            "proactive usage report wake=%s dropped invalid details: %s",
            data.wake_id,
            sorted({str(e["loc"][0]) for e in error.errors() if e["loc"]}),
        )
        return {}


class ProactiveChannelSettingsController(Controller):
    """Per-channel proactive-bot settings (one row per channel, PUT upserts)."""

    path = "/api/guilds/{guild_id:str}/channels/{channel_id:str}/proactive-settings"
    exception_handlers = BOT_API_EXCEPTION_HANDLERS

    @get(status_code=HTTP_200_OK, guards=BOT_API_GUARDS)
    async def get_settings(
        self,
        db_session: AsyncSession,
        guild_id: str,
        channel_id: str,
    ) -> ProactiveChannelSettingsRead:
        """Return the channel's proactive settings, or 404 if never configured."""
        record = await get_proactive_channel_settings(
            db_session, guild_id, channel_id
        )
        if record is None:
            raise nested_not_found_error(
                f"Proactive settings with identifier '{channel_id}' not found"
            )
        return ProactiveChannelSettingsRead.model_validate(record)

    @put(status_code=HTTP_200_OK, guards=BOT_API_GUARDS)
    async def put_settings(
        self,
        db_session: AsyncSession,
        guild_id: str,
        channel_id: str,
        data: ProactiveChannelSettingsWrite,
    ) -> ProactiveChannelSettingsRead:
        """Upsert the channel's proactive settings and return the stored row."""
        record = await upsert_proactive_channel_settings(
            db_session,
            guild_id=guild_id,
            channel_id=channel_id,
            enabled=data.enabled,
            watch_addendum=data.watch_addendum,
            is_forum=data.is_forum,
            new_posts_to_agent=data.new_posts_to_agent,
        )
        # Serialize before commit (Skrift-injected session; see model_overrides).
        response = ProactiveChannelSettingsRead.model_validate(record)
        await db_session.commit()
        return response

    @post("/usage", status_code=HTTP_200_OK, guards=BOT_API_GUARDS)
    async def record_wake_usage(
        self,
        db_session: AsyncSession,
        guild_id: str,
        channel_id: str,
        data: ProactiveWakeUsageWrite,
    ) -> ProactiveWakeUsageRead:
        """Append one wake's per-model spend to the usage ledger.

        Rows are keyed by the bot-generated wake id, so a retried report
        writes nothing the second time. Cost is priced server-side at each
        model's list price, mirroring the chat-turn ledger writes: each
        request on its own when the entry carries its requests' counts (a
        long-context tier is decided per request), the totals at the base rate
        when it does not (a worker from before #211).
        """
        wake_details = _wake_details(data)
        recorded = 0
        for entry in data.entries:
            operation_key = (
                f"proactive:{data.wake_id}:{entry.operation}:{entry.model_id}"
            )
            existing = await db_session.scalar(
                select(UsageCostRow).where(
                    UsageCostRow.operation_key == operation_key
                )
            )
            if existing is not None:
                continue
            provider, catalog_key, wire_id = _normalized_model_identity(
                entry.model_id
            )
            db_session.add(
                UsageCostRow(
                    operation_key=operation_key,
                    product_mode="discord",
                    operation_type=f"proactive-{entry.operation}",
                    provider_key=provider,
                    catalog_model_key=catalog_key,
                    model_id=wire_id,
                    input_tokens=entry.input_tokens,
                    output_tokens=entry.output_tokens,
                    cache_read_tokens=entry.cache_read_tokens,
                    cache_write_tokens=entry.cache_write_tokens,
                    cost_usd=_entry_cost(entry),
                    overage_cost_usd=Decimal("0"),
                    metered_at=data.metered_at,
                    details={
                        "guild_id": guild_id,
                        "channel_id": channel_id,
                        "passive": data.passive,
                        "responses": data.responses,
                        **(
                            {"requests": len(entry.requests)}
                            if entry.requests is not None
                            else {}
                        ),
                        # Trigger, channels, decision and activity (#528).
                        **wake_details,
                    },
                )
            )
            recorded += 1
        await db_session.commit()
        return ProactiveWakeUsageRead(recorded=recorded)
