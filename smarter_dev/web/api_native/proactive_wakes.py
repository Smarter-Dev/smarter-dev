"""Bot-only, v1 scheduled wakes. One durable row per reminder or series."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from uuid import UUID
from uuid import uuid4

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
from smarter_dev.web.wake_schedule import CATCH_UP_WINDOW
from smarter_dev.web.wake_schedule import LEASE
from smarter_dev.web.wake_schedule import LIMIT
from smarter_dev.web.wake_schedule import MAX_ATTEMPTS
from smarter_dev.web.wake_schedule import MAX_INTERVAL
from smarter_dev.web.wake_schedule import MAX_RUNS
from smarter_dev.web.wake_schedule import MIN_INTERVAL
from smarter_dev.web.wake_schedule import PAGE_GUILDS
from smarter_dev.web.wake_schedule import SERIES_LIFETIME


def now() -> datetime:
    return datetime.now(UTC)


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    channel_id: str = Field(pattern=r"^[0-9]{1,20}$")
    note: str = Field(min_length=1, max_length=500)
    at: AwareDatetime | None = None
    delay_seconds: int | None = Field(default=None, strict=True, gt=0, le=31 * 86400)
    repeat_every_seconds: int | None = Field(
        default=None, strict=True, ge=MIN_INTERVAL, le=MAX_INTERVAL
    )
    repeat_count: int | None = Field(default=None, strict=True, ge=1, le=MAX_RUNS)

    @field_validator("repeat_every_seconds", "repeat_count", mode="before")
    @classmethod
    def integer_only(cls, value):
        # Litestar can pass strict=False even for strict Pydantic fields.
        if value is not None and type(value) is not int:
            raise ValueError("Expected an integer")
        return value

    def due(self, start: datetime) -> datetime:
        if self.repeat_count is not None and self.repeat_every_seconds is None:
            raise plain_error(400, "repeat_count requires repeat_every_seconds.")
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


class RecurringReminder(Reminder):
    repeat_every_seconds: int
    runs_left: int
    run_id: UUID


def next_slot(row: Wake, moment: datetime) -> datetime:
    """Advance by whole intervals, skipping slots through the finish time."""
    due = Reminder.as_utc(row.due_at)
    interval = timedelta(seconds=row.repeat_every_seconds)
    return due + max(1, (moment - due) // interval + 1) * interval


def describe(row: Wake, moment: datetime) -> Reminder:
    if row.run_id is None:
        return Reminder.model_validate(row)
    result = RecurringReminder.model_validate(row)
    # Include this run even when it is delivered after the deadline.
    future = Reminder.as_utc(row.repeat_until) - next_slot(row, moment)
    slots = max(0, 1 + future // timedelta(seconds=row.repeat_every_seconds))
    result.runs_left = min(result.runs_left, 1 + slots)
    return result


async def visible(
    session: AsyncSession, guild_id: str, rows: Sequence[Wake], moment: datetime
) -> list[Reminder]:
    """Recheck on every read, including a retry following an opt-out."""
    if not rows:
        return []
    gate = await load_gate(session)
    names = await blocked_member_names(session, gate, guild_id, *(r.note for r in rows))
    return [
        describe(row, moment)
        for row in rows
        if not gate.carries_blocked_member(row.note, names)
    ]


def included(moment: datetime, recurring: bool):
    if not recurring:
        return Wake.run_id.is_(None)
    return or_(Wake.run_id.is_(None), Wake.repeat_until >= moment - CATCH_UP_WINDOW)


def available(moment: datetime, recurring: bool):
    return (
        or_(Wake.due_at >= moment - CATCH_UP_WINDOW, Wake.run_id.is_not(None)),
        included(moment, recurring),
        Wake.due_at <= moment,
        Wake.error.is_(None),
        or_(Wake.claimed_until.is_(None), Wake.claimed_until <= moment),
    )


async def settle(
    session: AsyncSession, row: Wake, moment: datetime, error: str | None
) -> None:
    """Caller holds the row lock until commit. Never insert a replacement."""
    if row.run_id is not None:
        if Reminder.as_utc(row.repeat_until) < moment - CATCH_UP_WINDOW:
            await session.delete(row)
            return
        if not await visible(session, row.guild_id, [row], moment):
            await session.delete(row)
            return
        due = next_slot(row, moment)
        if row.runs_left > 1 and due <= Reminder.as_utc(row.repeat_until):
            row.due_at = due
            row.runs_left -= 1
            row.run_id = uuid4()
            row.claimed_until = None
            row.attempts = 0
            return
    if error is None:
        await session.delete(row)
    else:
        # Never keep prompt material, exception messages or Discord ids.
        row.error = error
        row.note = row.guild_id = row.channel_id = None
        row.claimed_until = row.run_id = row.repeat_until = None
        row.repeat_every_seconds = row.runs_left = None
        row.updated_at = moment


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
            raise plain_error(
                409, f"At most {LIMIT} pending wakes per guild, including series."
            )
        moment = now()
        row = Wake(
            guild_id=guild_id,
            channel_id=data.channel_id,
            note=data.note,
            due_at=data.due(moment),
        )
        if data.repeat_every_seconds is not None:
            row.repeat_every_seconds = data.repeat_every_seconds
            row.runs_left = data.repeat_count or MAX_RUNS
            row.run_id = uuid4()
            row.repeat_until = moment + SERIES_LIFETIME
        gate = await load_gate(db_session)
        names = await blocked_member_names(db_session, gate, guild_id, data.note)
        if gate.carries_blocked_member(data.note, names):
            raise plain_error(403, "This reminder is about someone who opted out.")
        db_session.add(row)
        await db_session.flush()
        result = describe(row, moment)
        await db_session.commit()
        return result

    @get("/guilds/{guild_id:str}", guards=BOT_API_GUARDS)
    async def pending(
        self, db_session: AsyncSession, guild_id: str, recurring: bool = False
    ) -> list[Reminder]:
        moment = now()
        rows = (
            await db_session.scalars(
                select(Wake)
                .where(
                    Wake.guild_id == guild_id,
                    included(moment, recurring),
                )
                .order_by(Wake.due_at, Wake.id)
            )
        ).all()
        return await visible(db_session, guild_id, rows, moment)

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
    async def due(
        self, db_session: AsyncSession, after: str = "", recurring: bool = False
    ) -> list[Due]:
        """Page by whole guilds so a busy or embedded guild cannot starve others."""
        moment = now()
        if not after:
            await db_session.execute(
                delete(Wake).where(
                    Wake.error.is_(None),
                    or_(
                        (
                            Wake.run_id.is_(None)
                            & (Wake.due_at < moment - CATCH_UP_WINDOW)
                        ),
                        Wake.repeat_until < moment - CATCH_UP_WINDOW,
                    ),
                )
            )
            # Expired series wait through a worker rollback just like other
            # due series. A concurrent finish may already hold the row lock.
            expired = await db_session.scalars(
                select(Wake)
                .where(*available(moment, recurring), Wake.attempts >= MAX_ATTEMPTS)
                .with_for_update(skip_locked=True)
            )
            for row in expired:
                await settle(db_session, row, moment, "lease_expired")
            await db_session.execute(
                delete(Wake).where(
                    Wake.error.is_not(None),
                    Wake.updated_at < moment - timedelta(hours=48),
                )
            )
        guilds = (
            select(Wake.guild_id)
            .where(
                *available(moment, recurring),
                Wake.guild_id > after,
                Wake.attempts < MAX_ATTEMPTS,
            )
            .distinct()
            .order_by(Wake.guild_id)
            .limit(PAGE_GUILDS)
        )
        rows = await db_session.execute(
            select(Wake.id, Wake.guild_id, Wake.channel_id)
            .where(
                *available(moment, recurring),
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
        self,
        db_session: AsyncSession,
        guild_id: str,
        wake_id: UUID,
        recurring: bool = False,
    ) -> Reminder | None:
        moment = now()
        row = await db_session.scalar(
            update(Wake)
            .where(
                Wake.guild_id == guild_id,
                Wake.id == wake_id,
                *available(moment, recurring),
                Wake.attempts < MAX_ATTEMPTS,
            )
            .values(claimed_until=moment + LEASE, attempts=Wake.attempts + 1)
            .returning(Wake)
            .execution_options(populate_existing=True, synchronize_session=False)
        )
        if row is None:
            # A stale discovery page can arrive after the final grace period.
            await db_session.execute(
                delete(Wake).where(
                    Wake.guild_id == guild_id,
                    Wake.id == wake_id,
                    Wake.repeat_until < moment - CATCH_UP_WINDOW,
                )
            )
            await db_session.commit()
            return None
        allowed = await visible(db_session, guild_id, [row], moment)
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
        run_id: UUID | None = None,
    ) -> bool:
        """Fence stale completions. A failed attempt waits out its lease."""
        if attempt < 1 or (not success and attempt < MAX_ATTEMPTS):
            return False
        row = await db_session.scalar(
            select(Wake)
            .where(
                Wake.guild_id == guild_id,
                Wake.id == wake_id,
                Wake.run_id == run_id,
                Wake.attempts == attempt,
            )
            .with_for_update()
        )
        if row is None:
            return False
        await settle(db_session, row, now(), None if success else "wake_failed")
        await db_session.commit()
        return True
