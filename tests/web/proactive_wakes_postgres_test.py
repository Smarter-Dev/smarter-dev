"""Run on a disposable Postgres database with an isolated schema."""

import asyncio
import os
import runpy
from pathlib import Path
from unittest.mock import AsyncMock
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.ext.asyncio import create_async_engine

from alembic.migration import MigrationContext
from alembic.operations import Operations
from smarter_dev.web.api_native import proactive_wakes as wakes
from smarter_dev.web.api_native.errors import BotApiException
from tests.web.proactive_wakes_test import GUILD
from tests.web.proactive_wakes_test import NOTE
from tests.web.proactive_wakes_test import SERIES
from tests.web.proactive_wakes_test import START


async def test_postgres_upgrade_concurrent_cap_finish_and_downgrade(monkeypatch):
    url = os.getenv("WAKE_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("set WAKE_TEST_POSTGRES_URL to verify locks and migration")
    schema = "wakes_" + uuid4().hex
    engine = create_async_engine(
        url, connect_args={"server_settings": {"search_path": schema}}
    )
    maker = async_sessionmaker(engine, expire_on_commit=False)
    controller = wakes.ProactiveWakesController
    gate = Mock()
    gate.carries_blocked_member.return_value = False
    monkeypatch.setattr(wakes, "load_gate", AsyncMock(return_value=gate))
    monkeypatch.setattr(wakes, "blocked_member_names", AsyncMock(return_value=set()))
    monkeypatch.setattr(wakes, "now", lambda: START)

    def migrate(conn, revision, direction="upgrade"):
        versions = Path(__file__).parents[2] / "alembic/main/versions"
        migration = runpy.run_path(str(next(versions.glob(f"*_{revision}_*.py"))))
        if revision == "19d370c66931":
            assert migration["down_revision"] == "8cb349f007d2"
        with Operations.context(MigrationContext.configure(conn)):
            migration[direction]()

    async def create():
        async with maker() as db:
            try:
                return await controller.schedule.fn(
                    None, db, GUILD, wakes.Schedule(**SERIES, repeat_count=2**63 - 1)
                )
            except BotApiException as exc:
                assert exc.status_code == 409
                return None

    async def finish(row):
        async with maker() as db:
            return await controller.finish.fn(
                None, db, GUILD, row.id, 1, True, row.run_id
            )

    try:
        async with engine.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
            await conn.run_sync(migrate, "98d453bc21ae")
            await conn.run_sync(migrate, "8cb349f007d2")
            await conn.execute(
                text(
                    "INSERT INTO proactive_scheduled_wakes (id,guild_id,channel_id,note,due_at) "
                    "VALUES (:id,:guild_id,:channel_id,:note,:due_at)"
                ),
                [
                    dict(NOTE, id=uuid4(), guild_id=GUILD, due_at=START)
                    for _ in range(24)
                ],
            )
            await conn.run_sync(migrate, "19d370c66931")
        results = await asyncio.gather(*(create() for _ in range(8)))
        [row] = [r for r in results if r]
        async with maker() as db:
            assert len(await controller.pending.fn(None, db, GUILD)) == 24
            assert len(await controller.pending.fn(None, db, GUILD, True)) == 25
            monkeypatch.setattr(wakes, "now", lambda: row.due_at)
            assert await controller.claim.fn(None, db, GUILD, row.id, True)
        assert sorted(await asyncio.gather(finish(row), finish(row))) == [False, True]
        async with engine.begin() as conn:
            with pytest.raises(RuntimeError, match="Drain or cancel"):
                await conn.run_sync(migrate, "19d370c66931", "downgrade")
        async with maker() as db:
            pending = await db.get(wakes.Wake, row.id)
            assert pending.runs_left == 2**63 - 2 and pending.attempts == 0
            assert await controller.cancel.fn(None, db, GUILD, row.id)
        async with engine.begin() as conn:
            await conn.run_sync(migrate, "19d370c66931", "downgrade")
            assert (
                await conn.scalar(
                    text("SELECT count(*) FROM proactive_scheduled_wakes")
                )
                == 24
            )
            columns = (
                await conn.execute(
                    text("SELECT * FROM proactive_scheduled_wakes LIMIT 0")
                )
            ).keys()
            assert not {
                "first_due_at",
                "run_id",
                "repeat_every_seconds",
                "runs_left",
            }.intersection(columns)
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()
