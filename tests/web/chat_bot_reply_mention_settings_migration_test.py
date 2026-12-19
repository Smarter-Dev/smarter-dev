"""The "replies and mentions only" migration: the table, and a downgrade that
refuses to expose messages people chose to hide."""

from __future__ import annotations

import importlib.util
from datetime import UTC
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import MetaData
from sqlalchemy import Table
from sqlalchemy import create_engine
from sqlalchemy import inspect

from alembic.migration import MigrationContext
from alembic.operations import Operations

REVISION_PATH = (
    Path(__file__).resolve().parents[2]
    / "alembic/main/versions/20261219_120000_7c3f1a9e5b24_chat_bot_reply_mention_settings.py"
)
TABLE = "chat_bot_reply_mention_settings"
CHOSEN_AT = datetime(2026, 12, 19, tzinfo=UTC)


def _run(conn, step: str) -> None:
    spec = importlib.util.spec_from_file_location("reply_mention_revision", REVISION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(conn)):
        getattr(module, step)()


@pytest.fixture
def connection(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    with engine.connect() as conn:
        _run(conn, "upgrade")
        yield conn
    engine.dispose()


def test_the_table_holds_only_the_id_the_setting_and_times(connection):
    columns = {c["name"]: c for c in inspect(connection).get_columns(TABLE)}
    assert set(columns) == {
        "discord_user_id",
        "replies_and_mentions_only",
        "all_from",
        "created_at",
        "updated_at",
    }
    assert columns["discord_user_id"]["type"].length == 22
    assert columns["all_from"]["nullable"] is True


def test_the_downgrade_refuses_while_anyone_has_a_setting(connection):
    settings = Table(TABLE, MetaData(), autoload_with=connection)
    connection.execute(
        settings.insert().values(
            discord_user_id="111111111111111111",
            replies_and_mentions_only=True,
            created_at=CHOSEN_AT,
            updated_at=CHOSEN_AT,
        )
    )
    with pytest.raises(RuntimeError, match="chose to hide"):
        _run(connection, "downgrade")
    assert TABLE in inspect(connection).get_table_names()


def test_the_downgrade_runs_on_an_empty_table(connection):
    _run(connection, "downgrade")
    assert TABLE not in inspect(connection).get_table_names()
