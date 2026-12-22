"""Site service isolation, privacy and memory wire contract over real storage."""

import asyncio
import threading
from contextlib import asynccontextmanager
from datetime import UTC
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID
from uuid import uuid4

import pytest
import yaml
from litestar import Litestar
from litestar.datastructures import State
from litestar.di import Provide
from litestar.plugins.pydantic import PydanticPlugin
from litestar.testing import AsyncTestClient
from skrift.auth.services import UserPermissions
from skrift.db.services import api_key_service
from sqlalchemy import select

from smarter_dev.web import chat_agent_page_controller
from smarter_dev.web import chat_agent_public
from smarter_dev.web import public_files
from smarter_dev.web.api_native import auth
from smarter_dev.web.api_native import rate_limiting
from smarter_dev.web.api_native.site_memory import SiteMemoryController
from smarter_dev.web.api_native.site_memory import SitePublicMemoryController
from smarter_dev.web.chat_bot_opt_out import opt_out
from smarter_dev.web.models import MAX_MEMORY_NOTE_CHARS
from smarter_dev.web.models import MAX_NOTES_PER_GUILD_PER_DAY
from smarter_dev.web.models import ChatAgentGuildMemory
from smarter_dev.web.models import ChatAgentMemoryNote
from smarter_dev.web.models import ChatBotPurgeRequest
from smarter_dev.web.models import ProactiveFile

GUILD = "123456789012345678"
MEMBER = "111111111111111111"
OTHER = "222222222222222222"
URL = f"/api/site/guilds/{GUILD}/memory"
PUBLIC_URL = "/api/site/memory/public"
MEMBER_URL = f"{URL}/members/{MEMBER}"
AT = datetime(2026, 10, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def fresh_public_cache():
    chat_agent_public._blocks_cache.clear()
    public_files._cache.clear()
    yield
    chat_agent_public._blocks_cache.clear()
    public_files._cache.clear()


@pytest.fixture
async def site_client(db_session, monkeypatch):
    import skrift.auth.services

    @asynccontextmanager
    async def session_factory():
        yield db_session

    key = SimpleNamespace(
        id=uuid4(),
        user_id=uuid4(),
        principal_type="service",
        service_name="site",
        scoped_permission_list=["site-memory"],
        scoped_role_list=[],
        key_prefix="sk_test",
        display_name="site",
    )
    monkeypatch.setattr(api_key_service, "verify_api_key", AsyncMock(return_value=key))
    monkeypatch.setattr(
        skrift.auth.services,
        "get_user_permissions",
        AsyncMock(
            return_value=UserPermissions(
                user_id=str(key.user_id), roles=set(), permissions={"site-memory"}
            )
        ),
    )
    monkeypatch.setattr(auth, "get_db_session_context", session_factory)
    monkeypatch.setattr(rate_limiting, "get_db_session_context", session_factory)
    monkeypatch.setattr(
        rate_limiting,
        "check_rate_limits",
        AsyncMock(
            return_value=rate_limiting.RateLimitDecision(allowed=True, headers={})
        ),
    )
    app = Litestar(
        route_handlers=[SiteMemoryController, SitePublicMemoryController],
        plugins=[PydanticPlugin()],
        dependencies={"db_session": Provide(lambda: db_session, sync_to_thread=False)},
        state=State({"session_maker_class": session_factory}),
    )
    async with AsyncTestClient(app=app) as client:
        client.headers["Authorization"] = "Bearer sk_test"
        yield client, key


def note_uuid(number):
    # A hex letter prevents SQLite UUID numeric affinity from coercing IDs.
    return UUID(f"a0000000-0000-0000-0000-{number:012x}")


async def seed_note(session, content, *, number=1, guild_id=GUILD, at=AT):
    note = ChatAgentMemoryNote(
        id=note_uuid(number),
        guild_id=guild_id,
        channel_id="discord-channel",
        channel_name="general",
        content=content,
        created_at=at,
        updated_at=at,
    )
    session.add(note)
    await session.commit()
    return note


async def seed_memory(session, **values):
    fields = {
        "guild_id": GUILD,
        "content": f"<{MEMBER}:alice> builds things.\n<{OTHER}:bob> waves.",
        "personality": "Curious.",
        "behavior": "Listen first.",
        "revision": 3,
        "last_dream_at": AT,
        "public_page_enabled": True,
    }
    fields.update(values)
    memory = ChatAgentGuildMemory(**fields)
    session.add(memory)
    await session.commit()
    return memory


ROUTES = [
    ("GET", "/blocks"),
    ("GET", f"/members/{MEMBER}"),
    ("POST", f"/members/{MEMBER}/notes"),
    ("GET", "/public"),
]

FILES = PUBLIC_URL + "/files"
FILE = f"{FILES}/{note_uuid(1)}"
ALL_ROUTES = [(method, URL + path) for method, path in ROUTES] + [
    ("GET", PUBLIC_URL),
    ("GET", FILES),
    ("GET", FILE),
]


@pytest.mark.parametrize(("method", "path"), ALL_ROUTES)
@pytest.mark.parametrize("kind", ["missing", "bot", "user", "privacy-only", "unscoped"])
async def test_each_endpoint_rejects_non_site_memory_credentials(
    site_client, method, path, kind
):
    client, key = site_client
    headers = {}
    if kind == "missing":
        headers["Authorization"] = ""
    elif kind == "bot":
        # Even an accidentally over-granted bot key is not the site principal.
        key.service_name = "discord-bot"
    elif kind == "user":
        key.principal_type = "user"
    elif kind == "privacy-only":
        key.scoped_permission_list = ["site-privacy"]
    elif kind == "unscoped":
        key.scoped_permission_list = []
    kwargs = {"json": {"content": "a note"}} if method == "POST" else {}
    response = await client.request(method, path, headers=headers, **kwargs)
    assert response.status_code == 401


async def test_blocks_remove_opted_out_lines_and_keep_metadata(site_client, db_session):
    client, _ = site_client
    await seed_memory(db_session, personality=f"Warm.\n<{OTHER}:bob> likes jokes.")
    await opt_out(db_session, OTHER)
    await db_session.commit()
    response = await client.get(URL + "/blocks")
    assert response.status_code == 200
    body = response.json()
    assert body["content"] == f"<{MEMBER}:alice> builds things."
    assert body["personality"] == "Warm."
    assert body["behavior"] == "Listen first."
    assert body["revision"] == 3
    assert body["last_dream_at"].startswith("2026-10-01")
    assert response.headers["cache-control"] == "private, no-store"


async def test_facts_remove_opted_out_lines_on_blocks_and_public(
    site_client, db_session
):
    client, _ = site_client
    await seed_memory(db_session, facts=f"Pine.\n<{OTHER}:bob> owns the box.")
    await opt_out(db_session, OTHER)
    await db_session.commit()

    blocks = (await client.get(URL + "/blocks")).json()
    public = (await client.get(PUBLIC_URL)).json()

    assert blocks["facts"] == "Pine."
    assert public["facts"] == "Pine." and public["has_facts"] is True


async def test_unsafe_facts_are_masked_on_the_public_route(site_client, db_session):
    client, _ = site_client
    await seed_memory(db_session, facts="<script>unsafe</script>")

    public = (await client.get(PUBLIC_URL)).json()

    assert public["facts"] == "" and public["has_facts"] is True


async def test_empty_and_paused_blocks(site_client, db_session):
    client, _ = site_client
    body = (await client.get(URL + "/blocks")).json()
    assert body["content"] is None and body["revision"] is None
    await seed_memory(db_session, memory_enabled=False)
    body = (await client.get(URL + "/blocks")).json()
    assert body["memory_enabled"] is False
    assert body["content"] is None and body["personality"] is None


@pytest.mark.parametrize("viewer", ["", MEMBER])
async def test_public_matches_page_and_hides_unsafe_block(
    site_client, db_session, viewer
):
    client, _ = site_client
    memory = await seed_memory(db_session, behavior="<script>unsafe</script>")
    await opt_out(db_session, OTHER)
    await db_session.commit()
    chat_agent_public._blocks_cache.clear()
    page_blocks = await chat_agent_page_controller._cached_public_blocks(
        db_session, memory
    )
    response = await client.get(URL + "/public", params={"viewer_discord_ids": viewer})
    assert response.status_code == 200
    body = response.json()
    ids = frozenset([viewer]) if viewer else frozenset()
    for name, block in page_blocks.items():
        assert body[name] == block.shown(ids)
    assert body["behavior"] == ""
    assert "bob" not in body["memory"]
    assert ("alice" in body["memory"]) == bool(viewer)
    assert response.headers["cache-control"] == "private, no-store"
    assert body["revision"] == 3


async def test_public_404_until_this_guild_is_enabled(site_client, db_session):
    client, _ = site_client
    assert (await client.get(URL + "/public")).status_code == 404
    memory = await seed_memory(db_session, public_page_enabled=False)
    assert (await client.get(URL + "/public")).status_code == 404
    memory.public_page_enabled = True
    await db_session.commit()
    assert (await client.get(URL.replace(GUILD, OTHER) + "/public")).status_code == 404


async def test_member_pagination_exact_tags_guild_isolation_and_tied_times(
    site_client, db_session
):
    client, _ = site_client
    for number, content in enumerate(
        [
            f"<{MEMBER}:alice> first",
            f"alice (id {MEMBER}) second",
            f"<@!{MEMBER}> third",
            f"Bare ID {MEMBER}",
            f"<9{MEMBER}:someone else>",
            f"<{OTHER}:bob> unrelated",
        ],
        1,
    ):
        await seed_note(db_session, content, number=number)
    await seed_note(
        db_session, f"<{MEMBER}:alice> other guild", number=7, guild_id=OTHER
    )
    response = await client.get(MEMBER_URL, params={"limit": 2})
    assert response.status_code == 200, response.text
    first = response.json()
    assert [note["id"] for note in first["notes"]] == [
        str(note_uuid(3)),
        str(note_uuid(2)),
    ]
    assert first["notes"][0]["channel_name"] == "general"
    assert first["notes"][0]["created_at"].startswith("2026-10-01")
    second = (
        await client.get(
            MEMBER_URL, params={"limit": 2, "before": first["next_before"]}
        )
    ).json()
    assert [note["id"] for note in second["notes"]] == [str(note_uuid(1))]
    assert second["next_before"] is None
    # Cursor position survives the dream deleting the previous page's anchor.
    await db_session.delete(await db_session.get(ChatAgentMemoryNote, note_uuid(2)))
    await db_session.commit()
    assert (
        await client.get(MEMBER_URL, params={"before": first["next_before"]})
    ).json() == second


async def test_member_notes_hide_lines_about_other_opted_out_members(
    site_client, db_session
):
    client, _ = site_client
    await seed_note(db_session, f"<{MEMBER}:alice> builds.\n<{OTHER}:bob> secret")
    await seed_note(db_session, f"<{MEMBER}:alice> and <{OTHER}:bob> secret", number=2)
    await opt_out(db_session, OTHER)
    await db_session.commit()
    body = (await client.get(MEMBER_URL)).json()
    assert len(body["notes"]) == 1
    assert body["notes"][0]["content"] == f"<{MEMBER}:alice> builds."


@pytest.mark.parametrize("kind", ["opt_out", "purge"])
async def test_opted_out_or_open_purge_member_refused_on_read_and_write(
    site_client, db_session, kind
):
    client, _ = site_client
    if kind == "opt_out":
        await opt_out(db_session, MEMBER)
    else:
        # Exercise the independent purge check without a block-list row.
        db_session.add(ChatBotPurgeRequest(discord_user_id=MEMBER, status="queued"))
    await db_session.commit()
    assert (await client.get(MEMBER_URL)).status_code == 404
    assert (
        await client.post(MEMBER_URL + "/notes", json={"content": "remember me"})
    ).status_code == 404
    assert not (await db_session.scalars(select(ChatAgentMemoryNote))).all()


async def test_site_note_is_member_scoped_and_duplicates_are_not_saved(
    site_client, db_session
):
    client, _ = site_client
    result = await client.post(
        MEMBER_URL + "/notes", json={"content": "I learned about shaders."}
    )
    assert result.status_code == 200
    assert result.json()["saved"] is True
    note = await db_session.get(ChatAgentMemoryNote, UUID(result.json()["id"]))
    assert note.channel_id == note.channel_name == "site"
    assert note.engagement_id is None
    assert note.content == f"<@{MEMBER}> I learned about shaders."
    listed = (await client.get(MEMBER_URL)).json()["notes"]
    assert listed[0]["source"] == "site" and listed[0]["content"] == note.content
    duplicate = await client.post(
        MEMBER_URL + "/notes", json={"content": "I learned about shaders."}
    )
    assert duplicate.json()["reason"] == "duplicate"


async def test_site_note_refuses_other_opted_out_member(site_client, db_session):
    client, _ = site_client
    await opt_out(db_session, OTHER)
    await db_session.commit()
    response = await client.post(
        MEMBER_URL + "/notes", json={"content": f"<{OTHER}:bob> secret"}
    )
    assert response.status_code == 404


async def test_site_note_daily_cap(site_client, db_session):
    client, _ = site_client
    now = datetime.now(UTC)
    db_session.add_all(
        ChatAgentMemoryNote(
            guild_id=GUILD,
            channel_id="site",
            content=f"note {i}",
            created_at=now,
            updated_at=now,
        )
        for i in range(MAX_NOTES_PER_GUILD_PER_DAY)
    )
    await db_session.commit()
    response = await client.post(
        MEMBER_URL + "/notes", json={"content": "one too many"}
    )
    assert response.json()["reason"] == "daily_cap"


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 101}, {"before": "broken"}])
async def test_invalid_pagination_refused(site_client, params):
    client, _ = site_client
    assert (await client.get(MEMBER_URL, params=params)).status_code == 422


@pytest.mark.parametrize(
    "content",
    ["", "  ", "x" * (MAX_MEMORY_NOTE_CHARS + 1), "x" * MAX_MEMORY_NOTE_CHARS],
)
async def test_note_bound_includes_generated_member_reference(site_client, content):
    client, _ = site_client
    assert (
        await client.post(MEMBER_URL + "/notes", json={"content": content})
    ).status_code == 422


@pytest.mark.parametrize(("method", "path"), ALL_ROUTES)
async def test_all_routes_apply_rate_limit(site_client, monkeypatch, method, path):
    client, _ = site_client
    monkeypatch.setattr(
        rate_limiting,
        "check_rate_limits",
        AsyncMock(
            return_value=rate_limiting.RateLimitDecision(
                allowed=False, headers={"Retry-After": "1"}, retry_after_seconds=1
            )
        ),
    )
    kwargs = {"json": {"content": "a note"}} if method == "POST" else {}
    response = await client.request(method, path, **kwargs)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "1"


def test_controller_registered_in_both_apps():
    root = Path(__file__).resolve().parents[2]
    for name in ("app.yaml", "app.development.yaml"):
        config = yaml.safe_load((root / name).read_text())
        assert (
            "smarter_dev.web.api_native.site_memory:SiteMemoryController"
            in config["controllers"]
        )
        assert (
            "smarter_dev.web.api_native.site_memory:SitePublicMemoryController"
            in config["controllers"]
        )


@pytest.mark.parametrize(
    "moment", ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"]
)
async def test_cursor_utc_overflow_is_422(site_client, moment):
    import base64

    client, _ = site_client
    before = base64.urlsafe_b64encode(f"{moment}|{note_uuid(1)}".encode()).decode()
    response = await client.get(MEMBER_URL, params={"before": before})
    assert response.status_code == 422


@pytest.mark.parametrize("length", [21, 22])
@pytest.mark.parametrize(("method", "path"), ROUTES)
async def test_guild_id_cannot_exceed_storage_bound(
    site_client, db_session, length, method, path
):
    client, _ = site_client
    kwargs = {"json": {"content": "a note"}} if method == "POST" else {}
    response = await client.request(
        method, URL.replace(GUILD, "1" * length) + path, **kwargs
    )
    assert response.status_code == 422
    assert not (await db_session.scalars(select(ChatAgentMemoryNote))).all()


async def test_real_skrift_site_key_authorization_on_every_route(
    test_engine, monkeypatch
):
    """Real role sync, key storage/verification and permission resolution."""
    from skrift.auth.services import assign_role_to_user
    from skrift.auth.services import invalidate_user_permissions_cache
    from skrift.auth.services import sync_roles_to_database
    from skrift.db.base import Base as SkriftBase
    from skrift.db.models.user import User

    import smarter_dev.web.roles  # noqa: F401 — sync the actual site-service role
    from smarter_dev.shared.database import async_sessionmaker

    async with test_engine.begin() as connection:
        await connection.run_sync(SkriftBase.metadata.create_all)
    maker = async_sessionmaker(test_engine, expire_on_commit=False)
    async with maker() as session:
        owner = User(email="site-memory@example.test", name="Site", is_active=True)
        denied_owner = User(
            email="no-memory@example.test", name="No memory", is_active=True
        )
        session.add_all([owner, denied_owner])
        await session.commit()
        await sync_roles_to_database(session)
        assert await assign_role_to_user(session, owner.id, "site-service")
        await seed_memory(session)
        session.add(agent_file(1, "example.md"))
        await session.commit()
        keys = {}
        variants = {
            "site": {},
            "bot": {"service_name": "discord-bot"},
            "user": {"principal_type": "user"},
            "missing-scope": {"scoped_permissions": ["site-privacy"]},
            "unscoped": {"scoped_permissions": None},
            "role-only": {"scoped_permissions": None, "scoped_roles": ["site-service"]},
            "owner-denied": {"user_id": denied_owner.id},
        }
        for name, overrides in variants.items():
            options = {
                "user_id": owner.id,
                "display_name": name,
                "principal_type": "service",
                "service_name": "site",
                "scoped_permissions": ["site-memory"],
            }
            options.update(overrides)
            _, keys[name], _ = await api_key_service.create_api_key(session, **options)

    async def provide_db_session():
        async with maker() as session:
            yield session

    monkeypatch.setattr(auth, "get_db_session_context", maker)
    monkeypatch.setattr(rate_limiting, "get_db_session_context", maker)
    monkeypatch.setattr(
        rate_limiting,
        "check_rate_limits",
        AsyncMock(
            return_value=rate_limiting.RateLimitDecision(allowed=True, headers={})
        ),
    )
    app = Litestar(
        route_handlers=[SiteMemoryController, SitePublicMemoryController],
        plugins=[PydanticPlugin()],
        dependencies={"db_session": Provide(provide_db_session)},
        state=State({"session_maker_class": maker}),
    )
    invalidate_user_permissions_cache()
    try:
        async with AsyncTestClient(app=app) as client:
            for name, key in keys.items():
                for method, path in ALL_ROUTES:
                    kwargs = (
                        {"json": {"content": "Real site key note"}}
                        if method == "POST"
                        else {}
                    )
                    response = await client.request(
                        method,
                        path,
                        headers={"Authorization": f"Bearer {key}"},
                        **kwargs,
                    )
                    assert response.status_code == (200 if name == "site" else 401), (
                        name,
                        method,
                        path,
                        response.text,
                    )
    finally:
        invalidate_user_permissions_cache()


@pytest.fixture
def note_selects(db_session):
    from sqlalchemy import event

    statements = []
    engine = db_session.bind.sync_engine

    def record(_connection, _cursor, statement, _parameters, _context, _executemany):
        sql = " ".join(statement.lower().split())
        if sql.startswith("select") and "from chat_agent_memory_notes" in sql:
            statements.append(sql)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


@pytest.mark.parametrize("count", [1000, 1201])
async def test_invisible_history_has_bounded_scans_and_empty_page_cursors(
    site_client, db_session, note_selects, count
):
    client, _ = site_client
    db_session.add_all(
        ChatAgentMemoryNote(
            id=note_uuid(i),
            guild_id=GUILD,
            channel_id="site",
            channel_name="site",
            content=f"<9{MEMBER}:prefix collision> note {i}",
            created_at=AT,
            updated_at=AT,
        )
        for i in range(1, count + 1)
    )
    await db_session.commit()
    response = await client.get(MEMBER_URL, params={"limit": 1})
    assert response.status_code == 200
    first = response.json()
    assert first["notes"] == []
    assert first["next_before"] is not None
    assert len(note_selects) == 5  # 1,000 candidates, in five batches of 200.
    note_selects.clear()
    response = await client.get(
        MEMBER_URL, params={"limit": 1, "before": first["next_before"]}
    )
    assert response.json() == {"notes": [], "next_before": None}
    assert len(note_selects) == (1 if count == 1000 else 2)


async def test_scan_budget_cursor_resumes_after_last_examined_candidate(
    site_client, db_session, note_selects
):
    client, _ = site_client
    db_session.add_all(
        ChatAgentMemoryNote(
            id=note_uuid(i),
            guild_id=GUILD,
            channel_id="site",
            channel_name="site",
            content=f"<9{MEMBER}:prefix collision> note {i}",
            created_at=AT,
            updated_at=AT,
        )
        for i in range(202, 1202)
    )
    await seed_note(
        db_session, f"<{MEMBER}:alice> immediately after the budget", number=201
    )
    first = (await client.get(MEMBER_URL, params={"limit": 1})).json()
    assert first["notes"] == [] and first["next_before"]
    assert len(note_selects) == 5
    note_selects.clear()
    second = (
        await client.get(
            MEMBER_URL, params={"limit": 1, "before": first["next_before"]}
        )
    ).json()
    assert [note["id"] for note in second["notes"]] == [str(note_uuid(201))]
    assert second["next_before"] is None
    assert len(note_selects) == 1


@pytest.mark.parametrize("history_size", [1, 1201])
async def test_public_history_queries_are_shared_cached_and_viewer_independent(
    site_client, db_session, history_size
):
    from sqlalchemy import event

    from smarter_dev.web.models import ChatAgentMemoryRevision

    client, _ = site_client
    memory = await seed_memory(db_session, behavior="historian remembers.")
    db_session.add_all(
        ChatAgentMemoryNote(
            guild_id=OTHER,
            channel_id="site",
            content=f"<333333333333333333:historian> {i}",
            created_at=AT,
            updated_at=AT,
        )
        for i in range(history_size)
    )
    db_session.add_all(
        ChatAgentMemoryRevision(
            guild_id=OTHER,
            content=f"<333333333333333333:historian> {i}",
            revision=i,
        )
        for i in range(history_size)
    )
    await db_session.commit()
    statements = []
    engine = db_session.bind.sync_engine

    def record(_connection, _cursor, statement, _parameters, _context, _executemany):
        sql = " ".join(statement.lower().split())
        if sql.startswith("select") and any(
            f"from {table}" in sql
            for table in ("chat_agent_memory_notes", "chat_agent_memory_revisions")
        ):
            statements.append(sql)

    event.listen(engine, "before_cursor_execute", record)
    try:
        first = (
            await client.get(URL + "/public", params={"viewer_discord_ids": MEMBER})
        ).json()
        assert "alice" in first["memory"] and "bob" not in first["memory"]
        assert first["behavior"] == "a member remembers."
        second = (
            await client.get(URL + "/public", params={"viewer_discord_ids": OTHER})
        ).json()
        assert "bob" in second["memory"] and "alice" not in second["memory"]
        assert len(statements) == 2  # Once each, not once per viewer/request.
        # The page uses this same cached value, not a second copy of the cache.
        blocks = await chat_agent_page_controller._cached_public_blocks(
            db_session, memory
        )
        assert (
            blocks["memory"].shown()
            == (await client.get(URL + "/public")).json()["memory"]
        )
        assert len(statements) == 2
        memory.content += "\nA changed block."
        await db_session.commit()
        assert "changed block" in (await client.get(URL + "/public")).json()["memory"]
        assert len(statements) == 4
        # Expiration recomputes even with unchanged text; viewer renders stay uncached.
        for key, (created, cached) in chat_agent_public._blocks_cache.copy().items():
            chat_agent_public._blocks_cache[key] = (created - 301, cached)
        assert "alice" not in (await client.get(URL + "/public")).json()["memory"]
        assert len(statements) == 6
    finally:
        event.remove(engine, "before_cursor_execute", record)


@pytest.mark.parametrize("viewer", ["", MEMBER, OTHER, f"{MEMBER},{OTHER}"])
async def test_public_alias_matches_guild_endpoint(site_client, db_session, viewer):
    client, _ = site_client
    await seed_memory(db_session)
    params = {"viewer_discord_ids": viewer}
    scoped = await client.get(URL + "/public", params=params)
    alias = await client.get(PUBLIC_URL, params=params)
    assert alias.status_code == scoped.status_code == 200
    assert alias.json() == scoped.json()
    assert alias.json()["guild_id"] == GUILD
    assert alias.headers["cache-control"] == "private, no-store"


async def test_public_alias_404_without_enabled_guild(site_client, db_session):
    client, _ = site_client
    response = await client.get(PUBLIC_URL)
    assert response.status_code == 404
    assert response.json()["detail"] == "Public memory not found"
    memory = await seed_memory(db_session, public_page_enabled=False)
    assert (await client.get(PUBLIC_URL)).status_code == 404
    memory.public_page_enabled = True
    await db_session.commit()
    assert (await client.get(PUBLIC_URL)).status_code == 200
    memory.public_page_enabled = False
    await db_session.commit()
    assert (await client.get(PUBLIC_URL)).status_code == 404


@pytest.mark.parametrize("viewer", ["invalid", "1" * 23, MEMBER + "," + "x" * 2300])
async def test_public_alias_validates_viewer_ids(site_client, viewer):
    client, _ = site_client
    response = await client.get(PUBLIC_URL, params={"viewer_discord_ids": viewer})
    assert response.status_code == 422


HAS_FIELDS = {
    "personality": "has_personality",
    "behavior": "has_behavior",
    "memory": "has_memory",
}
COLUMN = {"personality": "personality", "behavior": "behavior", "memory": "content"}


@pytest.mark.parametrize("block", sorted(HAS_FIELDS))
@pytest.mark.parametrize(
    "text,shown,has",
    [
        # Shown: the block is on the page.
        ("Plain words.", True, True),
        # Masked: the block exists but fails the page check, so it is hidden.
        ("<script>unsafe</script>", False, True),
        # Missing: no block yet.
        (None, False, False),
        ("", False, False),
        # Every line names an opted-out member: nothing is left to show.
        (f"<{OTHER}:bob> waves.", False, False),
    ],
)
@pytest.mark.parametrize("url", [PUBLIC_URL, URL + "/public"])
async def test_public_has_flags_match_page_notice(
    site_client, db_session, block, text, shown, has, url
):
    client, _ = site_client
    memory = await seed_memory(db_session, **{COLUMN[block]: text})
    await opt_out(db_session, OTHER)
    await db_session.commit()
    page_blocks = await chat_agent_page_controller._cached_public_blocks(
        db_session, memory
    )
    body = (await client.get(url)).json()
    assert (body[block] != "") is shown
    assert body[HAS_FIELDS[block]] is has
    # The /chat-agent page's own expression for its notice.
    for name, field in HAS_FIELDS.items():
        assert body[field] is bool(page_blocks[name].masked)


@pytest.mark.parametrize("viewer", ["", MEMBER, OTHER, f"{MEMBER},{OTHER}"])
async def test_public_has_flags_leak_nothing_about_hidden_text(
    site_client, db_session, viewer
):
    """Two different hidden blocks give byte-identical responses, for any
    viewer: the flags carry existence only, never content or length."""
    client, _ = site_client
    params = {"viewer_discord_ids": viewer}
    memory = await seed_memory(db_session, behavior="<script>a</script>")
    first = await client.get(PUBLIC_URL, params=params)
    memory.behavior = "<script>" + "much longer hidden text " * 40 + "</script>"
    await db_session.commit()
    chat_agent_public._blocks_cache.clear()
    second = await client.get(PUBLIC_URL, params=params)
    assert first.status_code == second.status_code == 200
    assert first.content == second.content
    body = first.json()
    assert (body["behavior"], body["has_behavior"]) == ("", True)
    assert {key: type(body[key]) for key in HAS_FIELDS.values()} == dict.fromkeys(
        HAS_FIELDS.values(), bool
    )
    assert set(body) == {
        "guild_id",
        "personality",
        "behavior",
        "memory",
        "facts",
        "has_facts",
        "last_dream_at",
        "revision",
        *HAS_FIELDS.values(),
    }


VIEWER_SETS = ["", MEMBER, OTHER, f"{MEMBER},{OTHER}"]


@pytest.mark.parametrize("block", sorted(HAS_FIELDS))
@pytest.mark.parametrize(
    "text,has",
    [
        # Names the viewer, so the shown text differs per viewer.
        (f"<{MEMBER}:alice> builds things.", True),
        ("<script>unsafe</script>", True),
        (None, False),
        (f"<{OTHER}:bob> waves.", False),
        # Blank lines left between opted-out lines are not a block.
        (f"<{OTHER}:bob> waves.\n\n\n<{OTHER}:bob> again.", False),
    ],
)
async def test_public_has_flags_are_the_same_for_every_viewer(
    site_client, db_session, block, text, has
):
    client, _ = site_client
    blocks = {column: f"Plain {column}." for column in COLUMN.values()}
    await seed_memory(db_session, **{**blocks, COLUMN[block]: text})
    await opt_out(db_session, OTHER)
    await db_session.commit()
    expected = dict.fromkeys(HAS_FIELDS.values(), True)
    expected[HAS_FIELDS[block]] = has
    for viewer in VIEWER_SETS:
        for url in (PUBLIC_URL, URL + "/public"):
            body = (await client.get(url, params={"viewer_discord_ids": viewer})).json()
            assert {field: body[field] for field in HAS_FIELDS.values()} == expected


def agent_file(number, path, content="Notes", guild=GUILD):
    return ProactiveFile(
        id=note_uuid(number),
        path=path,
        content=content,
        guild_id=guild,
        updated_at=AT,
        revision=1,
    )


async def test_files_preserve_duplicate_labels_and_personalize_after_cache(
    site_client, db_session, monkeypatch
):
    client, _ = site_client
    await seed_memory(db_session)
    db_session.add_all(
        [
            agent_file(
                1,
                f"ops/<{MEMBER}:alice>.md",
                f"<{MEMBER}:alice> and <{OTHER}:bob> met Alice and Bob.",
            ),
            agent_file(2, f"ops/<{OTHER}:bob>.md", "Second file"),
        ]
    )
    await db_session.commit()
    check = AsyncMock(wraps=public_files.page_member_names)
    monkeypatch.setattr(public_files, "page_member_names", check)
    for viewer, first, second in [
        (MEMBER, "alice", "a member"),
        (OTHER, "a member", "bob"),
        ("", "a member", "a member"),
    ]:
        params = {"viewer_discord_ids": viewer}
        listing = await client.get(FILES, params=params)
        assert listing.headers["cache-control"] == "private, no-store"
        items = listing.json()["files"]
        assert [item["path"] for item in items] == [
            f"ops/{first}.md",
            f"ops/{second}.md",
        ]
        assert [item["id"] for item in items] == [str(note_uuid(1)), str(note_uuid(2))]
        for item, body in zip(
            items,
            [f"{first} and {second} met a member and a member.", "Second file"],
            strict=True,
        ):
            assert set(item) == {"id", "path", "updated_at"}
            assert datetime.fromisoformat(item["updated_at"]) == AT
            detail = await client.get(f"{FILES}/{item['id']}", params=params)
            assert detail.headers["cache-control"] == "private, no-store"
            assert detail.json() == {**item, "content": body}
    assert check.await_count == 1


async def test_files_hide_paths_lines_and_failed_checks(site_client, db_session):
    client, _ = site_client
    await seed_memory(db_session)
    db_session.add_all(
        [
            agent_file(
                1,
                "visible.md",
                f"Start\n<{OTHER}:quill> gone\n<:Quill> gone\nBob gone\nEnd",
            ),
            agent_file(2, f"hidden/<@{OTHER}>.md"),
            agent_file(3, "dir/<:quill>.md"),
            agent_file(4, "bob/file.md"),
            agent_file(5, "<script>.md"),
            agent_file(6, "other.md", guild=OTHER),
            agent_file(7, "safe.md", "Safe line\n<script>hidden</script>"),
            agent_file(8, "empty.md", f"<@{OTHER}> hidden"),
            agent_file(9, "invalid\u2028path"),
        ]
    )
    await db_session.commit()
    assert len((await client.get(FILES)).json()["files"]) == 6
    await opt_out(db_session, OTHER)
    await db_session.commit()
    items = (await client.get(FILES)).json()["files"]
    assert [item["path"] for item in items] == ["visible.md", "safe.md", "empty.md"]
    assert (await client.get(FILE)).json() == {**items[0], "content": "Start\nEnd"}
    for i, content in [(7, None), (8, "")]:
        assert (await client.get(f"{FILES}/{note_uuid(i)}")).json()[
            "content"
        ] == content
    for file_id in [
        "invalid",
        uuid4(),
        note_uuid(9),
        *(note_uuid(n) for n in range(2, 7)),
    ]:
        response = await client.get(f"{FILES}/{file_id}")
        assert response.status_code == 404
        assert response.json() == {"detail": "Public file not found"}
        assert response.headers["cache-control"] == "private, no-store"


async def test_public_files_recheck_switch_directory_and_cross_file_names(
    site_client, db_session
):
    client, _ = site_client
    memory = await seed_memory(db_session)
    assert (await client.get(FILES)).json() == {"files": []}
    row = agent_file(1, "birds/wren.md", "wren")
    source = agent_file(2, "roster", f"<{MEMBER}:wren>")
    db_session.add_all([row, source])
    await db_session.commit()
    assert (await client.get(FILE)).json()["path"] == "birds/a member.md"
    row.path = "archive/wren.md"
    row.content = "wren moved"
    row.revision += 1
    await db_session.commit()
    edited = (await client.get(FILE)).json()
    assert edited["path"] == "archive/a member.md"
    assert edited["content"] == "a member moved"
    await db_session.delete(source)
    await db_session.commit()
    assert (await client.get(FILE)).json()["path"] == "archive/wren.md"
    memory.facts = f"<{MEMBER}:wren>"
    await db_session.commit()
    assert (await client.get(FILE)).json()["content"] == "a member moved"
    memory.public_page_enabled = False
    await db_session.commit()
    for url in (FILES, FILE):
        assert (await client.get(url)).status_code == 404
    memory.public_page_enabled = True
    await db_session.delete(row)
    await db_session.commit()
    assert (await client.get(FILE)).status_code == 404
    assert (await client.get(FILES)).json() == {"files": []}


async def test_public_file_limits(site_client, db_session):
    client, _ = site_client
    await seed_memory(db_session)
    db_session.add_all(
        agent_file(i, "a/" * 95 + str(i), "x" * 20_000) for i in range(1, 201)
    )
    await db_session.commit()
    assert len((await client.get(FILES)).json()["files"]) == 200
    assert (await client.get(FILE)).json()["content"] == "x" * 20_000
    for url in (FILES, FILE):
        assert (
            await client.get(url, params={"viewer_discord_ids": "bad"})
        ).status_code == 422


@pytest.mark.parametrize("change", ["opt-out", "switch", "unchanged"])
async def test_concurrent_cold_file_reads_recheck_privacy(
    db_session, test_engine, monkeypatch, change
):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    memory = await seed_memory(db_session)
    db_session.add(agent_file(1, f"<{OTHER}:bob>/notes.md"))
    await db_session.commit()
    loop = asyncio.get_running_loop()
    scanning = asyncio.Event()
    release = threading.Event()
    scan = public_files._scan
    revisions = []

    def pause_scan(state, *args):
        result = scan(state, *args)
        revisions.append(state.gate_revision)
        loop.call_soon_threadsafe(scanning.set)
        assert release.wait(10)
        return result

    monkeypatch.setattr(public_files, "_scan", pause_scan)
    monkeypatch.setattr(public_files, "_refresh", asyncio.Lock())
    maker = async_sessionmaker(test_engine, expire_on_commit=False)
    async with maker() as first, maker() as second:
        leader = asyncio.create_task(public_files.public_files(first))
        try:
            await asyncio.wait_for(scanning.wait(), 8)
            waiter = asyncio.create_task(public_files.public_files(second))
            await asyncio.sleep(0)
            assert not waiter.done()
            if change == "opt-out":
                await opt_out(db_session, OTHER)
            elif change == "switch":
                memory.public_page_enabled = False
            await db_session.commit()
        finally:
            release.set()
        left, right = await asyncio.gather(leader, waiter)
    assert left is right
    if change == "switch":
        assert left is None and not public_files._cache
    else:
        assert bool(left.paths) is (change == "unchanged")
        assert list(public_files._cache) == [left.state]
        assert revisions == ([0, 1] if change == "opt-out" else [0])


async def test_file_failures_do_not_log_data(
    site_client, db_session, monkeypatch, caplog
):
    client, _ = site_client
    await seed_memory(db_session)
    db_session.add(agent_file(1, "private-path", "private-text"))
    await db_session.commit()
    caplog.clear()

    def fail(*args):
        raise ValueError("private-path private-text")

    monkeypatch.setattr(public_files, "_scan", fail)
    for url in (FILES, FILE):
        response = await client.get(url)
        assert response.status_code == 503
        assert response.headers["cache-control"] == "private, no-store"
        for value in ("private-path", "private-text"):
            assert value not in response.text and value not in caplog.text


@pytest.mark.parametrize("opted_out", [False, True])
async def test_identifier_boundaries_in_public_files_and_memory(
    site_client, db_session, opted_out
):
    client, _ = site_client
    prose = (
        "_Quill_ left\n__Quill__ left\nsee quill_notes.md\n"
        "see notes_quill.md\ncool\\_user joined\ncool\\.user joined\n"
        "charts and party"
    )
    await seed_memory(
        db_session,
        content=prose,
        facts=f"<{OTHER}:Quill> <{OTHER}:art> <{OTHER}:cool_user> <{OTHER}:cool.user>",
    )
    matched = {
        "members/quill_notes.md": "members/a member_notes.md",
        "notes_quill.md": "notes_a member.md",
        "quill2.md": "a member2.md",
        "2quill.md": "2a member.md",
        "quillNotes.md": "a memberNotes.md",
        "notesQuill.md": "notesa member.md",
        "QuillNotes.md": "a memberNotes.md",
        "cool\\_user.md": "a member.md",
        "cool\\.user.md": "a member.md",
    }
    unchanged = ["charts.md", "party.md", "quillnotes.md"]
    db_session.add_all(
        agent_file(i, path, prose) for i, path in enumerate([*unchanged, *matched], 1)
    )
    if opted_out:
        await opt_out(db_session, OTHER)
    await db_session.commit()
    listing = (await client.get(FILES)).json()["files"]
    expected = unchanged if opted_out else [*unchanged, *matched.values()]
    assert [item["path"] for item in listing] == expected
    body = (
        "charts and party"
        if opted_out
        else (
            "_a member_ left\n__a member__ left\nsee a member_notes.md\n"
            "see notes_a member.md\na member joined\na member joined\ncharts and party"
        )
    )
    assert (await client.get(PUBLIC_URL)).json()["memory"] == body
    assert (await client.get(FILE)).json()["content"] == body
    hidden = await client.get(f"{FILES}/{note_uuid(4)}")
    assert hidden.status_code == (404 if opted_out else 200)


@pytest.mark.parametrize("opted_out", [False, True])
@pytest.mark.parametrize("stored_i", ["i", "İ", "i\u0307", "ı"])
async def test_public_names_with_dotted_i(site_client, db_session, opted_out, stored_i):
    client, _ = site_client
    variants = ["i", "İ", "i\u0307", "I\u0307", "ı"]
    lines = [f"Merhaba {letter}smail, Straße — Al{letter}!" for letter in variants]
    content = "\n".join(["First.", *lines, "Last."])
    await seed_memory(
        db_session,
        content=content,
        facts=f"<{OTHER}:{stored_i}smail> <{OTHER}:Al{stored_i}>",
    )
    paths = [
        path
        for letter in variants
        for path in (f"notes/{letter}smail.md", f"Straße/Al{letter}_notes.md")
    ]
    db_session.add(agent_file(1, "overview.md", content))
    db_session.add_all(agent_file(n, path) for n, path in enumerate(paths, 2))
    if opted_out:
        await opt_out(db_session, OTHER)
    await db_session.commit()

    masked = (
        [] if opted_out else ["Merhaba a member, Straße — a member!"] * len(variants)
    )
    expected = "\n".join(["First.", *masked, "Last."])
    assert (await client.get(PUBLIC_URL)).json()["memory"] == expected
    assert (await client.get(FILE)).json()["content"] == expected
    listing = (await client.get(FILES)).json()["files"]
    labels = (
        []
        if opted_out
        else ["notes/a member.md", "Straße/a member_notes.md"] * len(variants)
    )
    assert [item["path"] for item in listing] == ["overview.md", *labels]
    for n in range(2, len(paths) + 2):
        response = await client.get(f"{FILES}/{note_uuid(n)}")
        if opted_out:
            assert response.status_code == 404
        else:
            assert response.json()["path"] == labels[n - 2]


async def test_checked_body_invalidated_on_next_open(
    site_client, db_session, monkeypatch
):
    client, _ = site_client
    memory = await seed_memory(db_session)
    selected = agent_file(1, "readme.md", "Wren wrote this.\n_Bob_ left.")
    db_session.add(selected)
    await db_session.commit()
    checks = 0
    original = public_files.PublicFiles.check_body

    def counted(self, text):
        nonlocal checks
        checks += 1
        return original(self, text)

    monkeypatch.setattr(public_files.PublicFiles, "check_body", counted)
    for _ in range(2):
        assert (await client.get(FILE)).json()[
            "content"
        ] == "Wren wrote this.\n_a member_ left."
    assert checks == 1
    await opt_out(db_session, OTHER)
    await db_session.commit()
    assert (await client.get(FILE)).json()["content"] == "Wren wrote this."
    db_session.add(agent_file(2, "names.md", f"<{MEMBER}:wren>"))
    await db_session.commit()
    assert (await client.get(FILE)).json()["content"] == "a member wrote this."
    selected.content = "Revised."
    selected.revision += 1
    await db_session.commit()
    assert (await client.get(FILE)).json()["content"] == "Revised."
    assert checks == 4
    memory.public_page_enabled = False
    await db_session.commit()
    assert (await client.get(FILE)).status_code == 404


async def test_directory_and_body_expiry_and_identity_map_refresh(
    site_client, db_session, monkeypatch
):
    from sqlalchemy import update

    client, _ = site_client
    memory = await seed_memory(db_session)
    db_session.add(agent_file(1, "index.md", "Juniper and Maple."))
    await db_session.commit()
    now = 1.0
    monkeypatch.setattr(public_files, "time", SimpleNamespace(monotonic=lambda: now))
    assert (await client.get(FILE)).json()["content"] == "Juniper and Maple."
    await seed_note(db_session, f"<{MEMBER}:juniper>")
    now += 299
    assert (await client.get(FILE)).json()["content"] == "Juniper and Maple."
    now += 1
    assert (await client.get(FILE)).json()["content"] == "a member and Maple."
    # Simulate another writer while this session still holds the old ORM row.
    await db_session.execute(
        update(ChatAgentGuildMemory)
        .where(ChatAgentGuildMemory.guild_id == GUILD)
        .values(facts=f"<{MEMBER}:maple>")
        .execution_options(synchronize_session=False)
    )
    await db_session.commit()
    assert not memory.facts
    assert (await client.get(FILE)).json()["content"] == "a member and a member."
    assert "maple" in memory.facts


@pytest.mark.parametrize("change", ["switch", "edit", "sibling", "unstable", "opt-out"])
async def test_file_changes_between_body_check_and_response(
    site_client, db_session, monkeypatch, change
):
    client, _ = site_client
    memory = await seed_memory(db_session)
    selected = agent_file(1, "wren.md", "Wren saved this.\nBob left.")
    sibling = agent_file(2, "second.md")
    db_session.add_all([selected, sibling])
    await db_session.commit()
    calls = 0

    async def change_after_check(fn, *args):
        nonlocal calls
        checked = await asyncio.to_thread(fn, *args)
        if fn.__name__ != "check_body":
            return checked
        calls += 1
        if calls == 1 or change == "unstable":
            if change == "switch":
                memory.public_page_enabled = False
            elif change == "edit":
                selected.content = "New body"
                selected.revision += 1
            elif change == "opt-out":
                await opt_out(db_session, OTHER)
            else:
                sibling.content = f"<{MEMBER}:wren>"
                sibling.revision += 1
            await db_session.commit()
        return checked

    monkeypatch.setattr(
        public_files, "asyncio", SimpleNamespace(to_thread=change_after_check)
    )
    response = await client.get(FILE)
    if change in {"switch", "edit"}:
        assert response.status_code == 404
        assert calls == 1
        assert "Wren" not in response.text
    else:
        assert calls == 2
        if change == "unstable":
            assert response.status_code == 503
        elif change == "opt-out":
            assert response.json()["content"] == "Wren saved this."
        else:
            assert response.json()["path"] == "a member.md"
            assert response.json()["content"] == "a member saved this.\na member left."
