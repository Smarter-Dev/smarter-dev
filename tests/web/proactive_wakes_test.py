"""Exercise the v1 wire, including restart, cancellation and race boundaries."""

from datetime import UTC
from datetime import datetime
from datetime import timedelta
from uuid import UUID

import pytest
from litestar.di import Provide
from litestar.plugins.pydantic import PydanticPlugin
from litestar.testing import create_async_test_client
from sqlalchemy.ext.asyncio import async_sessionmaker

from smarter_dev.web.api_native import proactive_wakes as wakes
from smarter_dev.web.chat_bot_purge import add_blocked_user

GUILD = "123456789012345678"
ROOT = "/api/proactive-wakes/v1"
PATH = f"{ROOT}/guilds/{GUILD}"
NOTE = {"channel_id": "123456789012345679", "note": "Check the build"}
START = datetime(2026, 12, 21, 12, tzinfo=UTC)


@pytest.fixture
async def client(db_session, test_engine, monkeypatch):
    maker = async_sessionmaker(test_engine, expire_on_commit=False)

    async def session():
        async with maker() as db:
            yield db

    monkeypatch.setattr(wakes, "now", lambda: START)
    original = list(wakes.BOT_API_GUARDS)
    wakes.BOT_API_GUARDS.clear()
    try:
        async with create_async_test_client(
            route_handlers=[wakes.ProactiveWakesController],
            plugins=[PydanticPlugin()],
            dependencies={"db_session": Provide(session)},
            raise_server_exceptions=True,
        ) as http:
            yield http
    finally:
        wakes.BOT_API_GUARDS.extend(original)


async def test_boundaries_cap_and_cancel(client):
    for bad in [
        {},
        {"at": START.isoformat()},
        {"at": (START - timedelta(seconds=1)).isoformat()},
        {"at": (START + timedelta(days=31, seconds=1)).isoformat()},
        {"at": "2026-12-22T00:00:00"},
        {"delay_seconds": 0},
        {"delay_seconds": 31 * 86400 + 1},
        {"at": START.isoformat(), "delay_seconds": 1},
        {"delay_seconds": 1, "note": " "},
        {"delay_seconds": 1, "note": "a" * 501},
    ]:
        assert (await client.post(PATH, json=NOTE | bad)).status_code in (400, 422)
    for _ in range(20):
        created = await client.post(PATH, json=NOTE | {"delay_seconds": 31 * 86400})
        assert created.status_code == 200
        assert created.json()["due_at"] == "2027-01-21T12:00:00Z"
    assert (
        await client.post(PATH, json=NOTE | {"delay_seconds": 1})
    ).status_code == 409
    assert len((await client.get(PATH)).json()) == 20
    key = created.json()["id"]
    assert not (await client.delete(f"{ROOT}/guilds/999/{key}")).json()
    assert (await client.delete(f"{PATH}/{key}")).json()
    assert not (await client.delete(f"{PATH}/{key}")).json()
    assert len((await client.get(PATH)).json()) == 19


async def test_restart_expiry_and_stale_completion(client, monkeypatch):
    row = (await client.post(PATH, json=NOTE | {"delay_seconds": 2})).json()
    path = PATH + "/" + row["id"]
    assert (await client.post(path + "/claim")).json() is None
    assert (await client.post(ROOT + "/due")).json() == []
    # Restart after a long outage. Discovery never exposes note text.
    late = START + timedelta(days=33)
    monkeypatch.setattr(wakes, "now", lambda: late)
    assert (await client.post(ROOT + "/due")).json() == [
        {k: row[k] for k in ("id", "guild_id", "channel_id")}
    ]
    assert (await client.post(path + "/claim")).json()["attempts"] == 1
    assert (await client.post(path + "/claim")).json() is None
    assert (await client.post(ROOT + "/due")).json() == []
    monkeypatch.setattr(wakes, "now", lambda: late + wakes.LEASE)
    assert (await client.post(path + "/claim")).json()["attempts"] == 2
    assert not (await client.post(path + "/finish?attempt=1&success=true")).json()
    assert (await client.post(path + "/finish?attempt=2&success=true")).json()
    assert (await client.post(path + "/claim")).json() is None
    assert (await client.get(PATH)).json() == []


@pytest.mark.parametrize("crash", [True, False])
async def test_dead_letter_has_no_note_or_discord_ids(
    client, monkeypatch, db_session, crash
):
    row = (await client.post(PATH, json=NOTE | {"delay_seconds": 1})).json()
    path = PATH + "/" + row["id"]
    for i in range(1, 4):
        monkeypatch.setattr(wakes, "now", lambda i=i: START + i * wakes.LEASE)
        assert (await client.post(path + "/claim")).json()["attempts"] == i
    if not crash:
        assert (await client.post(path + "/finish?attempt=3&success=false")).json()
    monkeypatch.setattr(wakes, "now", lambda: START + 4 * wakes.LEASE)
    assert (await client.post(ROOT + "/due")).json() == []
    assert (await client.post(path + "/claim")).json() is None
    dead = await db_session.get(wakes.Wake, UUID(row["id"]))
    assert dead.error == ("lease_expired" if crash else "wake_failed")
    assert dead.note is dead.guild_id is dead.channel_id is None


async def test_opt_out_between_creation_and_delivery(client, monkeypatch, db_session):
    member = "123456789101112131"
    note = NOTE | {"note": f"Check in with <{member}:kai>", "delay_seconds": 1}
    row = (await client.post(PATH, json=note)).json()
    await add_blocked_user(db_session, member)
    await db_session.commit()
    assert (await client.post(PATH, json=note)).status_code == 403
    assert (await client.get(PATH)).json() == []
    monkeypatch.setattr(wakes, "now", lambda: START + timedelta(days=1))
    assert (await client.post(f"{PATH}/{row['id']}/claim")).json() is None


async def test_concurrent_claimers_one_winner_then_purge_during_dispatch(
    db_session, test_engine, monkeypatch
):
    import asyncio

    from sqlalchemy.ext.asyncio import create_async_engine

    from smarter_dev.shared.privacy_purge import PurgeTarget
    from smarter_dev.web.chat_memory_purge import purge_guild_memory

    monkeypatch.setattr(wakes, "now", lambda: START)
    row = wakes.Wake(
        guild_id=GUILD, channel_id=NOTE["channel_id"], note=NOTE["note"], due_at=START
    )
    db_session.add(row)
    await db_session.commit()
    # Separate connections, not the fixture's single shared StaticPool connection.
    engine = create_async_engine(test_engine.url)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    claim = wakes.ProactiveWakesController.claim.fn
    finish = wakes.ProactiveWakesController.finish.fn

    async def contender():
        async with maker() as session:
            return await claim(None, session, GUILD, row.id)

    try:
        results = await asyncio.gather(contender(), contender())
        assert [r.attempts for r in results if r] == [1]
        await purge_guild_memory(
            maker,
            guild_id=GUILD,
            target=PurgeTarget(user_id="111111111111111111", names=()),
            now=START,
        )
        async with maker() as session:
            assert not await finish(None, session, GUILD, row.id, 1, True)
        assert await contender() is None
        async with maker() as session:
            assert await session.get(wakes.Wake, row.id) is None
    finally:
        await engine.dispose()
