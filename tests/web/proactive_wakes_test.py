"""Exercise the v1 wire, including restart, cancellation and race boundaries."""

from datetime import UTC
from datetime import datetime
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID
from uuid import uuid4

import pytest
from litestar.di import Provide
from litestar.plugins.pydantic import PydanticPlugin
from litestar.testing import create_async_test_client
from skrift.auth.services import UserPermissions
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
    # Exercise the real route guards, substituting only a fixture identity.
    key = "sk_" + "g" * 40
    bot = SimpleNamespace(
        user_id=uuid4(), scoped_permission_list=[], scoped_role_list=[]
    )

    async def verify(db_session, bearer, client_ip=None):
        return bot if bearer == key else None

    async def permissions(session, user_id):
        return UserPermissions(user_id=user_id, permissions={"bot-api"})

    monkeypatch.setattr("skrift.db.services.api_key_service.verify_api_key", verify)
    monkeypatch.setattr("skrift.auth.services.get_user_permissions", permissions)
    async with create_async_test_client(
        route_handlers=[wakes.ProactiveWakesController],
        plugins=[PydanticPlugin()],
        dependencies={"db_session": Provide(session)},
        raise_server_exceptions=True,
    ) as http:
        http.app.state.session_maker_class = maker
        http.headers["Authorization"] = f"Bearer {key}"
        yield http


async def test_no_bot_key_cannot_read_or_claim_wakes(client):
    del client.headers["Authorization"]
    assert (await client.get(PATH)).status_code in (401, 403)
    assert (await client.post(ROOT + "/due")).status_code in (401, 403)
    assert (await client.post(f"{PATH}/{uuid4()}/claim")).status_code in (401, 403)


async def test_overdue_cutoff_is_inclusive_and_stale_pages_cannot_claim(
    client, monkeypatch
):
    expired = (await client.post(PATH, json=NOTE | {"delay_seconds": 1})).json()
    last = (await client.post(PATH, json=NOTE | {"delay_seconds": 2})).json()
    monkeypatch.setattr(wakes, "now", lambda: START + timedelta(days=7, seconds=2))

    # A worker holding a prior discovery result cannot bypass the cutoff.
    assert (await client.post(f"{PATH}/{expired['id']}/claim")).json() is None
    page = (await client.post(ROOT + "/due?after=1")).json()
    assert [r["id"] for r in page] == [last["id"]]
    assert len((await client.get(PATH)).json()) == 2
    assert (await client.post(ROOT + "/due")).json() == page
    assert (await client.get(PATH)).json() == [last]
    assert (await client.post(f"{PATH}/{last['id']}/claim")).json()["attempts"] == 1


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
    for _ in range(25):
        created = await client.post(PATH, json=NOTE | {"delay_seconds": 31 * 86400})
        assert created.status_code == 200
        assert created.json()["due_at"] == "2027-01-21T12:00:00Z"
    assert (
        await client.post(PATH, json=NOTE | {"delay_seconds": 1})
    ).status_code == 409
    assert len((await client.get(PATH)).json()) == 25
    key = created.json()["id"]
    assert not (await client.delete(f"{ROOT}/guilds/999/{key}")).json()
    assert (await client.delete(f"{PATH}/{key}")).json()
    assert not (await client.delete(f"{PATH}/{key}")).json()
    assert len((await client.get(PATH)).json()) == 24


async def test_restart_expiry_and_stale_completion(client, monkeypatch):
    row = (await client.post(PATH, json=NOTE | {"delay_seconds": 2})).json()
    path = PATH + "/" + row["id"]
    assert (await client.post(path + "/claim")).json() is None
    assert (await client.post(ROOT + "/due")).json() == []
    # Restart after a long outage. Discovery never exposes note text.
    late = START + timedelta(days=6)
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


SERIES = NOTE | {"delay_seconds": 60, "repeat_every_seconds": 3600}
LIST = PATH + "?recurring=true"
DISCOVER = ROOT + "/due?recurring=true"


def clock(monkeypatch, moment):
    monkeypatch.setattr(wakes, "now", lambda: moment)


async def create_series(client, **options):
    response = await client.post(PATH, json=SERIES | options)
    assert response.status_code == 200
    return response.json()


async def claim_run(client, row):
    return (await client.post(f"{PATH}/{row['id']}/claim?recurring=true")).json()


async def finish_run(client, row, success=True):
    return (
        await client.post(
            f"{PATH}/{row['id']}/finish",
            params={
                "attempt": row["attempts"],
                "success": success,
                "run_id": row["run_id"],
            },
        )
    ).json()


async def test_series_validation_and_legacy_shape(client):
    for bad in [
        {"repeat_every_seconds": None, "repeat_count": 2},
        {"repeat_every_seconds": 3599},
        {"repeat_every_seconds": 31 * 86400 + 1},
        {"repeat_every_seconds": "3600"},
        {"repeat_count": 0},
        {"repeat_count": 1.5},
        {"repeat_count": "3"},
        {"repeat_count": True},
    ]:
        assert (await client.post(PATH, json=SERIES | bad)).status_code in (400, 422)
    one = (await client.post(PATH, json=NOTE | {"delay_seconds": 5})).json()
    assert set(one) == {"id", "guild_id", "channel_id", "note", "attempts", "due_at"}
    series = await create_series(client, repeat_every_seconds=31 * 86400)
    assert series["runs_left"] is None
    assert series["first_due_at"] == series["due_at"]
    assert (await client.get(PATH)).json() == [one]
    assert (await client.get(LIST)).json() == [one, series]


async def test_rollback_catch_up_grid_lost_ack_and_stale_finish(client, monkeypatch):
    series = await create_series(client, repeat_count=2)
    clock(monkeypatch, START + timedelta(days=15, minutes=44))
    path = PATH + "/" + series["id"]
    assert (await client.post(ROOT + "/due")).json() == []
    assert (await client.post(path + "/claim")).json() is None
    assert (await client.post(DISCOVER)).json() == [
        {key: series[key] for key in ("id", "guild_id", "channel_id")}
    ]
    first = await claim_run(client, series)
    assert first == series | {"attempts": 1}
    assert not (await client.post(path + "/finish?attempt=1&success=true")).json()
    assert await finish_run(client, first)
    assert not await finish_run(client, first)
    assert (await client.post(DISCOVER)).json() == []
    [pending] = (await client.get(LIST)).json()
    assert pending["due_at"] == "2027-01-05T13:01:00Z"
    assert pending["attempts"] == 0 and pending["runs_left"] == 1
    clock(monkeypatch, datetime.fromisoformat(pending["due_at"]))
    second = await claim_run(client, series)
    assert second["attempts"] == 1 and second["run_id"] != first["run_id"]
    assert not await finish_run(client, first)
    assert await finish_run(client, second)
    assert (await client.get(LIST)).json() == []


@pytest.mark.parametrize("crash", [False, True])
async def test_failed_run_advances_and_resets_lease(client, monkeypatch, crash):
    series = await create_series(client)
    for i in range(1, 4):
        clock(monkeypatch, START + i * wakes.LEASE)
        claimed = await claim_run(client, series)
        assert claimed["run_id"] == series["run_id"]
        assert claimed["attempts"] == i
        if not crash or i < 3:
            assert await finish_run(client, claimed, False) == (i == 3)
    clock(monkeypatch, START + 4 * wakes.LEASE)
    assert (await client.post(DISCOVER)).json() == []
    clock(monkeypatch, START + timedelta(hours=1, minutes=1))
    second = await claim_run(client, series)
    assert second["attempts"] == 1 and second["runs_left"] is None
    assert second["run_id"] != claimed["run_id"]
    assert not await finish_run(client, claimed, False)


@pytest.mark.parametrize("count", [None, 1, 10**10])
async def test_years_late_even_on_last_run(client, db_session, monkeypatch, count):
    from smarter_dev.web.retention import run_retention_sweep

    row = await create_series(client, repeat_count=count)
    late = START + timedelta(days=1000, minutes=34)
    clock(monkeypatch, late)
    monkeypatch.setenv("PROACTIVE_AGENT_EXECUTION_MODE", "external")
    await run_retention_sweep(db_session, now=late)
    assert (await client.post(ROOT + "/due")).json() == []
    assert (await client.post(DISCOVER)).json()
    claimed = await claim_run(client, row)
    assert claimed["runs_left"] == count
    assert claimed["due_at"] == row["first_due_at"]
    assert await finish_run(client, claimed)
    assert (await client.post(DISCOVER)).json() == []
    remaining = (await client.get(LIST)).json()
    if count == 1:
        assert remaining == []
    else:
        [pending] = remaining
        assert pending["first_due_at"] == row["first_due_at"]
        assert datetime.fromisoformat(pending["due_at"]) == late + timedelta(minutes=27)
        assert pending["runs_left"] == (None if count is None else count - 1)


async def test_open_ended_unowned_cleanup_without_polling(
    client, db_session, monkeypatch
):
    from smarter_dev.web.retention import run_retention_sweep

    row = await create_series(client)
    monkeypatch.setenv("PROACTIVE_AGENT_EXECUTION_MODE", "external")
    monkeypatch.setenv("PROACTIVE_AGENT_EMBEDDED_GUILD_IDS", GUILD)
    result = await run_retention_sweep(db_session, now=START)
    assert result.counts["unowned_memory_notes"] == 1
    assert await db_session.get(wakes.Wake, UUID(row["id"])) is None


async def test_repeat_count_storage_boundary(client):
    row = await create_series(client, repeat_count=2**63 - 1)
    assert row["runs_left"] == 2**63 - 1
    overflow = await client.post(PATH, json=SERIES | {"repeat_count": 2**63})
    assert overflow.status_code == 400
    assert "repeat_count exceeds storage capacity" in overflow.json()["detail"]


@pytest.mark.parametrize("action", ["cancel", "opt_out", "purge"])
async def test_series_removed_midrun(
    client, db_session, test_engine, monkeypatch, action
):
    from smarter_dev.shared.privacy_purge import PurgeTarget
    from smarter_dev.web.chat_memory_purge import purge_guild_memory

    member = "123456789101112131"
    row = await create_series(client, note=f"Follow up with <{member}:kai>")
    clock(monkeypatch, START + timedelta(minutes=2))
    claimed = await claim_run(client, row)
    if action == "opt_out":
        await add_blocked_user(db_session, member)
        await db_session.commit()
        assert (await client.get(LIST)).json() == []
    elif action == "cancel":
        assert (await client.delete(PATH + "/" + row["id"])).json()
    else:
        await purge_guild_memory(
            async_sessionmaker(test_engine, expire_on_commit=False),
            guild_id=GUILD,
            target=PurgeTarget(user_id=member, names=()),
            now=START,
        )
    assert await finish_run(client, claimed) == (action == "opt_out")
    assert await db_session.get(wakes.Wake, UUID(row["id"])) is None


async def test_repeat_count_includes_first(client, monkeypatch):
    row = await create_series(client, repeat_count=101)
    for i in range(101):
        clock(monkeypatch, START + timedelta(hours=i, minutes=1))
        claimed = await claim_run(client, row)
        assert claimed["runs_left"] == 101 - i
        assert await finish_run(client, claimed)
    assert (await client.get(LIST)).json() == []


async def test_opt_out_between_series_claims_removes_even_a_retry(
    client, db_session, monkeypatch
):
    member = "123456789101112131"
    row = await create_series(client, note=f"Follow up with <{member}:kai>")
    clock(monkeypatch, START + wakes.LEASE)
    assert (await claim_run(client, row))["attempts"] == 1
    await add_blocked_user(db_session, member)
    await db_session.commit()
    clock(monkeypatch, START + 2 * wakes.LEASE)
    assert (await client.get(LIST)).json() == []
    assert await claim_run(client, row) is None
    assert await db_session.get(wakes.Wake, UUID(row["id"])) is None


async def test_open_ended_series_keeps_start_across_many_runs(client, monkeypatch):
    row = await create_series(client, repeat_every_seconds=31 * 86400)
    for index in range(103):
        clock(monkeypatch, START + timedelta(days=31 * index, minutes=1))
        claimed = await claim_run(client, row)
        assert claimed["first_due_at"] == row["due_at"]
        assert claimed["runs_left"] is None
        assert await finish_run(client, claimed)
    assert len((await client.get(LIST)).json()) == 1
