"""The web gate and its writers under "replies and mentions only".

The gate reads the full list (version 2). Only a full opt-out or deletion
hides a member as a person (their id and name in other text). Writers with no
evidence that a message was addressed to the bot stay strict: they refuse a
member on "replies and mentions only" as they refuse an opted-out one.

Real SQLite tables, synthetic members only: kai (replies and mentions only)
and nia (no setting).
"""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from datetime import timedelta

from smarter_dev.bot.privacy.blocked_users import first_snowflake
from smarter_dev.web.chat_bot_opt_out import VISIBILITY_ALL
from smarter_dev.web.chat_bot_opt_out import VISIBILITY_REPLIES_AND_MENTIONS
from smarter_dev.web.chat_bot_opt_out import opt_out
from smarter_dev.web.chat_bot_opt_out import set_visibility
from smarter_dev.web.crud import create_memory_note
from smarter_dev.web.handler_memory import persist_handler_memory
from smarter_dev.web.handler_trigger_authors import trigger_author_ids
from smarter_dev.web.models import ChannelHandler
from smarter_dev.web.privacy_gate import load_gate

KAI = "111111111111111111"
NIA = "222222222222222222"
_GUILD = "123456789012345678"
_CHANNEL = "555000111222333444"
_SWITCHED_AT = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
_MORNING = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)


async def test_the_gate_hides_a_selective_members_messages_but_not_the_member(
    db_session,
):
    await set_visibility(
        db_session, KAI, VISIBILITY_REPLIES_AND_MENTIONS, now=_SWITCHED_AT
    )
    gate = await load_gate(db_session)
    later_message = str(first_snowflake(_SWITCHED_AT + timedelta(hours=1)))

    # Messages: only one addressed to the bot is readable.
    assert gate.is_blocked(KAI, later_message)
    assert not gate.is_blocked(KAI, later_message, directed=True)
    # The person: not hidden, so their id survives in other text.
    assert not gate.is_opted_out(KAI)
    assert gate.redact(f"<@{KAI}> asked") == f"<@{KAI}> asked"
    assert gate.blocked_names_in(f"<{KAI}:kai> asked") == set()
    # Writers with no message evidence refuse them.
    assert gate.refuses(KAI)
    assert not gate.refuses(NIA)


async def test_widening_again_reads_later_plain_messages_only(db_session):
    await set_visibility(
        db_session, KAI, VISIBILITY_REPLIES_AND_MENTIONS, now=_SWITCHED_AT
    )
    widened_at = _SWITCHED_AT + timedelta(days=1)
    await set_visibility(db_session, KAI, VISIBILITY_ALL, now=widened_at)
    gate = await load_gate(db_session)

    hidden_plain = str(first_snowflake(widened_at) - 1)
    later_plain = str(first_snowflake(widened_at) + 1)
    assert gate.is_blocked(KAI, hidden_plain)
    assert not gate.is_blocked(KAI, hidden_plain, directed=True)
    assert not gate.is_blocked(KAI, later_plain)
    assert not gate.refuses(KAI)


async def test_an_opt_out_still_hides_the_member_everywhere(db_session):
    await set_visibility(
        db_session, KAI, VISIBILITY_REPLIES_AND_MENTIONS, now=_SWITCHED_AT
    )
    await opt_out(db_session, KAI)
    gate = await load_gate(db_session)

    assert gate.is_opted_out(KAI)
    assert gate.is_blocked(KAI, directed=True)
    assert gate.redact(f"<@{KAI}>") == "@[blocked user]"


async def test_a_memory_note_about_a_selective_member_is_not_kept(db_session):
    await set_visibility(
        db_session, KAI, VISIBILITY_REPLIES_AND_MENTIONS, now=_SWITCHED_AT
    )

    async def note(content: str, about: tuple[str, ...]):
        return await create_memory_note(
            db_session,
            guild_id=_GUILD,
            channel_id=_CHANNEL,
            content=content,
            created_at=_MORNING,
            day_start=_MORNING.replace(hour=0),
            about_user_ids=about,
        )

    assert await note("kai is moving to Lisbon", (KAI,)) is None
    assert await note("nia ships on Fridays", (NIA,)) is not None


async def _counter_handler(db_session) -> ChannelHandler:
    handler = ChannelHandler(
        guild_id=_GUILD,
        channel_id=_CHANNEL,
        name="counter",
        trigger_type="message",
        settings={},
        description="counts",
        script="pass",
        created_by=NIA,
        memory={"last_said": "nothing yet"},
    )
    db_session.add(handler)
    await db_session.flush()
    return handler


async def test_handler_memory_takes_nothing_from_a_selective_members_message(
    db_session,
):
    handler = await _counter_handler(db_session)
    await set_visibility(
        db_session, KAI, VISIBILITY_REPLIES_AND_MENTIONS, now=_SWITCHED_AT
    )

    # The script copied the message text into memory; nothing carries kai's id.
    await persist_handler_memory(
        db_session,
        ChannelHandler,
        handler.id,
        {"last_said": "moving to Lisbon next month"},
        changed=True,
        trigger_author_ids=trigger_author_ids({"author_id": KAI}),
    )
    assert handler.memory == {"last_said": "nothing yet"}

    # Control: the same fire from someone with no setting is saved.
    await persist_handler_memory(
        db_session,
        ChannelHandler,
        handler.id,
        {"last_said": "shipping on Friday"},
        changed=True,
        trigger_author_ids=trigger_author_ids({"author_id": NIA}),
    )
    assert handler.memory == {"last_said": "shipping on Friday"}


def test_trigger_author_ids_reads_every_author_field():
    context = {
        "author_id": KAI,
        "member_id": 333333333333333333,
        "reaction_user_id": None,
        "message_content": "hi",
    }

    assert trigger_author_ids(context) == (KAI, "333333333333333333")
