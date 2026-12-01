"""Tests for the bot permission check on the Code Jams admin page."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from smarter_dev.web.discord_admin_client import DiscordAdminClient
from smarter_dev.web.discord_admin_client import DiscordGuildDetail
from smarter_dev.web.discord_admin_client import DiscordRole
from smarter_dev.web.jams import permission_check as check
from smarter_dev.web.models import JamDiscordSetup
from tests.web.jam_helpers import discord_error

GUILD = "100"
BOT = "900"
BOT_ROLE = "200"
JAMMER = "300"
CATEGORY, NEWS, CHAT, FORUM = "400", "401", "402", "403"

_DOCS = Path(__file__).resolve().parents[2] / "docs" / "code-jams.md"

# Everything the jam uses anywhere, as one server-level role would grant it.
EVERYTHING = 0
for _need in check.NEEDS:
    EVERYTHING |= _need.bit


def _role(
    role_id: str,
    permissions: int = 0,
    position: int = 1,
    *,
    name: str | None = None,
    mentionable: bool = False,
    managed: bool = False,
) -> DiscordRole:
    return DiscordRole(
        id=role_id,
        name=name or f"role-{role_id}",
        color=0,
        position=position,
        managed=managed,
        mentionable=mentionable,
        permissions=permissions,
    )


def _overwrite(target: str, *, allow: int = 0, deny: int = 0, member=False) -> dict:
    return {
        "id": target,
        "type": 1 if member else 0,
        "allow": str(allow),
        "deny": str(deny),
    }


def _channel(channel_id: str, name: str, kind: int, *overwrites: dict) -> dict:
    return {
        "id": channel_id,
        "name": name,
        "type": kind,
        "parent_id": None if kind == 4 else CATEGORY,
        "permission_overwrites": list(overwrites),
    }


def _facts(
    *,
    bot: int = EVERYTHING,
    everyone: int = 0,
    owner: str = "1",
    bot_position: int = 5,
    jammer_position: int = 1,
    jammer_mentionable: bool = False,
    overwrites: dict[str, list[dict]] | None = None,
    extra_roles: tuple[DiscordRole, ...] = (),
    channels: tuple[dict, ...] | None = None,
) -> check.GuildFacts:
    overwrites = overwrites or {}
    if channels is None:
        channels = (
            _channel(CATEGORY, "Code Jams", 4, *overwrites.get(CATEGORY, [])),
            _channel(NEWS, "jam-news", 0, *overwrites.get(NEWS, [])),
            _channel(CHAT, "jam-chat", 0, *overwrites.get(CHAT, [])),
            _channel(FORUM, "entries", 15, *overwrites.get(FORUM, [])),
        )
    return check.GuildFacts(
        guild_id=GUILD,
        owner_id=owner,
        bot_user_id=BOT,
        bot_role_ids=frozenset({BOT_ROLE}),
        roles=(
            _role(GUILD, everyone, 0),
            _role(BOT_ROLE, bot, bot_position),
            _role(JAMMER, 0, jammer_position, mentionable=jammer_mentionable),
            *extra_roles,
        ),
        channels=channels,
    )


# A server with the category and a general channel, and no jam channel.
_BARE = (
    _channel(CATEGORY, "Code Jams", 4),
    {"id": "500", "name": "general", "type": 0, "parent_id": None},
)


def _setup(**ids) -> JamDiscordSetup:
    values = {
        "category_id": CATEGORY,
        "news_channel_id": NEWS,
        "chat_channel_id": CHAT,
        "showcase_channel_id": FORUM,
        "role_id": JAMMER,
    }
    return JamDiscordSetup(guild_id=GUILD, **{**values, **ids})


def _lines(report: check.PermissionReport) -> dict[tuple[str, str], check.Line]:
    return {
        (group.label, line.permission): line
        for group in report.groups
        for line in group.lines
    }


def _missing(report: check.PermissionReport) -> set[tuple[str, str]]:
    return {key for key, line in _lines(report).items() if not line.ok}


# -- Working out the permissions ----------------------------------------------


def test_a_bot_with_everything_passes_every_row():
    report = check.check_permissions(_facts(), _setup())

    assert report.ok
    assert not report.administrator
    assert [group.label for group in report.groups] == [
        "Server",
        "#jam-news",
        "#jam-chat",
        "#entries",
    ]
    # One row per need, plus the role order.
    assert sum(len(group.lines) for group in report.groups) == len(check.NEEDS) + 1


def test_a_bot_with_nothing_misses_every_row_and_says_what_to_change():
    report = check.check_permissions(_facts(bot=0), _setup())

    lines = _lines(report)
    # Every row but one: the channels all exist, so none has to be made.
    assert report.missing == len(check.NEEDS) - 1
    assert lines[("Server", "Manage Channels")].ok
    assert lines[("Server", "Manage Roles")].fix == (
        "In Server Settings, Roles, turn on Manage Roles for the bot's role."
    )
    assert lines[("#jam-chat", "Create Private Threads")].fix == (
        "In #jam-chat, allow Create Private Threads for the bot's role."
    )
    assert lines[("#entries", "Manage Permissions")].fix == (
        "In #entries, allow Manage Permissions for the bot's role."
    )


def test_administrator_has_everything_whatever_the_channels_deny():
    deny_all = [
        _overwrite(GUILD, deny=EVERYTHING),
        _overwrite(BOT_ROLE, deny=EVERYTHING),
    ]
    facts = _facts(
        bot=check.ADMINISTRATOR, overwrites={NEWS: deny_all, FORUM: deny_all}
    )

    report = check.check_permissions(facts, _setup())

    assert report.ok
    assert report.administrator


def test_the_owner_has_everything_and_needs_no_role_order():
    facts = _facts(bot=0, owner=BOT, bot_position=1, jammer_position=9)

    report = check.check_permissions(facts, _setup())

    assert report.ok
    assert report.administrator


def test_everyone_permissions_count_for_the_bot():
    facts = _facts(bot=0, everyone=EVERYTHING)

    assert check.check_permissions(facts, _setup()).ok


def test_an_everyone_deny_in_a_channel_takes_the_permission_there_only():
    facts = _facts(overwrites={NEWS: [_overwrite(GUILD, deny=check.SEND_MESSAGES)]})

    report = check.check_permissions(facts, _setup())

    assert _missing(report) == {("#jam-news", "Send Messages")}


def test_a_role_allow_beats_the_everyone_deny():
    facts = _facts(
        overwrites={
            NEWS: [
                _overwrite(GUILD, deny=check.SEND_MESSAGES),
                _overwrite(BOT_ROLE, allow=check.SEND_MESSAGES),
            ]
        }
    )

    assert check.check_permissions(facts, _setup()).ok


def test_a_role_deny_beats_the_everyone_allow():
    facts = _facts(
        overwrites={
            NEWS: [
                _overwrite(GUILD, allow=check.SEND_MESSAGES),
                _overwrite(BOT_ROLE, deny=check.SEND_MESSAGES),
            ]
        }
    )

    report = check.check_permissions(facts, _setup())

    assert _missing(report) == {("#jam-news", "Send Messages")}


def test_the_member_overwrite_is_applied_last():
    allowed = _facts(
        overwrites={
            NEWS: [
                _overwrite(BOT_ROLE, deny=check.SEND_MESSAGES),
                _overwrite(BOT, allow=check.SEND_MESSAGES, member=True),
            ]
        }
    )
    denied = _facts(
        overwrites={
            NEWS: [
                _overwrite(BOT_ROLE, allow=check.SEND_MESSAGES),
                _overwrite(BOT, deny=check.SEND_MESSAGES, member=True),
            ]
        }
    )

    assert check.check_permissions(allowed, _setup()).ok
    assert _missing(check.check_permissions(denied, _setup())) == {
        ("#jam-news", "Send Messages")
    }


def test_an_overwrite_for_another_role_or_member_changes_nothing():
    facts = _facts(
        overwrites={
            NEWS: [
                _overwrite("777", deny=EVERYTHING),
                _overwrite("778", deny=EVERYTHING, member=True),
                # A member overwrite that happens to carry the role's id.
                _overwrite(BOT_ROLE, deny=EVERYTHING, member=True),
            ]
        }
    )

    assert check.check_permissions(facts, _setup()).ok


def test_a_category_overwrite_is_not_added_to_its_channels():
    facts = _facts(overwrites={CATEGORY: [_overwrite(GUILD, deny=EVERYTHING)]})

    assert check.check_permissions(facts, _setup()).ok


def test_without_view_channel_nothing_in_the_channel_works():
    facts = _facts(overwrites={CHAT: [_overwrite(BOT_ROLE, deny=check.VIEW_CHANNEL)]})

    report = check.check_permissions(facts, _setup())

    chat = [line for key, line in _lines(report).items() if key[0] == "#jam-chat"]
    assert chat and all(not line.ok for line in chat)
    assert {line.fix for line in chat} == {
        "In #jam-chat, allow View Channel for the bot's role."
    }
    assert report.missing == len(chat)


# -- The forum closed between jams ---------------------------------------------


def test_a_closed_forum_can_be_opened_by_a_bot_with_send_messages_in_the_server():
    """The forum's own deny does not count against changing it."""
    facts = _facts(overwrites={FORUM: [_overwrite(GUILD, deny=check.SEND_MESSAGES)]})

    assert check.check_permissions(facts, _setup()).ok


def test_the_category_can_give_what_the_server_does_not():
    facts = _facts(
        bot=EVERYTHING & ~check.SEND_MESSAGES,
        overwrites={
            CATEGORY: [_overwrite(BOT_ROLE, allow=check.SEND_MESSAGES)],
            FORUM: [_overwrite(GUILD, deny=check.SEND_MESSAGES)],
            NEWS: [_overwrite(BOT_ROLE, allow=check.SEND_MESSAGES)],
            CHAT: [_overwrite(BOT_ROLE, allow=check.SEND_MESSAGES)],
        },
    )

    assert check.check_permissions(facts, _setup()).ok


def test_the_server_is_enough_whatever_the_category_denies():
    facts = _facts(
        overwrites={
            CATEGORY: [_overwrite(BOT_ROLE, deny=check.SEND_MESSAGES)],
            FORUM: [_overwrite(GUILD, deny=check.SEND_MESSAGES)],
        }
    )

    assert check.check_permissions(facts, _setup()).ok


def test_a_closed_forum_is_fine_once_the_bot_role_is_allowed_both():
    facts = _facts(
        bot=EVERYTHING & ~check.SEND_MESSAGES & ~check.MANAGE_ROLES,
        overwrites={
            FORUM: [
                _overwrite(GUILD, deny=check.SEND_MESSAGES),
                _overwrite(BOT_ROLE, allow=check.SEND_MESSAGES | check.MANAGE_ROLES),
            ],
            NEWS: [_overwrite(BOT_ROLE, allow=check.SEND_MESSAGES)],
            CHAT: [_overwrite(BOT_ROLE, allow=check.SEND_MESSAGES)],
        },
    )

    report = check.check_permissions(facts, _setup())

    # Manage Roles is still missing in the server; the forum rows pass.
    assert _missing(report) == {("Server", "Manage Roles")}


def test_create_posts_only_in_the_forum_is_not_enough_to_change_it():
    """Without Manage Permissions by name, Discord wants it higher up too."""
    facts = _facts(
        bot=EVERYTHING & ~check.SEND_MESSAGES,
        overwrites={
            FORUM: [_overwrite(BOT_ROLE, allow=check.SEND_MESSAGES)],
            NEWS: [_overwrite(BOT_ROLE, allow=check.SEND_MESSAGES)],
            CHAT: [_overwrite(BOT_ROLE, allow=check.SEND_MESSAGES)],
        },
    )

    report = check.check_permissions(facts, _setup())

    assert _missing(report) == {("#entries", "Create Posts")}
    assert _lines(report)[("#entries", "Create Posts")].fix == (
        "In Server Settings, Roles, turn on Send Messages (it is Create Posts in "
        "a forum) for the bot's role, or in #entries add the bot's role and "
        "allow it Manage Permissions."
    )


# -- Role order ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("bot_position", "jammer_position", "ok"),
    [(5, 1, True), (2, 2, False), (1, 6, False)],
)
def test_the_bot_role_must_be_above_the_jammer_role(bot_position, jammer_position, ok):
    facts = _facts(bot_position=bot_position, jammer_position=jammer_position)

    line = _lines(check.check_permissions(facts, _setup()))[
        ("Server", "Bot's role above Jammer")
    ]

    assert line.ok is ok
    assert line.fix == (
        "" if ok else "In Server Settings, Roles, drag the bot's role above Jammer."
    )


def test_role_order_binds_an_administrator_too():
    facts = _facts(bot=check.ADMINISTRATOR, bot_position=1, jammer_position=6)

    report = check.check_permissions(facts, _setup())

    assert _missing(report) == {("Server", "Bot's role above Jammer")}


def test_no_jammer_role_yet_is_not_a_missing_row():
    report = check.check_permissions(_facts(), _setup(role_id=None))

    line = _lines(report)[("Server", "Bot's role above Jammer")]
    assert line.ok
    assert "does not exist yet" in line.why


# -- Before setup --------------------------------------------------------------


def test_before_setup_the_server_permissions_stand_in_for_each_channel():
    facts = _facts(bot=EVERYTHING & ~check.MENTION_EVERYONE, channels=_BARE)
    setup = JamDiscordSetup(guild_id=GUILD)

    report = check.check_permissions(facts, setup)

    assert [group.label for group in report.groups] == [
        "Server",
        "#jam-news",
        "#jam-chat",
        "#jam-showcase",
    ]
    assert all("Check again after setup" in group.note for group in report.groups[1:])
    assert not report.groups[0].note
    mention = "Mention @everyone, @here and All Roles"
    assert _missing(report) == {("#jam-news", mention), ("#jam-chat", mention)}
    assert _lines(report)[("#jam-news", mention)].fix.startswith("In Server Settings")


def test_a_stored_channel_that_is_gone_is_treated_as_not_made():
    report = check.check_permissions(
        _facts(channels=_BARE), _setup(chat_channel_id="555")
    )

    chat = report.groups[2]
    assert chat.label == "#jam-chat"
    assert "does not exist yet" in chat.note


def test_before_setup_a_channel_setup_will_reuse_is_checked_as_it_is():
    """Same name and kind, inside the jam category: setup takes it over."""
    facts = _facts(overwrites={NEWS: [_overwrite(BOT_ROLE, deny=check.SEND_MESSAGES)]})

    report = check.check_permissions(facts, JamDiscordSetup(guild_id=GUILD))

    assert _missing(report) == {("#jam-news", "Send Messages")}
    news, chat, showcase = report.groups[1:]
    assert "It will use this one" in news.note
    assert "It will use this one" in chat.note
    # The forum here is not named #jam-showcase, so setup would make one.
    assert "does not exist yet" in showcase.note


@pytest.mark.parametrize(
    "channel",
    [
        # Outside the jam category.
        {"id": "501", "name": "jam-news", "type": 0, "parent_id": "999"},
        # A voice channel of the name.
        {"id": "501", "name": "jam-news", "type": 2, "parent_id": CATEGORY},
        {"id": "501", "name": "Jam-News", "type": 0, "parent_id": CATEGORY},
    ],
)
def test_before_setup_a_channel_setup_would_not_reuse_is_ignored(channel):
    deny = [_overwrite(GUILD, deny=EVERYTHING)]
    facts = _facts(
        channels=(_BARE[0], {**channel, "permission_overwrites": deny}),
    )

    report = check.check_permissions(facts, JamDiscordSetup(guild_id=GUILD))

    assert report.ok
    assert "does not exist yet" in report.groups[1].note


def test_a_stored_channel_of_the_wrong_kind_is_treated_as_not_made():
    """Setup makes a new one in that case, so the old one's settings are moot."""
    report = check.check_permissions(_facts(), _setup(showcase_channel_id=NEWS))

    assert "does not exist yet" in report.groups[3].note


def test_before_setup_an_existing_jammer_role_is_checked_for_its_place():
    facts = _facts(
        bot_position=2,
        extra_roles=(_role("301", 0, 7, name="jammer"),),
    )

    report = check.check_permissions(facts, _setup(role_id=None))

    line = _lines(report)[("Server", "Bot's role above Jammer")]
    assert not line.ok
    assert "drag the bot's role above Jammer" in line.fix


@pytest.mark.parametrize(
    "role",
    [
        _role("301", check.SEND_MESSAGES, 1, name="Jammer"),
        _role("301", 0, 1, name="Jammer", managed=True),
    ],
)
def test_a_jammer_role_setup_refuses_is_a_missing_row(role):
    report = check.check_permissions(_facts(extra_roles=(role,)), _setup(role_id=None))

    line = _lines(report)[("Server", "Bot's role above Jammer")]
    assert not line.ok
    assert "Rename that role or clear its permissions" in line.fix


# -- Rows that are not needed as things stand ---------------------------------


def test_a_mentionable_jammer_role_needs_no_mention_permission():
    mention = "Mention @everyone, @here and All Roles"
    bot = EVERYTHING & ~check.MENTION_EVERYONE
    needed = check.check_permissions(_facts(bot=bot), _setup())
    not_needed = check.check_permissions(
        _facts(bot=bot, jammer_mentionable=True), _setup()
    )

    assert _missing(needed) == {("#jam-news", mention), ("#jam-chat", mention)}
    assert not_needed.ok
    assert "anyone can mention it" in _lines(not_needed)[("#jam-chat", mention)].why


def test_a_mentionable_role_does_not_make_up_for_view_channel():
    facts = _facts(
        bot=EVERYTHING & ~check.MENTION_EVERYONE,
        jammer_mentionable=True,
        overwrites={CHAT: [_overwrite(BOT_ROLE, deny=check.VIEW_CHANNEL)]},
    )

    report = check.check_permissions(facts, _setup())

    assert not _lines(report)[
        ("#jam-chat", "Mention @everyone, @here and All Roles")
    ].ok


def test_server_manage_channels_is_needed_only_while_a_piece_is_missing():
    bot = EVERYTHING & ~check.MANAGE_CHANNELS
    allow = [_overwrite(BOT_ROLE, allow=check.MANAGE_CHANNELS)]
    made = check.check_permissions(_facts(bot=bot, overwrites={FORUM: allow}), _setup())
    one_gone = check.check_permissions(
        _facts(bot=bot, overwrites={FORUM: allow}), _setup(chat_channel_id=None)
    )
    no_category = check.check_permissions(_facts(bot=bot, channels=_BARE[1:]), _setup())

    assert made.ok
    assert "does not need this now" in _lines(made)[("Server", "Manage Channels")].why
    # #jam-chat is found by its name, so nothing has to be made here either.
    assert one_gone.ok
    line = _lines(no_category)[("Server", "Manage Channels")]
    assert not line.ok
    assert line.fix == (
        "In Server Settings, Roles, turn on Manage Channels for the bot's role."
    )


# -- What the fix says ---------------------------------------------------------


def test_a_deny_on_the_bot_itself_is_named_as_the_thing_to_change():
    facts = _facts(
        overwrites={
            NEWS: [_overwrite(BOT, deny=check.SEND_MESSAGES, member=True)],
            CHAT: [_overwrite(BOT, deny=check.VIEW_CHANNEL, member=True)],
        }
    )

    lines = _lines(check.check_permissions(facts, _setup()))

    assert lines[("#jam-news", "Send Messages")].fix == (
        "In #jam-news, the entry for the bot itself denies Send Messages. "
        "Allow it there, or remove that entry."
    )
    assert lines[("#jam-chat", "Manage Threads")].fix == (
        "In #jam-chat, the entry for the bot itself denies View Channel. "
        "Allow it there, or remove that entry."
    )


def test_a_deny_on_another_member_does_not_change_the_fix():
    facts = _facts(
        bot=EVERYTHING & ~check.SEND_MESSAGES,
        overwrites={NEWS: [_overwrite("778", deny=check.SEND_MESSAGES, member=True)]},
    )

    lines = _lines(check.check_permissions(facts, _setup()))

    assert lines[("#jam-news", "Send Messages")].fix == (
        "In #jam-news, allow Send Messages for the bot's role."
    )


def test_manage_threads_in_the_chat_says_it_adds_members():
    need = next(
        n for n in check.NEEDS if n.place == "chat" and n.bit == check.MANAGE_THREADS
    )

    assert "adds members to a team thread" in need.why


# -- Reading from Discord ------------------------------------------------------


class _Reads:
    """A client with the reads the check uses and nothing that writes."""

    def __init__(self, facts: check.GuildFacts) -> None:
        self.facts = facts
        self.calls: list[str] = []
        self.fail: dict[str, Exception] = {}
        self.hang = False

    async def _answer(self, name: str):
        self.calls.append(name)
        if self.hang:
            await asyncio.sleep(3600)
        if name in self.fail:
            raise self.fail[name]

    async def get_bot_user_id(self) -> str:
        await self._answer("get_bot_user_id")
        return self.facts.bot_user_id

    async def get_guild(self, guild_id: str) -> DiscordGuildDetail:
        await self._answer("get_guild")
        return DiscordGuildDetail(
            id=guild_id,
            name="Guild",
            icon=None,
            owner_id=self.facts.owner_id,
            member_count=1,
            description=None,
        )

    async def get_guild_roles(self, guild_id: str) -> list[DiscordRole]:
        await self._answer("get_guild_roles")
        return list(self.facts.roles)

    async def get_member_role_ids(self, guild_id: str, user_id: str) -> list[str]:
        await self._answer("get_member_role_ids")
        assert user_id == self.facts.bot_user_id
        return sorted(self.facts.bot_role_ids)

    async def get_guild_channel_objects(self, guild_id: str) -> list[dict]:
        await self._answer("get_guild_channel_objects")
        return list(self.facts.channels)


async def test_the_check_reads_the_guild_and_reports():
    reads = _Reads(_facts(bot=EVERYTHING & ~check.MANAGE_THREADS))

    report = await check.run_permission_check(reads, _setup())

    assert not report.error
    assert _missing(report) == {
        ("#jam-chat", "Manage Threads"),
        ("#entries", "Manage Threads"),
    }
    assert sorted(reads.calls) == [
        "get_bot_user_id",
        "get_guild",
        "get_guild_channel_objects",
        "get_guild_roles",
        "get_member_role_ids",
    ]


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (discord_error(403), "Discord refused a read (HTTP 403)"),
        (discord_error(429), "rate limiting"),
        (httpx.ConnectError("no route"), "could not be reached"),
        (KeyError("roles"), "The check failed"),
    ],
)
@pytest.mark.parametrize(
    "method", ["get_bot_user_id", "get_guild_roles", "get_member_role_ids"]
)
async def test_a_failed_read_is_an_error_in_the_report_not_an_exception(
    method, error, text
):
    reads = _Reads(_facts())
    reads.fail[method] = error

    report = await check.run_permission_check(reads, _setup())

    assert text in report.error
    assert not report.groups
    assert not report.ok


async def test_a_discord_that_does_not_answer_times_out():
    reads = _Reads(_facts())
    reads.hang = True

    report = await check.run_permission_check(reads, _setup(), timeout=0.05)

    assert "took too long" in report.error


async def test_the_real_client_sends_only_get_requests():
    facts = _facts()
    seen: list[tuple[str, str]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        path = request.url.path
        if path.endswith("/users/@me"):
            return httpx.Response(200, json={"id": BOT})
        if path.endswith(f"/guilds/{GUILD}"):
            return httpx.Response(
                200, json={"id": GUILD, "name": "Guild", "owner_id": "1"}
            )
        if path.endswith("/roles"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": role.id,
                        "name": role.name,
                        "color": 0,
                        "position": role.position,
                        "managed": False,
                        "mentionable": False,
                        "permissions": str(role.permissions),
                    }
                    for role in facts.roles
                ],
            )
        if path.endswith(f"/members/{BOT}"):
            return httpx.Response(200, json={"roles": [BOT_ROLE]})
        if path.endswith("/channels"):
            return httpx.Response(200, json=list(facts.channels))
        return httpx.Response(404, json={})

    client = DiscordAdminClient(
        bot_token="token",  # noqa: S106 - not a real token
        transport=httpx.MockTransport(answer),
    )

    report = await check.run_permission_check(client, _setup())

    assert report.ok, report.error
    assert len(seen) == 5
    assert {method for method, _ in seen} == {"GET"}


# -- The table and the docs ----------------------------------------------------


def test_every_need_is_a_row_of_the_table_in_the_docs():
    docs = _DOCS.read_text()
    places = {
        check.SERVER: "Server",
        "news": "`#jam-news`",
        "chat": "`#jam-chat`",
        "showcase": "Showcase forum",
    }
    rows = [f"| {places[need.place]} | {need.name} |" for need in check.NEEDS]

    assert len(set(rows)) == len(check.NEEDS)
    for row in rows:
        assert row in docs, row
    table = [line for line in docs.splitlines() if line.startswith("| ")]
    # The header, the rule under it is not counted, and one row per need.
    assert len(table) == len(check.NEEDS) + 1
