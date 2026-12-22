"""Bot-only file API, including privacy boundaries and concurrency."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from litestar.di import Provide
from litestar.plugins.pydantic import PydanticPlugin
from litestar.testing import create_async_test_client
from skrift.auth.services import UserPermissions
from sqlalchemy.ext.asyncio import async_sessionmaker

from smarter_dev.web.api_native import proactive_files as files
from smarter_dev.web.chat_bot_purge import add_blocked_user

TOO_LARGE = (
    "That change can't be saved because the file would be too large. Use another file."
)
GUILD = "123456789012345678"
ROOT = "/api/proactive-files/v1"
PATH = f"{ROOT}/guilds/{GUILD}"


@pytest.fixture
async def client(db_session, test_engine, monkeypatch):
    maker = async_sessionmaker(test_engine, expire_on_commit=False)

    async def session():
        async with maker() as db:
            yield db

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
        route_handlers=[files.ProactiveFilesController],
        plugins=[PydanticPlugin()],
        dependencies={"db_session": Provide(session)},
        raise_server_exceptions=True,
    ) as http:
        http.app.state.session_maker_class = maker
        http.headers["Authorization"] = f"Bearer {key}"
        yield http


async def test_bot_only(client):
    del client.headers["Authorization"]
    for op in ["list", "open", "create", "rename", "edit", "delete"]:
        assert (await client.post(PATH + "/" + op, json={})).status_code in (401, 403)


async def test_paths_listing_and_guild_isolation(client):
    async def create(path, content="hello"):
        return await client.post(
            PATH + "/create", json={"path": path, "content": content}
        )

    for bad in (
        "",
        ".",
        "..",
        "a/./b",
        "a/../b",
        "a//b",
        "a/",
        "/a",
        "a\n",
        "a\x7f",
        "\0",
        "x" * 201,
    ):
        assert (await create(bad)).status_code == 400
    assert "200" in (await create("x" * 201)).text
    assert "20,000" in (await create("a", "x" * 20001)).text
    assert (await create("a/b/c", "α\nβ\nγ")).status_code == 200
    assert (await create("é", "x" * 20000)).status_code == 200
    for taken in ("a", "a/b", "a/b/c", "a/b/c/d", "e\u0301"):
        assert (await create(taken)).status_code == 409
    listing = (await client.post(PATH + "/list", json={})).json()["entries"]
    assert listing[0] == {"name": "a", "directory": True}
    assert listing[1]["size"] == 20000 and listing[1]["updated_at"]
    assert "content" not in listing[1]
    assert (await client.post(PATH + "/delete", json={"path": "a"})).status_code == 404
    paged = await client.post(
        PATH + "/open", json={"path": "a/b/c", "start_line": 2, "limit": 1}
    )
    assert paged.json() == {"content": "β\n", "next_line": 3}
    other = PATH.replace(GUILD, "1")
    assert (await client.post(other + "/list", json={})).json() == {"entries": []}
    assert (await client.post(other + "/open", json={"path": "é"})).status_code == 404
    assert (
        await client.post(other + "/create", json={"path": "a", "content": "other"})
    ).is_success
    assert (await create("d/q")).is_success
    assert (await create("a/q")).is_success
    assert (
        await client.post(PATH + "/rename", json={"path": "a", "new_path": "d"})
    ).status_code == 409
    assert (await client.post(PATH + "/open", json={"path": "a/b/c"})).is_success
    assert (
        await client.post(PATH + "/open", json={"path": "d/b/c"})
    ).status_code == 404


async def test_exact_replacement(client):
    path = {"path": "a"}
    assert (
        await client.post(PATH + "/create", json=path | {"content": "a b a"})
    ).is_success

    async def edit(old, new, all_matches=False):
        return await client.post(
            PATH + "/edit",
            json=path | {"old_text": old, "new_text": new, "replace_all": all_matches},
        )

    assert "No match" in (await edit("c", "X")).text
    assert "Multiple" in (await edit("a", "X")).text
    assert (await edit("a", "X" * 10000, True)).json()["detail"] == TOO_LARGE
    assert (await edit("a", "c", True)).is_success
    assert (await edit("c b", "done")).is_success
    assert (await client.post(PATH + "/open", json=path)).json()["content"] == "done c"


async def test_visible_runs_and_hidden_descendants(client, db_session):
    from sqlalchemy import select

    from smarter_dev.web.models import ProactiveFile

    member = "123456789101112131"
    tag = f"<{member}:kai>"
    secret = f"same {tag}\r\n"
    for path, text in [
        ("a/shared", "same\n" + secret + "same\nend"),
        ("a/" + tag, "private"),
    ]:
        assert (
            await client.post(PATH + "/create", json={"path": path, "content": text})
        ).is_success
    await add_blocked_user(db_session, member)
    await db_session.commit()
    shared = {"path": "a/shared"}
    hidden = {"path": "a/" + tag}
    for op, extra in [
        ("open", {}),
        ("edit", {"old_text": "private", "new_text": ""}),
        ("delete", {}),
        ("rename", {"new_path": "z"}),
    ]:
        r = await client.post(PATH + "/" + op, json=hidden | extra)
        assert r.status_code == 404 and r.json()["detail"] == "No such file."
    assert (await client.post(PATH + "/create", json=hidden | {"content": ""})).json()[
        "detail"
    ] == files.UNAVAILABLE
    assert (
        await client.post(PATH + "/rename", json=shared | {"new_path": hidden["path"]})
    ).json()["detail"] == files.UNAVAILABLE
    assert (
        await client.post(PATH + "/create", json={"path": "x", "content": "<:kai>"})
    ).status_code == 403
    listing = (await client.post(PATH + "/list", json={"directory": "a/"})).json()[
        "entries"
    ]
    assert len(listing) == 1 and listing[0]["size"] == len("same\nsame\nend")
    assert (await client.post(PATH + "/open", json=shared)).json()[
        "content"
    ] == "same\nsame\nend"

    async def edit(old, new, all_matches=False):
        return await client.post(
            PATH + "/edit",
            json=shared
            | {"old_text": old, "new_text": new, "replace_all": all_matches},
        )

    assert (await edit("same\nsame", "bad")).json() == (
        await edit("absent", "bad")
    ).json()
    assert (await edit(tag, "bad")).status_code == 409
    assert (await edit("end", tag)).status_code == 403
    assert (await edit("same\n", "joined", True)).status_code == 403
    assert (await edit("same", "next", True)).is_success
    assert (await edit("next\nend", "last")).is_success
    assert (
        await client.post(PATH + "/rename", json={"path": "a", "new_path": "b"})
    ).json() == {"ok": True}
    rows = {r.path: r for r in await db_session.scalars(select(ProactiveFile))}
    assert rows["b/" + tag].content == "private"
    assert rows["b/shared"].content == "next\n" + secret + "last"
    assert rows["b/shared"].revision == 4
    assert (await client.post(PATH + "/delete", json={"path": "b/shared"})).is_success
    assert (await client.post(PATH + "/list", json={})).json() == {"entries": []}


async def test_postgres_serializes_creates_and_edits(monkeypatch):
    """Run against a disposable database, using a private schema per run."""
    import asyncio
    import os
    import runpy
    from pathlib import Path

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from smarter_dev.web.models import ProactiveFile
    from smarter_dev.web.privacy_gate import OptOutGate

    url = os.getenv("FILE_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("set FILE_TEST_POSTGRES_URL for PostgreSQL lock tests")
    schema = "files_" + uuid4().hex
    engine = create_async_engine(
        url, connect_args={"server_settings": {"search_path": schema}}
    )
    maker = async_sessionmaker(engine, expire_on_commit=False)
    controller = files.ProactiveFilesController
    from unittest.mock import AsyncMock
    from unittest.mock import Mock

    gate = Mock(spec=OptOutGate)
    gate.carries_blocked_member.return_value = False
    monkeypatch.setattr(files, "get_guild_memory_blob", AsyncMock(return_value=None))
    monkeypatch.setattr(files, "file_gate", AsyncMock(return_value=(gate, frozenset())))

    async def create(i):
        from smarter_dev.web.api_native.errors import BotApiException

        async with maker() as db:
            try:
                return await controller.create_file.fn(
                    None, db, GUILD, files.Create(path=str(i), content="a b")
                )
            except BotApiException as error:
                assert "200" in str(error.body)
                return None

    async def edit(old):
        async with maker() as db:
            await controller.edit_file.fn(
                None,
                db,
                GUILD,
                files.Edit(path="0", old_text=old, new_text=old.upper()),
            )

    migration = runpy.run_path(
        str(
            Path(__file__).parents[2]
            / "alembic/main/versions/20261221_235900_8cb349f007d2_proactive_files.py"
        )
    )

    def migrate(conn, direction):
        with Operations.context(MigrationContext.configure(conn)):
            migration[direction]()

    try:
        async with engine.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
            await conn.run_sync(migrate, "upgrade")
        async with maker() as db:
            db.add_all(
                ProactiveFile(guild_id=GUILD, path=str(i), content="a b")
                for i in range(199)
            )
            await db.commit()
        results = await asyncio.gather(*(create(i) for i in range(199, 207)))
        assert sum(bool(r) for r in results) == 1
        await asyncio.gather(edit("a"), edit("b"))
        async with maker() as db:
            rows = await files.guild_files(db, GUILD)
            assert len(rows) == 200
            row = next(r for r in rows if r.path == "0")
            assert row.content == "A B" and row.revision == 3
        async with engine.begin() as conn:
            await conn.run_sync(migrate, "downgrade")
            assert (
                await conn.scalar(text("SELECT to_regclass('proactive_files')")) is None
            )
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()


async def test_hidden_move_failure_and_cap_are_private(client, db_session):
    from smarter_dev.web.models import ProactiveFile

    member = "123456789101112131"
    prefix = "a/"
    hidden = prefix + f"<{member}:kai>" + "x" * 160
    db_session.add_all(
        [
            ProactiveFile(guild_id=GUILD, path=prefix + "visible", content="ok"),
            ProactiveFile(guild_id=GUILD, path=hidden, content="private"),
            *(
                ProactiveFile(guild_id=GUILD, path=str(i), content="")
                for i in range(198)
            ),
        ]
    )
    await add_blocked_user(db_session, member)
    await db_session.commit()
    full = await client.post(PATH + "/create", json={"path": "extra", "content": "new"})
    assert full.status_code == 409 and "200" in full.json()["detail"]
    failure = await client.post(
        PATH + "/rename", json={"path": "a", "new_path": "y" * 50}
    )
    assert failure.json() == {"detail": files.UNAVAILABLE}
    assert (await client.post(PATH + "/open", json={"path": "a/visible"})).is_success


async def test_paused_guild_withholds_files_and_preserves_storage(client, db_session):
    from smarter_dev.web.models import ChatAgentGuildMemory
    from smarter_dev.web.models import ProactiveFile

    db_session.add(
        ChatAgentGuildMemory(guild_id=GUILD, content="", memory_enabled=False)
    )
    db_session.add(ProactiveFile(guild_id=GUILD, path="test", content="keep"))
    await db_session.commit()
    for op, body in [
        ("list", {}),
        ("open", {"path": "test"}),
        ("delete", {"path": "test"}),
    ]:
        assert (await client.post(PATH + "/" + op, json=body)).status_code == 403
    assert (await files.guild_files(db_session, GUILD))[0].content == "keep"


async def test_idless_tag_resolves_from_memory_blocks(client, db_session):
    from smarter_dev.web.models import ChatAgentGuildMemory

    member = "123456789101112131"
    db_session.add(ChatAgentGuildMemory(guild_id=GUILD, content=f"<{member}:kai>"))
    await add_blocked_user(db_session, member)
    await db_session.commit()
    assert (
        await client.post(PATH + "/create", json={"path": "file", "content": "<:KAI>"})
    ).status_code == 403
    assert (
        await client.post(
            PATH + "/create", json={"path": "<:KAI>/file", "content": "text"}
        )
    ).status_code == 409


async def test_paths_reject_separators_and_bidi_controls_but_allow_emoji_joiners(
    client,
):
    disallowed = [
        0x2028,
        0x2029,
        0x061C,
        0x200E,
        0x200F,
        *range(0x202A, 0x202F),
        *range(0x2066, 0x206A),
    ]
    for code in disallowed:
        body = {"path": f"before{chr(code)}after", "content": ""}
        assert (await client.post(PATH + "/create", json=body)).status_code == 400
    joined = "team/👩\u200d💻"
    assert (
        await client.post(PATH + "/create", json={"path": joined, "content": ""})
    ).is_success
    rename = {"path": joined, "new_path": "team/a\u202eb"}
    assert (await client.post(PATH + "/rename", json=rename)).status_code == 400
    assert (await client.post(PATH + "/open", json={"path": joined})).is_success


async def test_edit_size_refusal_does_not_disclose_filtered_characters(
    client, db_session
):
    member = "123456789101112131"
    visible = "edit" + "a" * 9000
    protected = f"<{member}:kai>".ljust(10995) + "\n"
    body = {"path": "ops", "content": protected + visible}
    assert (await client.post(PATH + "/create", json=body)).is_success
    await add_blocked_user(db_session, member)
    await db_session.commit()
    listing = (await client.post(PATH + "/list", json={})).json()
    assert listing["entries"][0]["size"] == len(visible)
    edit = {"path": "ops", "old_text": "edit", "new_text": "b" * 500}
    response = await client.post(PATH + "/edit", json=edit)
    assert response.status_code == 400 and response.json()["detail"] == TOO_LARGE
    assert (await files.guild_files(db_session, GUILD))[0].content == body["content"]
