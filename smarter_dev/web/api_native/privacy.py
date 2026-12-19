"""Bot API for the chat bot purge: the block list and the runtimes' acks.

- ``GET  /api/privacy/blocked-users`` → the Discord IDs neither runtime may
  read, and the list's revision. It is a list of people who asked to be
  deleted, so it sits behind the bot-API key like every other route here and
  is never public.
- ``POST /api/privacy/purges/{run_id}/acks`` → one runtime's result for one
  guild of a purge run. 404 for a run that is unknown or was superseded by a
  newer submit, which tells the runtime to drop its command; before answering,
  any stream entry for that run is deleted, because it carries the ID and
  names. The last ack of a run submits the check.
- ``POST /api/privacy/opt-out/state`` and ``PUT /api/privacy/opt-out`` → one
  person's opt-out from the AI assistant (#92): read it, or set it with
  ``opted_out`` true or false. The bot calls these for the person who
  clicked in ``/privacy``, never for an id someone typed. The id travels in
  the body, so no access log records who opted out. Opting back in removes
  only an opt-out, never a purge's block.
- ``PUT /api/privacy/visibility`` → set one person's setting to ``all``,
  ``replies_and_mentions`` or ``opted_out``. A purge's block stays whatever
  is asked.

``GET /api/privacy/blocked-users?visibility_version=2`` adds
``directed_only_user_ids`` and ``all_from``. Without it the response keeps its
old shape, with people on "replies and mentions only" listed as blocked, so a
reader that cannot tell a mention from an aside reads neither.
"""

from __future__ import annotations

import logging
from uuid import UUID

from litestar import Controller
from litestar import get
from litestar import post
from litestar import put
from litestar.exceptions import HTTPException
from litestar.params import Parameter
from litestar.status_codes import HTTP_200_OK
from pydantic import BaseModel
from skrift.auth.guards import APIKeyOnly
from skrift.auth.guards import Permission
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from smarter_dev.shared.privacy_purge import PurgeAck
from smarter_dev.shared.privacy_purge import Snowflake
from smarter_dev.shared.redis_client import get_redis_client
from smarter_dev.web.api_native.auth import bot_api_auth_guard
from smarter_dev.web.api_native.errors import BOT_API_EXCEPTION_HANDLERS
from smarter_dev.web.api_native.errors import nested_not_found_error
from smarter_dev.web.chat_bot_opt_out import OptOutState
from smarter_dev.web.chat_bot_opt_out import Visibility
from smarter_dev.web.chat_bot_opt_out import opt_in
from smarter_dev.web.chat_bot_opt_out import opt_out
from smarter_dev.web.chat_bot_opt_out import read_opt_out
from smarter_dev.web.chat_bot_opt_out import set_visibility
from smarter_dev.web.chat_bot_purge import LEGACY_VISIBILITY_VERSION
from smarter_dev.web.chat_bot_purge import REPLY_MENTION_VISIBILITY_VERSION
from smarter_dev.web.chat_bot_purge import STATUS_CHECKING
from smarter_dev.web.chat_bot_purge import delete_commands
from smarter_dev.web.chat_bot_purge import read_blocked_users
from smarter_dev.web.chat_bot_purge import record_ack
from smarter_dev.web.chat_bot_purge_jobs import submit_check

logger = logging.getLogger(__name__)

BOT_API_PERMISSION = "bot-api"
BOT_API_GUARDS = [bot_api_auth_guard, APIKeyOnly(), Permission(BOT_API_PERMISSION)]


class OptOutSubject(BaseModel):
    discord_user_id: Snowflake


class OptOutChange(OptOutSubject):
    opted_out: bool


class VisibilityChange(OptOutSubject):
    visibility: Visibility


class PrivacyController(Controller):
    path = "/api/privacy"
    exception_handlers = BOT_API_EXCEPTION_HANDLERS

    @get("/blocked-users", status_code=HTTP_200_OK, guards=BOT_API_GUARDS)
    async def blocked_users(
        self,
        db_session: AsyncSession,
        visibility_version: int = Parameter(
            default=LEGACY_VISIBILITY_VERSION,
            ge=LEGACY_VISIBILITY_VERSION,
            le=REPLY_MENTION_VISIBILITY_VERSION,
        ),
    ) -> dict:
        listing = await read_blocked_users(
            db_session, visibility_version=visibility_version
        )
        if visibility_version == LEGACY_VISIBILITY_VERSION:
            return listing.model_dump(
                mode="json", exclude={"directed_only_user_ids", "all_from"}
            )
        return listing.model_dump(mode="json")

    @post("/opt-out/state", status_code=HTTP_200_OK, guards=BOT_API_GUARDS)
    async def get_opt_out(
        self, db_session: AsyncSession, data: OptOutSubject
    ) -> OptOutState:
        return await read_opt_out(db_session, data.discord_user_id)

    @put("/opt-out", status_code=HTTP_200_OK, guards=BOT_API_GUARDS)
    async def set_opt_out(self, db_session: AsyncSession, data: OptOutChange) -> OptOutState:
        change = opt_out if data.opted_out else opt_in
        state = await change(db_session, data.discord_user_id)
        await db_session.commit()
        return state

    @put("/visibility", status_code=HTTP_200_OK, guards=BOT_API_GUARDS)
    async def change_visibility(
        self, db_session: AsyncSession, data: VisibilityChange
    ) -> OptOutState:
        state = await set_visibility(db_session, data.discord_user_id, data.visibility)
        await db_session.commit()
        return state

    @post("/purges/{run_id:uuid}/acks", status_code=HTTP_200_OK, guards=BOT_API_GUARDS)
    async def acknowledge(
        self, db_session: AsyncSession, run_id: UUID, data: PurgeAck
    ) -> dict:
        failure = None
        ready_for_check = False
        try:
            request = await record_ack(db_session, run_id, data)
            if request is not None:
                ready_for_check = request.status == STATUS_CHECKING
                request_id = request.id
                await db_session.commit()
        except SQLAlchemyError as error:
            failure = type(error).__name__
        if failure is not None:
            # The type only: the statement's parameters carry the request's
            # steps. Raised outside the except block, so no __context__.
            await db_session.rollback()
            logger.error("Purge ack for run %s failed (%s)", run_id, failure)
            raise HTTPException(status_code=503, detail="Ack not stored; retry.")
        if request is None:
            await db_session.rollback()
            await delete_commands(get_redis_client(), run_id=run_id)
            raise nested_not_found_error(f"Purge run '{run_id}' not found")
        if ready_for_check:
            await submit_check(request_id)
        return {"accepted": True}
