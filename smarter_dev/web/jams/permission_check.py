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
from smarter_dev.web.jams.discord_setup import CATEGORY_NAME
from smarter_dev.web.jams.discord_setup import CHANNEL_NAMES
from smarter_dev.web.jams.discord_setup import ROLE_NAME
from smarter_dev.web.jams.discord_setup import is_kind_type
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
_CATEGORY = 4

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
    # The jam code changes this permission for @everyone in the channel and
    # does nothing else with it. The row is about whether Discord lets the
    # bot make that change (see ``_can_change``), not about the bot having
    # the permission in the channel.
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
        "the bot adds members to a team thread, which members cannot invite "
        "to, locks it when submissions close, and removes one that could not "
        "be finished",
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
        "Discord lets the bot change this for @everyone only if the bot has "
        "it in the server or the category, or the forum allows the bot "
        "Manage Permissions by name",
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


@dataclass(frozen=True)
class _Pieces:
    """The role and the channels the jam uses, or that setup would pick up.

    Setup keeps a stored id that is still there. Otherwise it reuses a
    category, a channel or a role by name, by the rules of
    ``discord_setup``; the check looks at the same ones, so it is right
    before setup has stored anything.
    """

    role: DiscordRole | None
    # The server has a role of the name that setup refuses to reuse.
    role_refused: bool
    category: dict | None
    channels: dict[str, dict | None]
    # The keys of the channels found by name and not by a stored id.
    by_name: frozenset[str]

    @property
    def channels_made(self) -> bool:
        """Setup has no category or channel left to make."""
        return self.category is not None and all(
            channel is not None for channel in self.channels.values()
        )


def _kind(channel: dict) -> int:
    return int(channel.get("type") or 0)


def _find_pieces(facts: GuildFacts, setup: JamDiscordSetup) -> _Pieces:
    role = next((r for r in facts.roles if r.id == setup.role_id), None)
    role_refused = False
    if role is None:
        same_name = [r for r in facts.roles if r.name.lower() == ROLE_NAME.lower()]
        role = next(
            (r for r in same_name if not r.managed and r.permissions == 0), None
        )
        role_refused = role is None and bool(same_name)

    categories = [c for c in facts.channels if _kind(c) == _CATEGORY]
    category = next(
        (c for c in categories if str(c.get("id")) == str(setup.category_id or "")),
        None,
    ) or next(
        (
            c
            for c in categories
            if str(c.get("name") or "").lower() == CATEGORY_NAME.lower()
        ),
        None,
    )

    channels: dict[str, dict | None] = {}
    by_name: set[str] = set()
    for key in JAM_CHANNEL_COLUMNS:
        stored = str(setup.channel_id_for(key) or "")
        found = next(
            (
                c
                for c in facts.channels
                if stored and str(c.get("id")) == stored and is_kind_type(_kind(c), key)
            ),
            None,
        )
        if found is None and category is not None:
            found = next(
                (
                    c
                    for c in facts.channels
                    if c.get("name") == CHANNEL_NAMES[key]
                    and is_kind_type(_kind(c), key)
                    and str(c.get("parent_id") or "") == str(category.get("id"))
                ),
                None,
            )
            if found is not None:
                by_name.add(key)
        channels[key] = found
    return _Pieces(role, role_refused, category, channels, frozenset(by_name))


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


def _denied_to_the_bot_itself(facts: GuildFacts, channel: dict, bit: int) -> bool:
    """Whether the channel's entry for the bot member denies ``bit``."""
    denied = _overwrites(channel, _MEMBER_OVERWRITE).get(facts.bot_user_id, (0, 0))[1]
    return bool(denied & bit)


def _channel_fix(
    label: str,
    name: str,
    facts: GuildFacts | None = None,
    channel: dict | None = None,
    bit: int = 0,
) -> str:
    """What to change in the channel's settings to give the bot ``name``.

    The entry for the bot itself is applied last, so while it denies the
    permission nothing done for the bot's role helps.
    """
    if (
        facts is not None
        and channel is not None
        and _denied_to_the_bot_itself(facts, channel, bit)
    ):
        return (
            f"In {label}, the entry for the bot itself denies {name}. "
            "Allow it there, or remove that entry."
        )
    return f"In {label}, allow {name} for the bot's role."


def _server_group(facts: GuildFacts, pieces: _Pieces) -> Group:
    permissions = server_permissions(facts)
    group = Group(label=_SERVER_LABEL)
    for need in NEEDS:
        if need.place != SERVER:
            continue
        ok = bool(permissions & need.bit)
        why = need.why
        if not ok and need.bit == MANAGE_CHANNELS and pieces.channels_made:
            # The server-wide permission is only for making the pieces.
            ok = True
            why = (
                f"{why}. They all exist, so the bot does not need this now; "
                "it would to make one again"
            )
        group.lines.append(
            Line(need.name, why, ok, "" if ok else _server_fix(need.name))
        )
    group.lines.append(_role_order_line(facts, pieces))
    return group


def _role_order_line(facts: GuildFacts, pieces: _Pieces) -> Line:
    """The bot can give a role only if its own highest role is above it."""
    name = f"Bot's role above {ROLE_NAME}"
    why = f"/jam subscribe gives the {ROLE_NAME} role"
    role = pieces.role
    if pieces.role_refused:
        return Line(
            name,
            why,
            False,
            f"The server has a {ROLE_NAME} role that grants permissions, which "
            "setup will not use. Rename that role or clear its permissions.",
        )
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


def _mention_not_needed(need: Need, pieces: _Pieces) -> bool:
    """Anyone may mention a mentionable role; the permission is for the rest."""
    return (
        need.bit == MENTION_EVERYONE
        and pieces.role is not None
        and pieces.role.mentionable
    )


_MENTIONABLE_WHY = (
    f". The {ROLE_NAME} role is set so anyone can mention it, so the bot does "
    "not need this now"
)


def _channel_group(facts: GuildFacts, key: str, pieces: _Pieces) -> Group:
    """The rows for one jam channel, or for the channel setup will make."""
    channel = pieces.channels[key]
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
            if need.place != key:
                continue
            ok = bool(permissions & need.bit)
            why = need.why
            if not ok and _mention_not_needed(need, pieces):
                ok, why = True, why + _MENTIONABLE_WHY
            group.lines.append(
                Line(need.name, why, ok, "" if ok else _server_fix(need.name))
            )
        return group

    label = f"#{channel.get('name')}"
    permissions = channel_permissions(facts, channel)
    can_view = bool(permissions & VIEW_CHANNEL)
    group = Group(label=label)
    if key in pieces.by_name:
        group.note = (
            "Setup has not stored this channel yet. It will use this one, "
            "which has the name and sits in the jam category."
        )
    for need in NEEDS:
        if need.place != key:
            continue
        why = need.why
        if need.changed_at_launch:
            ok = _can_change(facts, channel, need.bit, pieces.category)
            fix = "" if ok else _change_fix(label, need.name)
        else:
            ok = bool(permissions & need.bit)
            fix = "" if ok else _channel_fix(label, need.name, facts, channel, need.bit)
            if not ok and _mention_not_needed(need, pieces):
                ok, fix, why = True, "", why + _MENTIONABLE_WHY
        if ok and not can_view:
            # Without View Channel the bot can do nothing in the channel.
            ok = False
            fix = _channel_fix(label, "View Channel", facts, channel, VIEW_CHANNEL)
        group.lines.append(Line(need.name, why, ok, fix))
    return group


def _change_fix(label: str, name: str) -> str:
    return (
        f"In Server Settings, Roles, turn on Send Messages (it is {name} in a "
        f"forum) for the bot's role, or in {label} add the bot's role and "
        "allow it Manage Permissions."
    )


def _can_change(
    facts: GuildFacts, channel: dict, bit: int, category: dict | None
) -> bool:
    """Whether Discord lets the bot change ``bit`` in the channel's overwrites.

    Discord's rule for editing an overwrite: the bot may change only a
    permission it has in the server or in the channel's category, unless the
    channel gives the bot Manage Permissions by name. What the channel's own
    overwrites do to ``bit`` does not count, so a forum that denies
    @everyone "Create Posts" can still be opened by a bot that has Send
    Messages in the server. Manage Permissions in the channel is its own row.
    """
    above = server_permissions(facts)
    if above == _ALL:
        return True
    if _has_own_overwrite(facts, channel, MANAGE_ROLES):
        return True
    parent_id = str(channel.get("parent_id") or "")
    parent = next(
        (c for c in facts.channels if parent_id and str(c.get("id")) == parent_id),
        None,
    )
    if parent is not None:
        above |= channel_permissions(facts, parent)
    return bool(above & bit)


def check_permissions(facts: GuildFacts, setup: JamDiscordSetup) -> PermissionReport:
    """Compare what the bot has with :data:`NEEDS`."""
    pieces = _find_pieces(facts, setup)
    report = PermissionReport(administrator=server_permissions(facts) == _ALL)
    report.groups.append(_server_group(facts, pieces))
    for key in JAM_CHANNEL_COLUMNS:
        report.groups.append(_channel_group(facts, key, pieces))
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
