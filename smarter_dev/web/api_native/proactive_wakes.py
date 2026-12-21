"""Bot-only, v1 one-shot wake API. The server resolves delays once, on creation."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from uuid import UUID

from litestar import Controller
from litestar import delete as http_delete
from litestar import get
from litestar import post
from pydantic import AwareDatetime
from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field
from pydantic import field_validator
from sqlalchemy import delete
from sqlalchemy import func
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from smarter_dev.web.api_native.errors import BOT_API_EXCEPTION_HANDLERS
from smarter_dev.web.api_native.errors import plain_error
from smarter_dev.web.api_native.proactive_settings import BOT_API_GUARDS
from smarter_dev.web.chat_agent_public import blocked_member_names
from smarter_dev.web.crud import lock_guild_memory
from smarter_dev.web.models import ProactiveScheduledWake as Wake
from smarter_dev.web.privacy_gate import load_gate

LIMIT = 20
LEASE = timedelta(minutes=10)
MAX_ATTEMPTS = 3
PAGE_GUILDS = 50
CATCH_UP_WINDOW = timedelta(days=7)


def now() -> datetime:
    return datetime.now(UTC)


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    channel_id: str = Field(pattern=r"^[0-9]{1,20}$")
    note: str = Field(min_length=1, max_length=500)
    at: AwareDatetime | None = None
    delay_seconds: int | None = Field(default=None, strict=True, gt=0, le=31 * 86400)

    def due(self, start: datetime) -> datetime:
        if (self.at is None) == (self.delay_seconds is None):
            raise plain_error(400, "Give exactly one of at and delay_seconds.")
        if self.delay_seconds is not None:
            return start + timedelta(seconds=self.delay_seconds)
        assert self.at is not None
        due = self.at.astimezone(UTC)
        if not start < due <= start + timedelta(days=31):
            raise plain_error(400, "Schedule in the future, at most 31 days ahead.")
        return due


class Due(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    guild_id: str
    channel_id: str


class Reminder(Due):
    due_at: datetime
    note: str
    attempts: int

    @field_validator("due_at")
    @classmethod
    def as_utc(cls, value: datetime) -> datetime:
        # SQLite tests return timestamps without their UTC offset.
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


async def visible(
    session: AsyncSession, guild_id: str, rows: Sequence[Wake]
) -> list[Reminder]:
    """Recheck on every read, including a retry following an opt-out."""
    if not rows:
        return []
    gate = await load_gate(session)
    names = await blocked_member_names(session, gate, guild_id, *(r.note for r in rows))
    return [
        Reminder.model_validate(row)
        for row in rows
        if not gate.carries_blocked_member(row.note, names)
    ]


def available(moment: datetime):
    return (
        Wake.due_at >= moment - CATCH_UP_WINDOW,
        Wake.due_at <= moment,
        Wake.error.is_(None),
        or_(Wake.claimed_until.is_(None), Wake.claimed_until <= moment),
    )


def dead_letter(error: str, moment: datetime):
    # Never keep prompt material, exception messages or Discord ids.
    return update(Wake).values(
        error=error,
        note=None,
        guild_id=None,
        channel_id=None,
        claimed_until=None,
        updated_at=moment,
    )


class ProactiveWakesController(Controller):
    path = "/api/proactive-wakes/v1"
    exception_handlers = BOT_API_EXCEPTION_HANDLERS

    @post("/guilds/{guild_id:str}", guards=BOT_API_GUARDS, status_code=200)
    async def schedule(
        self, db_session: AsyncSession, guild_id: str, data: Schedule
    ) -> Reminder:
        if not guild_id.isascii() or not guild_id.isdigit() or len(guild_id) > 20:
            raise plain_error(400, "Invalid guild id.")
        await lock_guild_memory(db_session, guild_id)
        count = await db_session.scalar(
            select(func.count()).select_from(Wake).where(Wake.guild_id == guild_id)
        )
        if count >= LIMIT:
            raise plain_error(409, "At most 20 pending wakes per guild.")
        row = Wake(
            guild_id=guild_id,
            channel_id=data.channel_id,
            note=data.note,
            due_at=data.due(now()),
        )
        gate = await load_gate(db_session)
        names = await blocked_member_names(db_session, gate, guild_id, data.note)
        if gate.carries_blocked_member(data.note, names):
            raise plain_error(403, "This reminder is about someone who opted out.")
        db_session.add(row)
        await db_session.flush()
        result = Reminder.model_validate(row)
        await db_session.commit()
        return result

    @get("/guilds/{guild_id:str}", guards=BOT_API_GUARDS)
    async def pending(self, db_session: AsyncSession, guild_id: str) -> list[Reminder]:
        rows = (
            await db_session.scalars(
                select(Wake)
                .where(Wake.guild_id == guild_id)
                .order_by(Wake.due_at, Wake.id)
            )
        ).all()
        return await visible(db_session, guild_id, rows)

    @http_delete(
        "/guilds/{guild_id:str}/{wake_id:uuid}", guards=BOT_API_GUARDS, status_code=200
    )
    async def cancel(
        self, db_session: AsyncSession, guild_id: str, wake_id: UUID
    ) -> bool:
        removed = await db_session.scalar(
            delete(Wake)
            .where(Wake.guild_id == guild_id, Wake.id == wake_id)
            .returning(Wake.id)
        )
        await db_session.commit()
        return removed is not None

    @post("/due", guards=BOT_API_GUARDS, status_code=200)
    async def due(self, db_session: AsyncSession, after: str = "") -> list[Due]:
        """Page by whole guilds so a busy or embedded guild cannot starve others."""
        moment = now()
        if not after:
            await db_session.execute(
                delete(Wake).where(
                    Wake.error.is_(None), Wake.due_at < moment - CATCH_UP_WINDOW
                )
            )
            # Also retire a third attempt whose worker died before reporting.
            await db_session.execute(
                dead_letter("lease_expired", moment).where(
                    *available(moment), Wake.attempts >= MAX_ATTEMPTS
                )
            )
            await db_session.execute(
                delete(Wake).where(
                    Wake.error.is_not(None),
                    Wake.updated_at < moment - timedelta(hours=48),
                )
            )
        guilds = (
            select(Wake.guild_id)
            .where(
                *available(moment), Wake.guild_id > after, Wake.attempts < MAX_ATTEMPTS
            )
            .distinct()
            .order_by(Wake.guild_id)
            .limit(PAGE_GUILDS)
        )
        rows = await db_session.execute(
            select(Wake.id, Wake.guild_id, Wake.channel_id)
            .where(
                *available(moment),
                Wake.guild_id.in_(guilds),
                Wake.attempts < MAX_ATTEMPTS,
            )
            .order_by(Wake.guild_id, Wake.due_at, Wake.id)
        )
        result = [Due.model_validate(row) for row in rows]
        await db_session.commit()
        return result

    @post(
        "/guilds/{guild_id:str}/{wake_id:uuid}/claim",
        guards=BOT_API_GUARDS,
        status_code=200,
    )
    async def claim(
        self, db_session: AsyncSession, guild_id: str, wake_id: UUID
    ) -> Reminder | None:
        moment = now()
        row = await db_session.scalar(
            update(Wake)
            .where(
                Wake.guild_id == guild_id,
                Wake.id == wake_id,
                *available(moment),
                Wake.attempts < MAX_ATTEMPTS,
            )
            .values(claimed_until=moment + LEASE, attempts=Wake.attempts + 1)
            .returning(Wake)
            .execution_options(populate_existing=True, synchronize_session=False)
        )
        if row is None:
            return None
        allowed = await visible(db_session, guild_id, [row])
        if not allowed:
            await db_session.delete(row)
        await db_session.commit()
        return allowed[0] if allowed else None

    @post(
        "/guilds/{guild_id:str}/{wake_id:uuid}/finish",
        guards=BOT_API_GUARDS,
        status_code=200,
    )
    async def finish(
        self,
        db_session: AsyncSession,
        guild_id: str,
        wake_id: UUID,
        attempt: int,
        success: bool,
    ) -> bool:
        """Fence stale completions. A failed attempt waits out its lease."""
        if attempt < 1 or (not success and attempt < MAX_ATTEMPTS):
            return False
        statement = delete(Wake) if success else dead_letter("wake_failed", now())
        changed = await db_session.scalar(
            statement.where(
                Wake.guild_id == guild_id, Wake.id == wake_id, Wake.attempts == attempt
            ).returning(Wake.id)
        )
        await db_session.commit()
        return changed is not None
