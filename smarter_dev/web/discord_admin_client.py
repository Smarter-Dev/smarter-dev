"""Discord REST reads for the Skrift admin panel.

The admin guild pages need to show which guilds the bot is in and the details
of a single guild. Those are plain bot-token REST reads, so this client is a
thin subclass of :class:`~smarter_dev.web.discord_rest.DiscordBotClient` (the
same plumbing the worker tier uses) that adds the two admin endpoints and
shapes their JSON into small display records.

This replaces the read half of the legacy ``smarter_dev.web.admin.discord``
``DiscordClient`` that dies with the /bot-admin package.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import ClassVar

from smarter_dev.shared.config import get_settings
from smarter_dev.web.discord_rest import DiscordBotClient
from smarter_dev.web.discord_rest import DiscordRestError

# Discord REST paths that carry a user's ID: ``/users/{id}`` and
# ``/guilds/{g}/members/{id}``. A purge looks the person up by ID, and the ID
# must not reach a log line.
_USER_PATH = re.compile(r"/(?:users|members)/\d")


class _HideUserRequests(logging.Filter):
    """Drop httpx's INFO request line for Discord user/member URLs.

    httpx logs ``HTTP Request: GET <full URL> ...`` for every request; for
    these paths the URL is the Discord user ID. (httpcore's DEBUG lines carry
    no path.)
    """

    def filter(self, record: logging.LogRecord) -> bool:
        for arg in record.args or ():
            path = getattr(getattr(arg, "url", arg), "path", None)
            if isinstance(path, str) and _USER_PATH.search(path):
                return False
        return True


logging.getLogger("httpx").addFilter(_HideUserRequests())


class DiscordAdminError(DiscordRestError):
    """A Discord admin REST read failed."""


class GuildNotFoundError(DiscordAdminError):
    """The requested guild was not found or the bot is not a member."""


def _icon_url(guild_id: str, icon_hash: str | None) -> str | None:
    """Build the CDN URL for a guild icon, or ``None`` when unset."""
    if not icon_hash:
        return None
    return f"https://cdn.discordapp.com/icons/{guild_id}/{icon_hash}.png"


@dataclass(frozen=True)
class DiscordGuildSummary:
    """A guild as returned by the bot's guild list."""

    id: str
    name: str
    icon: str | None

    @property
    def icon_url(self) -> str | None:
        return _icon_url(self.id, self.icon)


@dataclass(frozen=True)
class DiscordGuildDetail:
    """Detailed information for a single guild."""

    id: str
    name: str
    icon: str | None
    owner_id: str
    member_count: int | None
    description: str | None

    @property
    def icon_url(self) -> str | None:
        return _icon_url(self.id, self.icon)


# Discord channel types that can receive squad announcement messages.
_ANNOUNCEMENT_CHANNEL_TYPES: frozenset[int] = frozenset({0, 5})


@dataclass(frozen=True)
class DiscordRole:
    """A guild role, shaped for the squad role picker."""

    id: str
    name: str
    color: int
    position: int
    managed: bool
    mentionable: bool
    # The role's permission bit set; 0 means it grants nothing of its own.
    permissions: int = 0

    @property
    def color_hex(self) -> str:
        """The role colour as a hex string, or Discord's default grey."""
        return f"#{self.color:06x}" if self.color else "#99aab5"


@dataclass(frozen=True)
class DiscordChannel:
    """A guild channel, shaped for the announcement-channel picker."""

    id: str
    name: str
    type: int
    position: int
    # The category the channel sits under, when it has one.
    parent_id: str | None = None

    @property
    def supports_announcements(self) -> bool:
        """Whether this channel can receive squad announcement messages."""
        return self.type in _ANNOUNCEMENT_CHANNEL_TYPES


class DiscordAdminClient(DiscordBotClient):
    """Bot-token calls used by the admin guild pages.

    Mostly reads. The few writes (creating a channel or a role) are things an
    administrator asked for by submitting an admin form.
    """

    user_agent: ClassVar[str] = "SmarterDev-Admin/1.0"
    error_type: ClassVar[type[DiscordAdminError]] = DiscordAdminError

    async def list_bot_guilds(self) -> list[DiscordGuildSummary]:
        """List every guild the bot is a member of."""
        response = await self._request("GET", "/users/@me/guilds")
        return [
            DiscordGuildSummary(
                id=guild["id"],
                name=guild["name"],
                icon=guild.get("icon"),
            )
            for guild in response.json()
        ]

    async def get_guild(self, guild_id: str) -> DiscordGuildDetail:
        """Fetch one guild's details.

        Raises:
            GuildNotFoundError: If the guild is unknown or the bot is not in it.
            DiscordAdminError: For any other Discord failure.
        """
        try:
            response = await self._request(
                "GET", f"/guilds/{guild_id}", params={"with_counts": "true"}
            )
        except DiscordAdminError as exc:
            if exc.status_code == 404:
                raise GuildNotFoundError(
                    f"Guild {guild_id} not found or bot is not a member"
                ) from exc
            raise

        guild = response.json()
        return DiscordGuildDetail(
            id=guild["id"],
            name=guild["name"],
            icon=guild.get("icon"),
            owner_id=guild["owner_id"],
            member_count=guild.get("approximate_member_count"),
            description=guild.get("description"),
        )

    async def get_guild_roles(self, guild_id: str) -> list[DiscordRole]:
        """List a guild's roles, ordered from highest position to lowest."""
        response = await self._request("GET", f"/guilds/{guild_id}/roles")
        roles = [
            DiscordRole(
                id=role["id"],
                name=role["name"],
                color=role["color"],
                position=role["position"],
                managed=role["managed"],
                mentionable=role["mentionable"],
                permissions=int(role.get("permissions", 0)),
            )
            for role in response.json()
        ]
        roles.sort(key=lambda role: role.position, reverse=True)
        return roles

    async def get_guild_channels(self, guild_id: str) -> list[DiscordChannel]:
        """List a guild's channels, ordered by position then name."""
        response = await self._request("GET", f"/guilds/{guild_id}/channels")
        channels = [
            DiscordChannel(
                id=channel["id"],
                name=channel["name"],
                type=channel["type"],
                position=channel.get("position", 0),
                parent_id=channel.get("parent_id"),
            )
            for channel in response.json()
        ]
        channels.sort(key=lambda channel: (channel.position, channel.name.lower()))
        return channels

    async def get_bot_user_id(self) -> str:
        """The bot's own user id."""
        return (await self._request("GET", "/users/@me")).json()["id"]

    async def get_member_role_ids(self, guild_id: str, user_id: str) -> list[str]:
        """The ids of the roles a member has, without @everyone."""
        member = (
            await self._request("GET", f"/guilds/{guild_id}/members/{user_id}")
        ).json()
        return [str(role_id) for role_id in member.get("roles") or []]

    async def get_guild_channel_objects(self, guild_id: str) -> list[dict]:
        """A guild's channels as Discord's own objects, overwrites included."""
        return list((await self._request("GET", f"/guilds/{guild_id}/channels")).json())

    async def create_guild_channel(
        self, guild_id: str, payload: dict, *, reason: str
    ) -> DiscordChannel:
        """Create a channel or category; ``payload`` is Discord's request body.

        Needs the Manage Channels permission. ``reason`` is recorded in the
        guild's audit log.
        """
        response = await self._request(
            "POST",
            f"/guilds/{guild_id}/channels",
            json=payload,
            headers={"X-Audit-Log-Reason": reason},
        )
        channel = response.json()
        return DiscordChannel(
            id=channel["id"],
            name=channel["name"],
            type=channel["type"],
            position=channel.get("position", 0),
            parent_id=channel.get("parent_id"),
        )

    async def create_guild_role(
        self, guild_id: str, name: str, *, reason: str
    ) -> DiscordRole:
        """Create a role with no permissions of its own.

        Needs the Manage Roles permission. The role is not mentionable by
        members, so only the bot can ping it.
        """
        response = await self._request(
            "POST",
            f"/guilds/{guild_id}/roles",
            json={"name": name, "permissions": "0", "mentionable": False},
            headers={"X-Audit-Log-Reason": reason},
        )
        role = response.json()
        return DiscordRole(
            id=role["id"],
            name=role["name"],
            color=role.get("color", 0),
            position=role.get("position", 0),
            managed=role.get("managed", False),
            mentionable=role.get("mentionable", False),
        )

    async def get_forum_tags(self, channel_id: str) -> list[dict]:
        """A forum channel's tags, as Discord's tag objects."""
        channel = (await self._request("GET", f"/channels/{channel_id}")).json()
        return list(channel.get("available_tags") or [])

    async def set_forum_tags(
        self, channel_id: str, tags: list[dict], *, reason: str
    ) -> list[dict]:
        """Replace a forum channel's tag list and return the stored tags.

        Discord takes the whole list: a tag sent with its ``id`` is kept, one
        sent without is created, and one left out is deleted. Needs the Manage
        Channels permission.
        """
        response = await self._request(
            "PATCH",
            f"/channels/{channel_id}",
            json={"available_tags": tags},
            headers={"X-Audit-Log-Reason": reason},
        )
        return list(response.json().get("available_tags") or [])

    async def get_channel_overwrites(self, channel_id: str) -> list[dict]:
        """A channel's permission overwrites, as Discord's overwrite objects."""
        channel = (await self._request("GET", f"/channels/{channel_id}")).json()
        return list(channel.get("permission_overwrites") or [])

    async def set_channel_overwrite(
        self, channel_id: str, overwrite: dict, *, reason: str
    ) -> None:
        """Replace one permission overwrite of a channel.

        ``overwrite`` is Discord's overwrite object: ``id``, ``type``,
        ``allow`` and ``deny``. Needs the Manage Permissions permission in the
        channel, and the bot can only change a permission it holds there.
        """
        await self._request(
            "PUT",
            f"/channels/{channel_id}/permissions/{overwrite['id']}",
            json={
                "type": overwrite["type"],
                "allow": str(overwrite["allow"]),
                "deny": str(overwrite["deny"]),
            },
            headers={"X-Audit-Log-Reason": reason},
        )

    async def get_channel_guild_id(self, channel_id: str) -> str | None:
        """The guild a channel or thread belongs to, as the bot sees it.

        ``None`` for a DM channel. Raises ``DiscordAdminError`` with
        ``status_code`` 404 or 403 when the channel is gone or the bot cannot
        see it.
        """
        return (await self.get_channel_placement(channel_id))[0]

    async def get_channel_placement(self, channel_id: str) -> tuple[str | None, int | None]:
        """The channel's guild (``None`` for a DM) and its Discord type.

        Raises like :meth:`get_channel_guild_id`.
        """
        channel = (await self._request("GET", f"/channels/{channel_id}")).json()
        return channel.get("guild_id"), channel.get("type")

    async def get_announcement_channels(
        self, guild_id: str
    ) -> list[DiscordChannel]:
        """List only the channels that can receive squad announcements."""
        channels = await self.get_guild_channels(guild_id)
        return [channel for channel in channels if channel.supports_announcements]


    async def get_user_names(self, user_id: str, guild_ids: list[str]) -> list[str]:
        """Every name a user goes by: username, global display name, and their
        nickname in each of ``guild_ids`` they are still a member of.

        Used to prefill a purge request. A guild the user has left, or a user
        Discord no longer knows, simply contributes nothing. Every failure is
        swallowed without logging: an error's text quotes the path, which is
        the user's ID.
        """
        names: list[str] = []
        try:
            user = (await self._request("GET", f"/users/{user_id}")).json()
            names.extend(n for n in (user.get("username"), user.get("global_name")) if n)
        except Exception:  # noqa: BLE001, S110 — see above
            pass
        for guild_id in guild_ids:
            try:
                member = (
                    await self._request("GET", f"/guilds/{guild_id}/members/{user_id}")
                ).json()
            except Exception:  # noqa: BLE001, S112 — see above
                continue
            if member.get("nick"):
                names.append(member["nick"])
        return names

def get_admin_discord_client() -> DiscordAdminClient:
    """Build an admin Discord client from the configured bot token."""
    settings = get_settings()
    if not settings.discord_bot_token:
        raise DiscordAdminError("Discord bot token not configured")
    return DiscordAdminClient(bot_token=settings.discord_bot_token)
