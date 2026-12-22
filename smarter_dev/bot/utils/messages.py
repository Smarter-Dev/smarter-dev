"""Shared message utilities for Discord bot plugins.

This module provides common functionality for gathering and processing
Discord messages across different bot plugins.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator
from datetime import UTC
from datetime import datetime
from typing import Any

import hikari

from smarter_dev.bot.agents.models import DiscordMessage
from smarter_dev.bot.cache import bot_cache
from smarter_dev.bot.privacy.addressed import identities_for

logger = logging.getLogger(__name__)


async def fetch_channel_info(bot: hikari.GatewayBot, channel_id: int) -> dict:
    """Fetch channel information for context using cache.

    Args:
        bot: Discord bot instance
        channel_id: Channel ID to fetch info for

    Returns:
        Dict with channel_name, channel_description, channel_type, and is_forum_thread info
    """
    return await bot_cache.get_channel_info(bot, channel_id)


async def fetch_user_roles(bot: hikari.GatewayBot, guild_id: int, user_id: int, guild_roles: dict[int, str] = None) -> list[str]:
    """Fetch role names for a user in a guild.

    Args:
        bot: Discord bot instance
        guild_id: Guild ID where the user is
        user_id: User ID to get roles for
        guild_roles: Optional pre-fetched guild roles dictionary (role_id -> role_name)

    Returns:
        List of role names (excluding @everyone)
    """
    try:
        member = await bot.rest.fetch_member(guild_id, user_id)

        role_names = []
        for role_id in member.role_ids:
            # Use pre-fetched roles if available, otherwise fetch individually
            if guild_roles and role_id in guild_roles:
                role_name = guild_roles[role_id]
                if role_name != "@everyone":
                    role_names.append(role_name)
            else:
                try:
                    role = await bot.rest.fetch_role(guild_id, role_id)
                    if role and role.name != "@everyone":
                        role_names.append(role.name)
                except Exception:
                    # If we can't get role info, skip it
                    continue

        return role_names

    except Exception as e:
        logger.debug(f"Failed to fetch user roles for {user_id} in guild {guild_id}: {type(e).__name__}")
        return []


async def resolve_mentions(content: str, bot: hikari.GatewayBot, guild_id: int = None) -> str:
    """Replace Discord role and channel mentions with readable format.
    Keep user mentions as <@user_id> for disambiguation.

    Args:
        content: Message content with potential <@123456>, <@&123456> and <#123456> mentions
        bot: Discord bot instance to resolve role/channel IDs
        guild_id: Guild ID for role resolution (optional)

    Returns:
        Content with role/channel mentions resolved, user mentions preserved as <@user_id>
    """
    if not content:
        return content

    # Normalize user mentions to <@user_id> format (remove the ! if present)
    user_mention_pattern = r"<@!(\d+)>"
    content = re.sub(user_mention_pattern, r"<@\1>", content)

    # Replace role mentions: <@&123456789>
    role_mention_pattern = r"<@&(\d+)>"
    role_mentions = re.findall(role_mention_pattern, content)
    for role_id_str in role_mentions:
        role_id = int(role_id_str)
        try:
            # Try to fetch the role to get its name
            if guild_id:
                role = await bot.rest.fetch_role(guild_id, role_id)
                if role:
                    content = re.sub(f"<@&{role_id}>", f"@{role.name}", content)
                else:
                    content = re.sub(f"<@&{role_id}>", f"@role{role_id}", content)
            else:
                content = re.sub(f"<@&{role_id}>", f"@role{role_id}", content)
        except Exception:
            content = re.sub(f"<@&{role_id}>", f"@role{role_id}", content)

    # Replace channel mentions: <#123456789>
    channel_mention_pattern = r"<#(\d+)>"
    channel_mentions = re.findall(channel_mention_pattern, content)
    for channel_id_str in channel_mentions:
        channel_id = int(channel_id_str)
        try:
            channel_info = await bot_cache.get_channel_info(bot, channel_id)
            channel_name = channel_info.get("channel_name")
            if channel_name:
                content = re.sub(f"<#{channel_id}>", f"#{channel_name}", content)
            else:
                content = re.sub(f"<#{channel_id}>", f"#channel{channel_id}", content)
        except Exception:
            # If we can't resolve, use a readable fallback
            content = re.sub(f"<#{channel_id}>", f"#channel{channel_id}", content)

    # Replace role mentions: <@&123456789>
    role_mention_pattern = r"<@&(\d+)>"
    role_mentions = re.findall(role_mention_pattern, content)
    for role_id_str in role_mentions:
        role_id = int(role_id_str)
        # Role resolution is more complex since we need guild context
        # For now, just make it readable - could enhance later with guild parameter
        content = re.sub(f"<@&{role_id}>", f"@role{role_id}", content)

    return content


async def extract_reply_context(message: hikari.Message, bot: hikari.GatewayBot) -> tuple[str, str, str]:
    """Extract reply context from a message that replies to another message.

    Args:
        message: The message that contains a reply
        bot: Discord bot instance to fetch referenced message

    Returns:
        Tuple of (replied_author, replied_content, message_content):
        - replied_author: Author of the message being replied to (None if no reply)
        - replied_content: Content of the message being replied to (None if no reply)
        - message_content: The actual message content without inline reply formatting
    """
    content = message.content or ""

    # Check if this message is a reply
    if message.referenced_message:
        try:
            replied_msg = message.referenced_message
            replied_author = replied_msg.author.display_name or replied_msg.author.username
            replied_content = replied_msg.content or ""  # Get full content, don't truncate

            # Resolve mentions in the replied message too
            replied_content = await resolve_mentions(replied_content, bot, message.guild_id)

            # Handle cases where replied message has no text (like images/embeds)
            if not replied_content.strip():
                replied_content = "[attachment/embed]"

            return replied_author, replied_content, content

        except Exception as e:
            logger.debug(f"Failed to extract reply context: {type(e).__name__}")
            # If we can't get the replied message, use fallback
            return "[unknown]", "[message]", content

    return None, None, content


def _describe_attachments(message: hikari.Message) -> str:
    """Name each attachment by filename, falling back to the last url segment."""
    names = []
    for attachment in message.attachments:
        if getattr(attachment, "filename", None):
            names.append(f"📎 {attachment.filename}")
        elif getattr(attachment, "url", None):
            names.append(f"📎 {attachment.url.rsplit('/', 1)[-1].split('?')[0]}")
    return " ".join(names)


EMBED_TEXT_LIMIT = 1024


def _describe_embeds(message: hikari.Message) -> str:
    """Render each embed's title, description and fields as plain text.

    Bot posts such as ``/warn`` are embeds with no ``content``; without this
    they read as empty lines. Only bot and webhook authors are rendered: a
    link preview on a member's post is not something that member wrote. Each
    embed is cut at ``EMBED_TEXT_LIMIT`` characters.
    """
    if not (message.author.is_bot or message.webhook_id is not None):
        return ""
    parts: list[str] = []
    for embed in getattr(message, "embeds", None) or []:
        pieces = [embed.title, embed.description]
        pieces += [f"{field.name}: {field.value}" for field in embed.fields or []]
        footer = getattr(getattr(embed, "footer", None), "text", None)
        pieces.append(footer)
        text = " | ".join(str(piece) for piece in pieces if piece)
        if text:
            parts.append(f"[embed: {text[:EMBED_TEXT_LIMIT]}]")
    return " ".join(parts)


def _build_discord_message(
    message: hikari.Message,
    content: str,
    replied_author: str | None,
    replied_content: str | None,
    channel_info: dict,
    author_roles: list[str],
) -> DiscordMessage:
    is_original_poster = (
        channel_info.get("is_forum_thread", False)
        and channel_info.get("original_poster_id") == message.author.id
    )
    return DiscordMessage(
        author=message.author.display_name or message.author.username,
        author_id=str(message.author.id),
        message_id=str(message.id),
        timestamp=message.created_at.replace(tzinfo=UTC),
        content=content,
        replied_to_author=replied_author,
        replied_to_content=replied_content,
        channel_name=channel_info.get("channel_name"),
        channel_description=channel_info.get("channel_description"),
        channel_type=channel_info.get("channel_type"),
        author_roles=author_roles,
        is_original_poster=is_original_poster,
    )


async def gather_message_context(
    bot: hikari.GatewayBot,
    channel_id: int,
    limit: int = 5,
    skip_short_messages: bool = False,
    min_message_length: int = 10,
    guild_id: int = None,
    include_embeds: bool = False,
) -> list[DiscordMessage]:
    """Gather recent messages from a channel for context.

    Args:
        bot: Discord bot instance
        channel_id: Channel to gather messages from
        limit: Number of recent messages to gather
        skip_short_messages: Whether to skip very short messages
        min_message_length: Minimum message length to include (if skip_short_messages is True)
        include_embeds: Append each embed's text to the message content (the
            moderation triage needs to see mod warnings, which are embeds)

    Returns:
        List[DiscordMessage]: Recent messages for context, in chronological order

    Raises:
        RuntimeError: Discord refused or failed the fetch; the channel is named
            and the hikari error is chained. Any other exception propagates as is.
    """
    try:
        channel_info = await fetch_channel_info(bot, channel_id)
        guild_roles = await bot_cache.get_guild_roles(bot, guild_id) if guild_id else {}
        max_fetch = limit * 2 if skip_short_messages else limit

        newest_first: list[DiscordMessage] = []
        skipped_count = 0
        processed_count = 0

        async for message in bot.rest.fetch_messages(channel_id).limit(max_fetch):
            processed_count += 1

            content_length = len((message.content or "").strip())
            if skip_short_messages and content_length < min_message_length:
                skipped_count += 1
                logger.debug(f"Skipped short message {message.id} ({content_length} chars)")
                continue

            replied_author, replied_content, content = await extract_reply_context(message, bot)
            attachment_names = _describe_attachments(message)
            if attachment_names:
                content = f"{content} {attachment_names}".strip()
            if include_embeds:
                embed_text = _describe_embeds(message)
                if embed_text:
                    content = f"{content} {embed_text}".strip()
            content = await resolve_mentions(content, bot, guild_id)

            author_roles = []
            if guild_id and not message.author.is_bot:
                author_roles = await fetch_user_roles(bot, guild_id, message.author.id, guild_roles)

            newest_first.append(
                _build_discord_message(
                    message, content, replied_author, replied_content, channel_info, author_roles
                )
            )
            if len(newest_first) >= limit:
                break
    except hikari.HikariError as discord_error:
        raise RuntimeError(
            f"Failed to gather context for channel {channel_id}"
        ) from discord_error

    chronological = list(reversed(newest_first))

    logger.info(f"Message gathering results: processed {processed_count} messages, skipped {skipped_count}, selected {len(chronological)}")
    for position, msg in enumerate(chronological, start=1):
        logger.debug(f"  {position}. message {msg.message_id} from author {msg.author_id} ({len(msg.content)} chars) ({msg.timestamp.strftime('%H:%M:%S')})")

    return chronological


class ConversationContextBuilder:
    """Builds structured conversation context for the /help agent."""

    def __init__(self, bot: hikari.GatewayBot, guild_id: int | None = None):
        self.bot = bot
        self.guild_id = guild_id
        self._guild_roles: dict[int, str] = {}
        self._fetched_messages: dict[int, hikari.Message] = {}

    async def build_context(
        self,
        channel_id: int,
        trigger_message_id: int | None = None
    ) -> dict[str, Any]:
        """Build complete conversation context.

        Args:
            channel_id: Channel to gather context from
            trigger_message_id: Message ID that triggered the agent (for marking new messages)

        Returns:
            Dict with conversation_timeline, users, channel, and me fields
        """
        # Load guild roles if we have guild context
        if self.guild_id:
            self._guild_roles = await bot_cache.get_guild_roles(self.bot, self.guild_id)

        # Fetch base messages and complete reply threads
        messages = await self._fetch_base_messages(channel_id, limit=20)
        messages = await self._complete_reply_threads(messages)

        # Build user info first so we can enrich the timeline
        users = await self._build_user_list(messages)
        users_by_id = {user["user_id"]: user for user in users}

        # Build conversation timeline with enriched user info
        conversation_timeline = await self._build_conversation_timeline(messages, trigger_message_id, users_by_id)

        channel_info = await self._build_channel_info(channel_id)
        me_info = self._build_me_info()

        return {
            "conversation_timeline": conversation_timeline,
            "users": users,
            "channel": channel_info,
            "me": me_info
        }

    async def build_truncated_context(
        self,
        channel_id: int,
        trigger_message_id: int | None = None,
        limit: int = 5,
        since_message_id: int | None = None
    ) -> dict[str, Any]:
        """Build truncated conversation context with limited message history.

        This is useful for fast, cost-effective agents that don't need full context.

        Args:
            channel_id: Channel to gather context from
            trigger_message_id: Message ID that triggered the agent (for marking new messages)
            limit: Maximum number of messages to include (default 5)
            since_message_id: If provided, fetch messages after this ID (for restart catch-up)

        Returns:
            Dict with conversation_timeline, users, channel, me, and last_message_id fields
        """
        # Load guild roles if we have guild context
        if self.guild_id:
            self._guild_roles = await bot_cache.get_guild_roles(self.bot, self.guild_id)

        # Fetch messages - either since a specific ID (restart) or most recent (normal)
        if since_message_id:
            messages = await self._fetch_messages_since(channel_id, since_message_id, limit=limit)
        else:
            messages = await self._fetch_base_messages(channel_id, limit=limit)
        messages = await self._complete_reply_threads(messages)

        # Track the last message ID for restart continuity
        last_message_id = str(messages[-1].id) if messages else None

        # Build user info first so we can enrich the timeline
        users = await self._build_user_list(messages)
        users_by_id = {user["user_id"]: user for user in users}

        # Build conversation timeline with enriched user info
        conversation_timeline = await self._build_conversation_timeline(messages, trigger_message_id, users_by_id)

        channel_info = await self._build_channel_info(channel_id)
        me_info = self._build_me_info()

        return {
            "conversation_timeline": conversation_timeline,
            "users": users,
            "channel": channel_info,
            "me": me_info,
            "last_message_id": last_message_id
        }

    def _is_bot_tool_usage_message(self, message: hikari.Message) -> bool:
        """Report whether the bot itself sent this message as a '-#' tool usage note."""
        return (
            identities_for(self.bot.get_me().id).is_me(message.author.id)
            and bool(message.content)
            and message.content.startswith("-#")
        )

    async def _iter_context_messages(
        self,
        channel_id: int,
        fetch_limit: int,
        after: int | None = None
    ) -> AsyncIterator[hikari.Message]:
        """Yield channel messages worth putting in context, in paginator order.

        hikari pages newest-first by default and oldest-first when ``after`` is
        given, and this generator keeps whichever order it is handed.

        Every fetched message is cached for reply-thread completion, including
        the bot's own '-#' tool usage notes, which are cached and then skipped.
        """
        paginator = (
            self.bot.rest.fetch_messages(channel_id, after=after)
            if after is not None
            else self.bot.rest.fetch_messages(channel_id)
        )

        async for message in paginator.limit(fetch_limit):
            self._fetched_messages[message.id] = message

            if self._is_bot_tool_usage_message(message):
                logger.debug(
                    f"Skipping bot tool usage message {message.id} ({len(message.content)} chars)"
                )
                continue

            yield message

    async def _fetch_base_messages(self, channel_id: int, limit: int = 20) -> list[hikari.Message]:
        """Fetch the most recent messages from the channel, in chronological order.

        Fetches up to three times the limit so that skipped tool usage messages
        still leave enough context to meet the limit.
        """
        messages = []

        async for message in self._iter_context_messages(channel_id, fetch_limit=limit * 3):
            messages.append(message)
            if len(messages) >= limit:
                break

        return list(reversed(messages))

    async def _fetch_messages_since(
        self,
        channel_id: int,
        since_message_id: int,
        limit: int = 50
    ) -> list[hikari.Message]:
        """Fetch messages sent after a specific message ID, in chronological order.

        Used for restart catch-up to ensure continuity.

        Args:
            channel_id: Channel to fetch from
            since_message_id: Fetch messages after this ID
            limit: Maximum number of messages to fetch

        Returns:
            List of messages in chronological order
        """
        return [
            message
            async for message in self._iter_context_messages(
                channel_id, fetch_limit=limit, after=since_message_id
            )
        ]

    async def _complete_reply_threads(self, messages: list[hikari.Message]) -> list[hikari.Message]:
        """Recursively fetch any replied-to messages not in the current list."""
        message_ids = {msg.id for msg in messages}
        additional_messages = {}

        def collect_reply_chain(message: hikari.Message):
            """Recursively collect messages in a reply chain."""
            if message.referenced_message and message.referenced_message.id not in message_ids:
                reply_msg = message.referenced_message
                additional_messages[reply_msg.id] = reply_msg
                message_ids.add(reply_msg.id)
                # Recursively check if the replied-to message is also a reply
                collect_reply_chain(reply_msg)

        # Check all messages for reply chains
        for message in messages:
            collect_reply_chain(message)

        # Add additional messages to our collection and sort by timestamp
        all_messages = messages + list(additional_messages.values())
        return sorted(all_messages, key=lambda m: m.created_at)

    async def _build_message_list(
        self,
        messages: list[hikari.Message],
        trigger_message_id: int | None
    ) -> list[dict[str, Any]]:
        """Build the channel_messages list with proper formatting."""
        message_list = []
        trigger_timestamp = None

        # Find trigger message timestamp
        if trigger_message_id:
            trigger_msg = next((m for m in messages if m.id == trigger_message_id), None)
            if trigger_msg:
                trigger_timestamp = trigger_msg.created_at

        for message in messages:
            content = await resolve_mentions(message.content or "", self.bot, self.guild_id)
            attachment_names = _describe_attachments(message)
            if attachment_names:
                content = f"{content} {attachment_names}".strip()

            # Determine if message is "new"
            is_new = False
            if trigger_timestamp:
                is_new = (message.created_at >= trigger_timestamp or
                         message.id == trigger_message_id)

            message_dict = {
                "author_id": str(message.author.id),
                "sent": message.created_at.isoformat(),
                "message_id": str(message.id),
                "content": content,
                "is_new": is_new,
                "reply_to_message": str(message.referenced_message.id) if message.referenced_message else None
            }

            message_list.append(message_dict)

        return message_list

    async def _build_conversation_timeline(self, messages: list[hikari.Message], trigger_message_id: int | None, users_by_id: dict[str, dict]) -> str:
        """Build a human-readable conversation timeline.

        Args:
            messages: List of Discord messages
            trigger_message_id: ID of message that triggered the agent
            users_by_id: Dict mapping user IDs to user info

        Returns:
            String representing the conversation timeline
        """
        timeline_parts = []
        trigger_timestamp = None

        # Find trigger message timestamp
        if trigger_message_id:
            trigger_msg = next((m for m in messages if m.id == trigger_message_id), None)
            if trigger_msg:
                trigger_timestamp = trigger_msg.created_at

        # Build timeline entries
        for message in messages:
            # Get user display name - prefer server nickname over discord username
            user_info = users_by_id.get(str(message.author.id), {})
            display_name = (
                user_info.get("server_nickname") or
                user_info.get("nickname") or
                user_info.get("discord_name") or
                f"User{message.author.id}"
            )

            # Check if user is bot
            is_bot = user_info.get("is_bot", False)
            if is_bot and "bot_name" in user_info:
                display_name = user_info["bot_name"]

            # Resolve mentions in content
            content = await resolve_mentions(message.content or "", self.bot, self.guild_id)

            # Skip messages that are just bot mentions with no other content
            # Pattern matches messages containing only user mentions and whitespace
            if re.match(r"^\s*(<@!?\d+>\s*)+$", content):
                logger.debug(f"Skipping empty bot mention message from {display_name}")
                continue

            # Add attachment info
            if message.attachments:
                attachment_info = []
                for attachment in message.attachments:
                    if hasattr(attachment, "filename") and attachment.filename:
                        attachment_info.append(f"📎 {attachment.filename}")

                if attachment_info:
                    content = f"{content} {' '.join(attachment_info)}".strip()

            # Determine if message is "new" (recent activity)
            is_new = False
            if trigger_timestamp:
                is_new = (message.created_at >= trigger_timestamp or message.id == trigger_message_id)

            # Format timestamp as relative time
            now = datetime.now(UTC)
            time_diff = now - message.created_at

            # Convert to relative time string
            total_seconds = int(time_diff.total_seconds())
            if total_seconds < 60:
                time_str = f"{total_seconds} seconds ago"
            elif total_seconds < 3600:  # Less than 1 hour
                minutes = total_seconds // 60
                time_str = f"{minutes} minute{'s' if minutes != 1 else ''} ago"
            elif total_seconds < 86400:  # Less than 1 day
                hours = total_seconds // 3600
                time_str = f"{hours} hour{'s' if hours != 1 else ''} ago"
            else:
                days = total_seconds // 86400
                time_str = f"{days} day{'s' if days != 1 else ''} ago"

            # Handle reply context
            reply_context = ""
            if message.referenced_message:
                # Find the replied-to message in our list
                replied_msg = next((m for m in messages if m.id == message.referenced_message.id), None)
                if replied_msg:
                    replied_user_info = users_by_id.get(str(replied_msg.author.id), {})
                    replied_display_name = (
                        replied_user_info.get("server_nickname") or
                        replied_user_info.get("nickname") or
                        replied_user_info.get("discord_name") or
                        f"User{replied_msg.author.id}"
                    )
                    if replied_user_info.get("is_bot", False) and "bot_name" in replied_user_info:
                        replied_display_name = replied_user_info["bot_name"]

                    replied_content = (replied_msg.content or "")[:50]
                    if len(replied_msg.content or "") > 50:
                        replied_content += "..."

                    reply_context = f' (replying to {replied_display_name}: "{replied_content}")'

            # Build timeline entry - include message ID so agent can reply/react to it
            new_indicator = " [NEW]" if is_new else ""
            message_id = str(message.id)
            timeline_entry = f"[ID: {message_id}] [{time_str}] {display_name}{reply_context}: {content}{new_indicator}"

            timeline_parts.append(timeline_entry)

        # Add context header
        channel_name = "#unknown"
        try:
            channel = await self.bot.rest.fetch_channel(messages[0].channel_id)
            if hasattr(channel, "name"):
                channel_name = f"#{channel.name}"
        except Exception:
            pass

        header = f"\n=== Conversation in {channel_name} ===\n"
        footer = "\n=== End of conversation ===\n"

        # Add summary if conversation is long
        full_timeline = header + "\n".join(timeline_parts) + footer

        if len(timeline_parts) > 8:  # Add summary for longer conversations
            summary = self._generate_conversation_summary(messages, users_by_id)
            full_timeline = summary + "\n" + full_timeline

        return full_timeline

    def _generate_conversation_summary(self, messages: list[hikari.Message], users_by_id: dict[str, dict]) -> str:
        """Generate a brief summary of the conversation."""
        if len(messages) < 3:
            return ""

        # Count participants
        participants = set()
        topics = []

        for message in messages:
            user_info = users_by_id.get(str(message.author.id), {})
            display_name = (
                user_info.get("server_nickname") or
                user_info.get("nickname") or
                user_info.get("discord_name") or
                f"User{message.author.id}"
            )
            participants.add(display_name)

            # Extract potential topics (simple keywords)
            content = (message.content or "").lower()
            if len(content) > 20:  # Only consider substantial messages
                topics.append(content[:50] + "..." if len(content) > 50 else content)

        participant_list = ", ".join(list(participants)[:5])  # Limit to first 5
        if len(participants) > 5:
            participant_list += f" and {len(participants) - 5} others"

        summary_parts = [
            "=== Conversation Summary ===",
            f"Participants: {participant_list}",
            f"Messages: {len(messages)} total"
        ]

        # Add recent activity note if applicable
        recent_messages = [m for m in messages if (datetime.now(UTC) - m.created_at).total_seconds() < 300]
        if recent_messages:
            summary_parts.append(f"Recent activity: {len(recent_messages)} new messages in last 5 minutes")

        summary_parts.append("=" * 30)

        return "\n".join(summary_parts)

    async def _build_user_list(self, messages: list[hikari.Message]) -> list[dict[str, Any]]:
        """Build the users list from all users mentioned or who sent messages."""
        user_ids: set[int] = set()

        # Collect user IDs from message authors
        for message in messages:
            user_ids.add(message.author.id)

        # Collect user IDs from mentions in message content
        for message in messages:
            content = message.content or ""
            user_mentions = re.findall(r"<@!?(\d+)>", content)
            for user_id_str in user_mentions:
                user_ids.add(int(user_id_str))

        # Build user info for each unique user
        users = []
        for user_id in user_ids:
            user_info = await self._build_user_info(user_id)
            if user_info:
                users.append(user_info)

        return users

    async def _build_user_info(self, user_id: int) -> dict[str, Any] | None:
        """Build user information dict for a single user."""
        try:
            user = await bot_cache.get_user_name(self.bot, user_id)

            # Get member info if we have guild context
            member = None
            if self.guild_id:
                try:
                    member = await self.bot.rest.fetch_member(self.guild_id, user_id)
                except Exception:
                    pass

            # Get role names for non-bot users
            role_names = []
            is_bot = False

            if member:
                is_bot = member.is_bot
                if not is_bot:
                    role_names = await fetch_user_roles(self.bot, self.guild_id, user_id, self._guild_roles)
            else:
                # Try to determine if user is a bot from cached user info
                try:
                    user_obj = await self.bot.rest.fetch_user(user_id)
                    is_bot = user_obj.is_bot
                except Exception:
                    pass

            # Get display name - prioritize cached user name
            discord_name = user if isinstance(user, str) else (
                user.username if hasattr(user, "username") and user else f"user{user_id}"
            )

            return {
                "user_id": str(user_id),
                "discord_name": discord_name,
                "nickname": member.nickname if member else None,
                "server_nickname": member.display_name if member else None,
                "role_names": role_names,
                "is_bot": is_bot
            }

        except Exception as e:
            logger.debug(f"Failed to build user info for {user_id}: {type(e).__name__}")
            return None

    async def _build_channel_info(self, channel_id: int) -> dict[str, Any]:
        """Build channel information dict."""
        channel_info = await fetch_channel_info(self.bot, channel_id)

        return {
            "name": channel_info.get("channel_name"),
            "description": channel_info.get("channel_description")
        }

    def _build_me_info(self) -> dict[str, Any]:
        """Build bot's own information."""
        bot_user = self.bot.get_me()

        identity = identities_for(bot_user.id if bot_user else None).for_prompt(
            bot_user.display_name if bot_user else "Bot"
        )
        info = {"bot_name": identity.name, "bot_id": identity.user_id or None}
        if identity.other_user_id is not None:
            # The help prompt finds its own messages by me.bot_id.
            info["also_you"] = {
                "bot_name": identity.other_name,
                "bot_id": identity.other_user_id,
            }
        return info
