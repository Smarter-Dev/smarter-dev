"""Check that the bot has every Discord permission the jam features use.

The check only reads from Discord (GET requests). It works out the bot's
permissions in the server and in each jam channel the way Discord does, and
compares them with :data:`NEEDS`, the one table of what the jam code uses.
``docs/code-jams.md`` lists the same rows.

Nothing here is called by setup, the launch or the bot. A check that cannot
be finished returns a report with ``error`` set; it never raises.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from dataclasses import field
from typing import Protocol

import httpx

from smarter_dev.web.discord_admin_client import DiscordAdminError
from smarter_dev.web.discord_admin_client import DiscordGuildDetail
from smarter_dev.web.discord_admin_client import DiscordRole
from smarter_dev.web.jams.discord_setup import CHANNEL_NAMES
from smarter_dev.web.jams.discord_setup import ROLE_NAME
from smarter_dev.web.models import JAM_CHANNEL_COLUMNS
from smarter_dev.web.models import JamDiscordSetup

logger = logging.getLogger(__name__)

# The whole check gives up after this long, so a slow Discord cannot hold the
# admin page.
CHECK_TIMEOUT_SECONDS = 20.0

ADMINISTRATOR = 1 << 3
MANAGE_CHANNELS = 1 << 4
VIEW_CHANNEL = 1 << 10
SEND_MESSAGES = 1 << 11
READ_MESSAGE_HISTORY = 1 << 16
MENTION_EVERYONE = 1 << 17
MANAGE_ROLES = 1 << 28
MANAGE_THREADS = 1 << 34
CREATE_PRIVATE_THREADS = 1 << 36
SEND_MESSAGES_IN_THREADS = 1 << 38

_ALL = (1 << 64) - 1
_ROLE_OVERWRITE, _MEMBER_OVERWRITE = 0, 1

SERVER = "server"
_SERVER_LABEL = "Server"
_MENTION_NAME = "Mention @everyone, @here and All Roles"


@dataclass(frozen=True)
class Need:
    """One permission the jam code uses, and where it uses it.

    ``place`` is :data:`SERVER` or a jam channel key (``news``, ``chat``,
    ``showcase``). ``name`` is what Discord calls the permission in that
    place: Send Messages is "Create Posts" in a forum, and Manage Roles is
    "Manage Permissions" in a channel's settings.
    """

    place: str
    bit: int
    name: str
    why: str
    # The launch changes this permission for @everyone in the channel, and
    # Discord lets a bot change only a permission it holds itself.
    changed_at_launch: bool = False


# Every row comes from a Discord call the jam code makes:
# - setup (web/jams/discord_setup.py): create the role, the category and the
#   channels, with overwrites for the bot in #jam-news and #jam-chat;
# - launch (same module): add the forum's tags, take the Create Posts deny
#   off @everyone;
# - messages (bot/jams.py _post_message): post in #jam-news or #jam-chat and
#   ping the Jammer role, which members cannot mention;
# - teams (bot/jams.py create_team, invite, leave, _close_team): a private
#   thread under #jam-chat, notices in it, delete or lock it;
# - entries (bot/jams.py _tag_post, _showcase_posts, _count_post): put the
#   moderator-only tags on a post, read archived posts, read reactions;
# - /jam subscribe and unsubscribe: give and take the Jammer role.
NEEDS: tuple[Need, ...] = (
    Need(
        SERVER,
        MANAGE_CHANNELS,
        "Manage Channels",
        "setup makes the category and the jam channels",
    ),
    Need(
        SERVER,
        MANAGE_ROLES,
        "Manage Roles",
        f"setup makes the {ROLE_NAME} role, and /jam subscribe gives it",
    ),
    Need("news", VIEW_CHANNEL, "View Channel", "jam messages are posted here"),
    Need("news", SEND_MESSAGES, "Send Messages", "jam messages are posted here"),
    Need(
        "news",
        MENTION_EVERYONE,
        _MENTION_NAME,
        f"a jam message pings the {ROLE_NAME} role",
    ),
    Need("chat", VIEW_CHANNEL, "View Channel", "jam messages and team threads"),
    Need("chat", SEND_MESSAGES, "Send Messages", "jam messages are posted here"),
    Need(
        "chat",
        MENTION_EVERYONE,
        _MENTION_NAME,
        f"a jam message pings the {ROLE_NAME} role",
    ),
    Need(
        "chat",
        CREATE_PRIVATE_THREADS,
        "Create Private Threads",
        "/jam team makes a private thread for each team",
    ),
    Need(
        "chat",
        SEND_MESSAGES_IN_THREADS,
        "Send Messages in Threads",
        "the bot adds members to a team thread and posts notices in it",
    ),
    Need(
        "chat",
        MANAGE_THREADS,
        "Manage Threads",
        "the bot locks a team thread when submissions close, and removes "
        "one that could not be finished",
    ),
    Need("showcase", VIEW_CHANNEL, "View Channel", "the bot reads the entries"),
    Need(
        "showcase",
        MANAGE_CHANNELS,
        "Manage Channels",
        "the launch adds the jam's two tags to the forum",
    ),
    Need(
        "showcase",
        MANAGE_THREADS,
        "Manage Threads",
        "the bot puts the jam's tags on each entry (the tags are moderator-only)",
    ),
    Need(
        "showcase",
        READ_MESSAGE_HISTORY,
        "Read Message History",
        "the bot finds entries it missed and counts reactions",
    ),
    Need(
        "showcase",
        MANAGE_ROLES,
        "Manage Permissions",
        "the launch opens the forum for new posts, and it is closed when "
        "submissions close",
    ),
    Need(
        "showcase",
        SEND_MESSAGES,
        "Create Posts",
        "the launch opens the forum for new posts, and Discord lets the bot "
        "change only a permission it has itself",
        changed_at_launch=True,
    ),
)


@dataclass(frozen=True)
class Line:
    """One row of the report."""

    permission: str
    why: str
    ok: bool
    # What to change in Discord; empty when ``ok``.
    fix: str = ""


@dataclass
class Group:
    """The rows for one place: the server, or one channel."""

    label: str
    lines: list[Line] = field(default_factory=list)
    note: str = ""


@dataclass
class PermissionReport:
    groups: list[Group] = field(default_factory=list)
    # Set when the check could not be finished; ``groups`` is then empty.
    error: str = ""
    # The bot is the server's owner or has Administrator.
    administrator: bool = False

    @property
    def missing(self) -> int:
        return sum(not line.ok for group in self.groups for line in group.lines)

    @property
    def ok(self) -> bool:
        return not self.error and not self.missing


@dataclass(frozen=True)
class GuildFacts:
    """What the check reads from Discord."""

    guild_id: str
    owner_id: str
    bot_user_id: str
    bot_role_ids: frozenset[str]
    roles: tuple[DiscordRole, ...]
    # Discord's channel objects, with ``permission_overwrites``.
    channels: tuple[dict, ...]


class PermissionReads(Protocol):
    """The Discord reads the check makes; ``DiscordAdminClient`` has them."""

    async def get_bot_user_id(self) -> str: ...
    async def get_guild(self, guild_id: str) -> DiscordGuildDetail: ...
    async def get_guild_roles(self, guild_id: str) -> list[DiscordRole]: ...
    async def get_member_role_ids(self, guild_id: str, user_id: str) -> list[str]: ...
    async def get_guild_channel_objects(self, guild_id: str) -> list[dict]: ...


def _is_owner(facts: GuildFacts) -> bool:
    return facts.bot_user_id == facts.owner_id


def server_permissions(facts: GuildFacts) -> int:
    """The bot's permissions in the server: @everyone's plus its roles'."""
    if _is_owner(facts):
        return _ALL
    permissions = 0
    for role in facts.roles:
        # The @everyone role's id is the guild's id; every member has it.
        if role.id == facts.guild_id or role.id in facts.bot_role_ids:
            permissions |= role.permissions
    if permissions & ADMINISTRATOR:
        return _ALL
    return permissions


def _overwrites(channel: dict, kind: int) -> dict[str, tuple[int, int]]:
    """A channel's overwrites of one kind, as id -> (allow, deny)."""
    return {
        str(overwrite.get("id")): (
            int(overwrite.get("allow") or 0),
            int(overwrite.get("deny") or 0),
        )
        for overwrite in channel.get("permission_overwrites") or []
        if int(overwrite.get("type") or 0) == kind
    }


def channel_permissions(facts: GuildFacts, channel: dict) -> int:
    """The bot's permissions in one channel, worked out as Discord does.

    The owner and an Administrator have everything. Otherwise the server
    permissions are changed by the channel's @everyone overwrite, then by the
    overwrites of the bot's roles taken together, then by the overwrite for
    the bot itself. In each step a deny is applied before an allow. A
    channel's overwrites are its own: its category's are not added.
    """
    permissions = server_permissions(facts)
    if permissions == _ALL:
        return _ALL
    by_role = _overwrites(channel, _ROLE_OVERWRITE)
    allow, deny = by_role.get(facts.guild_id, (0, 0))
    permissions = (permissions & ~deny) | allow
    role_allow = role_deny = 0
    for role_id in facts.bot_role_ids:
        if role_id == facts.guild_id:
            continue
        allow, deny = by_role.get(role_id, (0, 0))
        role_allow |= allow
        role_deny |= deny
    permissions = (permissions & ~role_deny) | role_allow
    allow, deny = _overwrites(channel, _MEMBER_OVERWRITE).get(facts.bot_user_id, (0, 0))
    return (permissions & ~deny) | allow


def _has_own_overwrite(facts: GuildFacts, channel: dict, bit: int) -> bool:
    """Whether the channel allows ``bit`` to the bot or one of its roles by name."""
    by_role = _overwrites(channel, _ROLE_OVERWRITE)
    allowed = _overwrites(channel, _MEMBER_OVERWRITE).get(facts.bot_user_id, (0, 0))[0]
    for role_id in facts.bot_role_ids:
        if role_id != facts.guild_id:
            allowed |= by_role.get(role_id, (0, 0))[0]
    return bool(allowed & bit)


def _server_fix(name: str) -> str:
    return f"In Server Settings, Roles, turn on {name} for the bot's role."


def _channel_fix(label: str, name: str) -> str:
    return f"In {label}, allow {name} for the bot's role."


def _server_group(facts: GuildFacts, setup: JamDiscordSetup) -> Group:
    permissions = server_permissions(facts)
    group = Group(label=_SERVER_LABEL)
    for need in NEEDS:
        if need.place != SERVER:
            continue
        ok = bool(permissions & need.bit)
        group.lines.append(
            Line(need.name, need.why, ok, "" if ok else _server_fix(need.name))
        )
    group.lines.append(_role_order_line(facts, setup))
    return group


def _role_order_line(facts: GuildFacts, setup: JamDiscordSetup) -> Line:
    """The bot can give a role only if its own highest role is above it."""
    name = f"Bot's role above {ROLE_NAME}"
    why = f"/jam subscribe gives the {ROLE_NAME} role"
    role = next((r for r in facts.roles if r.id == setup.role_id), None)
    if role is None:
        return Line(
            name,
            f"{why}. The role does not exist yet; setup makes it below the bot's role",
            True,
        )
    top = max(
        (r.position for r in facts.roles if r.id in facts.bot_role_ids),
        default=0,
    )
    ok = _is_owner(facts) or top > role.position
    fix = (
        ""
        if ok
        else f"In Server Settings, Roles, drag the bot's role above {ROLE_NAME}."
    )
    return Line(name, why, ok, fix)


def _channel_group(
    facts: GuildFacts, key: str, channel: dict | None, by_id: dict[str, dict]
) -> Group:
    """The rows for one jam channel, or for the channel setup will make."""
    if channel is None:
        # A channel setup makes gets the server's permissions, plus what
        # setup grants the bot by name, which is only what the bot has here.
        label = f"#{CHANNEL_NAMES[key]}"
        permissions = server_permissions(facts)
        group = Group(
            label=label,
            note="This channel does not exist yet, so the bot's server "
            "permissions are shown. Check again after setup.",
        )
        for need in NEEDS:
            if need.place == key:
                ok = bool(permissions & need.bit)
                group.lines.append(
                    Line(need.name, need.why, ok, "" if ok else _server_fix(need.name))
                )
        return group

    label = f"#{channel.get('name')}"
    permissions = channel_permissions(facts, channel)
    can_view = bool(permissions & VIEW_CHANNEL)
    group = Group(label=label)
    for need in NEEDS:
        if need.place != key:
            continue
        ok = bool(permissions & need.bit)
        fix = "" if ok else _channel_fix(label, need.name)
        if ok and not can_view:
            # Without View Channel the bot can do nothing in the channel.
            ok, fix = False, _channel_fix(label, "View Channel")
        if (
            ok
            and need.changed_at_launch
            and not _can_change(facts, channel, need.bit, by_id)
        ):
            ok = False
            fix = _channel_fix(label, f"Manage Permissions and {need.name}")
        group.lines.append(Line(need.name, need.why, ok, fix))
    return group


def _can_change(
    facts: GuildFacts, channel: dict, bit: int, by_id: dict[str, dict]
) -> bool:
    """Whether Discord lets the bot change ``bit`` in the channel's overwrites.

    Discord's rule for editing an overwrite: the bot may change only a
    permission it has in the server or in the channel's category, unless the
    channel gives the bot Manage Permissions by name. The caller has already
    checked that the bot has the permission in the channel itself.
    """
    if server_permissions(facts) == _ALL:
        return True
    if _has_own_overwrite(facts, channel, MANAGE_ROLES):
        return True
    parent = by_id.get(str(channel.get("parent_id") or ""))
    above = (
        channel_permissions(facts, parent)
        if parent is not None
        else server_permissions(facts)
    )
    return bool(above & bit)


def check_permissions(facts: GuildFacts, setup: JamDiscordSetup) -> PermissionReport:
    """Compare what the bot has with :data:`NEEDS`."""
    by_id = {str(channel.get("id")): channel for channel in facts.channels}
    report = PermissionReport(administrator=server_permissions(facts) == _ALL)
    report.groups.append(_server_group(facts, setup))
    for key in JAM_CHANNEL_COLUMNS:
        channel = by_id.get(str(setup.channel_id_for(key) or ""))
        report.groups.append(_channel_group(facts, key, channel, by_id))
    return report


async def read_guild_facts(client: PermissionReads, guild_id: str) -> GuildFacts:
    bot_user_id = await client.get_bot_user_id()
    guild, roles, role_ids, channels = await asyncio.gather(
        client.get_guild(guild_id),
        client.get_guild_roles(guild_id),
        client.get_member_role_ids(guild_id, bot_user_id),
        client.get_guild_channel_objects(guild_id),
    )
    return GuildFacts(
        guild_id=str(guild_id),
        owner_id=str(guild.owner_id),
        bot_user_id=str(bot_user_id),
        bot_role_ids=frozenset(str(role_id) for role_id in role_ids),
        roles=tuple(roles),
        channels=tuple(channels),
    )


def _why_failed(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "Discord took too long to answer. Try again in a minute."
    status = getattr(exc, "status_code", None)
    if status == 429:
        return "Discord is rate limiting the bot. Try again in a minute."
    if isinstance(exc, DiscordAdminError) and status is not None:
        return f"Discord refused a read (HTTP {status}). Try again in a minute."
    if isinstance(exc, DiscordAdminError | httpx.HTTPError):
        return "Discord could not be reached. Try again in a minute."
    return "The check failed. Try again; the reason is in the web log."


async def run_permission_check(
    client: PermissionReads,
    setup: JamDiscordSetup,
    *,
    timeout: float = CHECK_TIMEOUT_SECONDS,
) -> PermissionReport:
    """Read the guild and report on the bot's permissions. Never raises."""
    try:
        facts = await asyncio.wait_for(
            read_guild_facts(client, setup.guild_id), timeout
        )
        return check_permissions(facts, setup)
    except Exception as exc:  # noqa: BLE001 - the page is shown either way
        # An error's text can quote a member path; log its type and status.
        logger.warning(
            "jam permission check for guild %s failed: %s (status %s)",
            setup.guild_id,
            type(exc).__name__,
            getattr(exc, "status_code", None),
        )
        return PermissionReport(error=_why_failed(exc))
