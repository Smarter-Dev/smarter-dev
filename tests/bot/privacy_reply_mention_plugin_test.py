"""The proactive plugin's door from Discord for a "replies and mentions only"
member: a message that mentions the bot or replies to it comes in, marked
addressed; anything else from them becomes a placeholder. Only Discord's own
metadata decides it."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from types import SimpleNamespace

from smarter_dev.bot.plugins import proactive
from smarter_dev.bot.privacy.addressed import REPLY_MESSAGE_TYPE
from smarter_dev.bot.privacy.blocked_users import get_blocked_users

KAI = 111111111111111111
NIA = 222222222222222222
BOT = 999999999999999999
BOT_ID = str(BOT)
BOT_ANSWER_ID = 1000
NIA_QUESTION_ID = 1001


def _author(user_id: int, name: str, *, is_bot: bool = False):
    return SimpleNamespace(id=user_id, username=name, global_name=name, is_bot=is_bot)


BOT_ANSWER = SimpleNamespace(id=BOT_ANSWER_ID, author=_author(BOT, "bot", is_bot=True), type=0)
NIA_QUESTION = SimpleNamespace(id=NIA_QUESTION_ID, author=_author(NIA, "nia"), type=0)


def _from_kai(message_id: int, content: str, **overrides):
    fields = {
        "id": message_id,
        "created_at": datetime(2026, 10, 3, 12, 0, tzinfo=UTC),
        "author": _author(KAI, "kai"),
        "member": None,
        "content": content,
        "type": 0,
        "referenced_message": None,
        "message_reference": None,
        "user_mentions_ids": (),
        "mentions_everyone": False,
        "attachments": [],
        "stickers": [],
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


MENTION = _from_kai(2001, f"<@{BOT}> what does this flag do?", user_mentions_ids=(BOT,))
NO_PING_REPLY = _from_kai(
    2002, "thanks, that worked", type=REPLY_MESSAGE_TYPE, referenced_message=BOT_ANSWER
)
REPLY_TO_NIA = _from_kai(
    2003, "nia, same here", type=REPLY_MESSAGE_TYPE, referenced_message=NIA_QUESTION
)
NAME_AS_TEXT = _from_kai(2004, "the bot said something odd earlier")
EVERYONE = _from_kai(2005, "@everyone standup in 5", mentions_everyone=True)
PLAIN = _from_kai(2006, "anyway, lunch")
REPLY_WITHOUT_TARGET = _from_kai(
    2007,
    "and this one?",
    type=REPLY_MESSAGE_TYPE,
    message_reference=SimpleNamespace(id=BOT_ANSWER_ID),
)


def _selective() -> None:
    get_blocked_users().load(2, [], directed_only_user_ids=[str(KAI)])


def test_a_mention_and_a_no_ping_reply_come_in_marked_addressed():
    _selective()

    mention = proactive.channel_message_from_hikari(MENTION, BOT_ID)
    reply = proactive.channel_message_from_hikari(NO_PING_REPLY, BOT_ID)

    assert not mention.blocked and mention.addressed_to_bot
    assert mention.content.endswith("what does this flag do?")
    assert not reply.blocked and reply.addressed_to_bot
    assert reply.reply_to_id == str(BOT_ANSWER_ID)


def test_messages_not_addressed_to_the_bot_become_placeholders():
    _selective()

    for message in (REPLY_TO_NIA, NAME_AS_TEXT, EVERYONE, PLAIN):
        converted = proactive.channel_message_from_hikari(message, BOT_ID)
        assert converted.blocked, message.content
        assert converted.author_id != str(KAI)


def test_without_the_bot_id_nothing_counts_as_addressed():
    _selective()

    assert proactive.channel_message_from_hikari(MENTION).blocked


def test_a_reply_whose_target_discord_left_out_is_resolved_from_fetched_messages():
    _selective()

    resolved = proactive.channel_message_from_hikari(
        REPLY_WITHOUT_TARGET, BOT_ID, {BOT_ANSWER_ID: BOT}
    )
    unresolved = proactive.channel_message_from_hikari(REPLY_WITHOUT_TARGET, BOT_ID)

    assert not resolved.blocked and resolved.addressed_to_bot
    assert unresolved.blocked


def test_a_full_opt_out_overrides_a_mention():
    get_blocked_users().load(3, [str(KAI)])

    assert proactive.channel_message_from_hikari(MENTION, BOT_ID).blocked


def test_a_selective_member_named_by_others_is_not_redacted():
    _selective()
    nia_names_kai = SimpleNamespace(
        **{**vars(_from_kai(2010, f"ask <@{KAI}>", user_mentions_ids=(KAI,))), "author": _author(NIA, "nia")}
    )

    converted = proactive.channel_message_from_hikari(nia_names_kai, BOT_ID)

    assert converted.content == f"ask <@{KAI}>"
    assert converted.mention_user_ids == (str(KAI),)


def test_a_reply_to_a_selective_members_plain_message_loses_its_reply_marker():
    _selective()
    nia_replies = SimpleNamespace(
        **{
            **vars(_from_kai(2011, "agreed", type=REPLY_MESSAGE_TYPE, referenced_message=PLAIN)),
            "author": _author(NIA, "nia"),
        }
    )
    nia_replies_to_mention = SimpleNamespace(
        **{**vars(nia_replies), "id": 2012, "referenced_message": MENTION}
    )

    hidden_target = proactive.channel_message_from_hikari(nia_replies, BOT_ID)
    shown_target = proactive.channel_message_from_hikari(nia_replies_to_mention, BOT_ID)

    assert hidden_target.reply_to_id is None
    assert hidden_target.replies_to_blocked
    assert shown_target.reply_to_id == str(MENTION.id)
    assert not shown_target.replies_to_blocked


def test_a_recheck_after_narrowing_keeps_only_the_addressed_messages():
    get_blocked_users().load(1, [])
    converted = [
        proactive.channel_message_from_hikari(message, BOT_ID)
        for message in (MENTION, NO_PING_REPLY, REPLY_TO_NIA, PLAIN)
    ]
    assert not any(message.blocked for message in converted)

    _selective()
    kept = proactive.recheck_against_blocked_list(converted, get_blocked_users())

    assert [message.id for message in kept] == [str(MENTION.id), str(NO_PING_REPLY.id)]
