"""Database models for the Smarter Dev application."""

from __future__ import annotations

import logging

from datetime import UTC, datetime, timedelta, timezone, date
from typing import Optional
from uuid import UUID, uuid4

from decimal import Decimal

from sqlalchemy import BigInteger
from sqlalchemy import Boolean
from sqlalchemy import DateTime, Date
from sqlalchemy import Float
from sqlalchemy import ForeignKey
from sqlalchemy import ForeignKeyConstraint
from sqlalchemy import Index, UniqueConstraint, CheckConstraint
from sqlalchemy import Integer
from sqlalchemy import JSON
from sqlalchemy import Numeric
from sqlalchemy import String
from sqlalchemy import Text
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import UUID as PostgresUUID
from sqlalchemy.orm import Mapped, relationship
from sqlalchemy.orm import mapped_column
from sqlalchemy.sql import func
from sqlalchemy.types import TypeDecorator

from smarter_dev.shared.database import Base
from smarter_dev.shared.model_catalog import successor_key
from smarter_dev.web.site_identity_models import SiteIdentityFence, SiteIdentityState, SiteIdentityKey  # noqa: F401

# Re-exported so the sweep and the schema keep importing it from here; the bot
# tier must not import web models.
from smarter_dev.shared.message_content import CONTENT_RETENTION_WINDOW

logger = logging.getLogger(__name__)

# The chat agent's three-layer per-guild memory. These caps are the schema's
# contract with the prompts that talk about them, so they live next to the
# retention window rather than inside the runtime that enforces them.
#
# The long-term blob is a whole persona in 2000 characters: small enough to
# ride along in every activation prompt, and tight enough that the nightly
# dream has to choose what still matters instead of accreting forever.
MAX_MEMORY_BLOB_CHARS = 2000
# Beside the blob, two smaller durable blocks the same dream edits. Behavior is
# what the agent has learned about how to act here; personality is who it is
# and how it wants people to feel about it, and changes least of the three.
MAX_BEHAVIOR_CHARS = 750
MAX_PERSONALITY_CHARS = 250
# Facts are what stays true: about the bot itself, its setup or the server, and
# what the owner or an admin decided or corrected. They outlive the dream's
# usual forgetting, so they get a block of their own rather than a share of
# the blob.
MAX_FACTS_CHARS = 1000
# One mid-term note is one thought, not a transcript excerpt.
MAX_MEMORY_NOTE_CHARS = 500
# Runaway guard on the ``remember`` tool: a day that wants more than this is a
# malfunction, not a memorable day.
MAX_NOTES_PER_GUILD_PER_DAY = 200
# How many of today's notes an activation carries into the prompt (newest first).
MEMORY_NOTES_CONTEXT_LIMIT = 25
# Nights of dream output kept per guild, so a bad dream can be diagnosed
# without keeping cold history in the hot blob row.
MEMORY_REVISIONS_KEPT = 5


class CampaignSignup(Base):
    """Email/Discord signups for marketing campaigns (e.g. sudo launch).

    Separate from the Campaign model which tracks challenge competitions.
    """

    __tablename__ = "campaign_signups"
    __table_args__ = (
        UniqueConstraint(
            "campaign_slug", "email",
            name="uq_campaign_signups_slug_email",
        ),
        UniqueConstraint(
            "campaign_slug", "discord_id",
            name="uq_campaign_signups_slug_discord_id",
        ),
        CheckConstraint(
            "email IS NOT NULL OR discord_id IS NOT NULL",
            name="at_least_one_contact",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    campaign_slug: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        index=True,
    )
    email: Mapped[Optional[str]] = mapped_column(
        String(320),
        nullable=True,
    )
    discord_id: Mapped[Optional[str]] = mapped_column(
        String(20),
        nullable=True,
    )
    email_confirmed: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    confirmation_token: Mapped[Optional[str]] = mapped_column(
        String(36),
        nullable=True,
        unique=True,
        index=True,
    )


class UserProfile(Base):
    """Project-side profile fields not tracked on Skrift's User model.

    One row per user; `user_id` references `users(id)` via raw SQL FK in the
    migration (Skrift's `users` table lives on a separate metadata).
    """

    __tablename__ = "user_profiles"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    user_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        nullable=False,
        unique=True,
        index=True,
    )
    handle: Mapped[Optional[str]] = mapped_column(
        String(40),
        nullable=True,
        unique=True,
    )
    bio: Mapped[Optional[str]] = mapped_column(
        String(500),
        nullable=True,
    )
    timezone: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class SudoMembership(Base):
    """One row per sudo membership lifecycle event for a user.

    Despite the name, this is now an append-only history table: a user can
    have multiple rows over time (renewals, resubscribes after lapse,
    comps). The "current" membership for a user is the latest non-revoked
    row with ``expires_at > now()``; this invariant is enforced in app code,
    not the DB, so revoked / lapsed history can coexist for the same
    ``user_id``.

    Sources:
      - ``one_time``: a Polar one-time order (``billing_reason=purchase``) —
        the founder model. ``expires_at`` advances on stacked renewals;
        ``subscription_id`` and ``will_renew`` are null.
      - ``subscription``: a Polar subscription. ``expires_at`` mirrors
        ``current_period_end`` from the latest paid order (``order.paid``);
        ``will_renew`` mirrors ``cancel_at_period_end`` (messaging only).
      - ``comp``: hand-issued. No Polar IDs required.

    ``revoked_reason`` distinguishes refund / dispute / admin clamps from
    natural lapse (which has no reason set). ``refunded_at`` stays as a
    timestamp companion specifically for refunds.

    ``role`` is the offering the row grants: ``hacker`` (recurring) or
    ``founder`` (one-time). Founder grants a superset of Hacker.
    """

    __tablename__ = "sudo_memberships"
    __table_args__ = (
        CheckConstraint(
            "role IN ('hacker', 'founder')",
            name="ck_sudo_memberships_role",
        ),
        CheckConstraint(
            "source IN ('one_time', 'subscription', 'comp')",
            name="ck_sudo_memberships_source",
        ),
        CheckConstraint(
            "revoked_reason IS NULL OR revoked_reason IN ('refund', 'dispute', 'admin')",
            name="ck_sudo_memberships_revoked_reason",
        ),
        Index("ix_sudo_memberships_user_id", "user_id"),
        Index("ix_sudo_memberships_customer_id", "customer_id"),
        Index("ix_sudo_memberships_expires_at", "expires_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    user_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        nullable=False,
    )
    role: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
    )
    source: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        server_default="one_time",
    )
    customer_id: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    checkout_id: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        unique=True,
    )
    order_id: Mapped[Optional[str]] = mapped_column(
        String(128),
        nullable=True,
        unique=True,
    )
    subscription_id: Mapped[Optional[str]] = mapped_column(
        String(128),
        nullable=True,
        unique=True,
    )
    price_id: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    amount_paid_cents: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )
    will_renew: Mapped[Optional[bool]] = mapped_column(
        Boolean,
        nullable=True,
    )
    purchased_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    refunded_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    revoked_reason: Mapped[Optional[str]] = mapped_column(
        String(16),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class SudoMembershipReminder(Base):
    """Per-membership renewal-reminder ledger.

    Each row is "reminder for membership X at threshold T (30 / 7 / 1
    days before expiry) was sent." UNIQUE(membership_id, days_before)
    lets the daily sweep blindly try-insert; on duplicate the IntegrityError
    means we already sent that threshold.
    """

    __tablename__ = "sudo_membership_reminders"
    __table_args__ = (
        UniqueConstraint(
            "membership_id", "days_before",
            name="uq_sudo_membership_reminders_membership_id_days_before",
        ),
        Index("ix_sudo_membership_reminders_membership_id", "membership_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    membership_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        nullable=False,
    )
    days_before: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class WebhookEventProcessed(Base):
    """Dedupe ledger for Polar webhook events.

    Polar delivers webhooks at-least-once, so the router records every
    successfully-verified delivery's ``webhook-id`` (standard-webhooks
    delivery id) in this table before dispatching; a duplicate ``event_id``
    short-circuits the handler with a 200. Keeps the table small by
    garbage-collecting old rows out-of-band.
    """

    __tablename__ = "webhook_events_processed"

    event_id: Mapped[str] = mapped_column(
        String(128),
        primary_key=True,
    )
    type: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        Index("ix_webhook_events_processed_processed_at", "processed_at"),
    )


class FeatureFlag(Base):
    """Database-backed feature flag with three operating modes.

    Modes: 'enabled' (everyone), 'admin_only' (visible only to admins),
    'disabled' (visible to nobody). Auto-created on first read of an
    unknown key with `mode='disabled'`.
    """

    __tablename__ = "feature_flags"
    __table_args__ = (
        CheckConstraint(
            "mode IN ('enabled', 'admin_only', 'disabled')",
            name="ck_feature_flags_mode",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    key: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        unique=True,
    )
    mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="disabled",
        server_default="disabled",
    )
    description: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class BytesBalance(Base):
    """User balance tracking for the bytes economy system.
    
    Tracks user balances, transaction totals, and daily streak information
    per guild. Uses compound primary key (guild_id, user_id) to ensure
    one balance record per user per guild.
    """
    
    __tablename__ = "bytes_balances"
    
    # Compound primary key
    guild_id: Mapped[str] = mapped_column(
        String, 
        primary_key=True,
        doc="Discord guild (server) snowflake ID"
    )
    user_id: Mapped[str] = mapped_column(
        String, 
        primary_key=True,
        doc="Discord user snowflake ID"
    )
    
    # Balance and transaction tracking
    balance: Mapped[int] = mapped_column(
        BigInteger, 
        nullable=False, 
        default=0,
        doc="Current balance of bytes"
    )
    total_received: Mapped[int] = mapped_column(
        BigInteger, 
        nullable=False, 
        default=0,
        doc="Total bytes received from all sources"
    )
    total_sent: Mapped[int] = mapped_column(
        BigInteger, 
        nullable=False, 
        default=0,
        doc="Total bytes sent to other users"
    )
    
    # Daily reward streak tracking
    streak_count: Mapped[int] = mapped_column(
        BigInteger, 
        nullable=False, 
        default=0,
        doc="Current consecutive daily reward streak"
    )
    last_daily: Mapped[Optional[date]] = mapped_column(
        Date, 
        nullable=True,
        doc="Date of last daily reward claim"
    )
    
    def __init__(self, **kwargs):
        """Initialize BytesBalance with default values."""
        # Set defaults for fields not provided
        kwargs.setdefault('balance', 0)
        kwargs.setdefault('total_received', 0)
        kwargs.setdefault('total_sent', 0)
        kwargs.setdefault('streak_count', 0)
        super().__init__(**kwargs)


class BytesTransaction(Base):
    """Transaction record for the bytes economy system.
    
    Records all bytes transfers between users, including peer-to-peer
    transfers and system rewards. Uses UUID primary key for uniqueness
    and includes indexes for common query patterns.
    """
    
    __tablename__ = "bytes_transactions"
    
    # Primary key
    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        doc="Unique transaction identifier"
    )
    
    # Guild context
    guild_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Discord guild (server) snowflake ID"
    )
    
    # Transaction participants
    giver_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Discord user ID of the giver"
    )
    giver_username: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Username of the giver at time of transaction"
    )
    receiver_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Discord user ID of the receiver"
    )
    receiver_username: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Username of the receiver at time of transaction"
    )
    
    # Transaction details
    amount: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        doc="Amount of bytes transferred"
    )
    reason: Mapped[Optional[str]] = mapped_column(
        String(200),  # Max 200 chars as per specification
        nullable=True,
        doc="Optional reason for the transaction"
    )
    
    # Timestamp fields
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="Timestamp when the transaction was created"
    )
    
    # Indexes for common queries - as per specification
    __table_args__ = (
        Index("ix_bytes_transactions_guild_id", "guild_id"),
        Index("ix_bytes_transactions_created_at", "created_at"),  # Missing from specification
        Index("ix_bytes_transactions_giver_id", "giver_id"),  
        Index("ix_bytes_transactions_receiver_id", "receiver_id"),
        Index("ix_bytes_transactions_guild_giver", "guild_id", "giver_id"),
        Index("ix_bytes_transactions_guild_receiver", "guild_id", "receiver_id"),
    )
    
    def __init__(self, **kwargs):
        """Initialize BytesTransaction with auto-generated ID if not provided."""
        # Set default UUID if not provided
        kwargs.setdefault('id', uuid4())
        super().__init__(**kwargs)


class BytesConfig(Base):
    """Configuration settings for the bytes economy system per guild.
    
    Stores guild-specific settings for daily rewards, transfer limits,
    streak bonuses, and role-based rewards. One config record per guild.
    Matches Session 2 specification exactly.
    """
    
    __tablename__ = "bytes_configs"
    
    # Primary key
    guild_id: Mapped[str] = mapped_column(
        String,
        primary_key=True,
        doc="Discord guild (server) snowflake ID"
    )
    
    # Balance and reward settings
    starting_balance: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=100,
        doc="Initial balance for new users"
    )
    daily_amount: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=10,
        doc="Base amount of bytes given for daily rewards"
    )
    
    # Streak bonus configuration (JSON)
    streak_bonuses: Mapped[dict] = mapped_column(
        JSON,
        nullable=False,
        default=lambda: {7: 2, 14: 4, 30: 10, 60: 20},
        doc="Streak day thresholds to bonus multipliers mapping"
    )
    
    # Transfer settings
    max_transfer: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1000,
        doc="Maximum amount that can be transferred at once"
    )
    transfer_cooldown_hours: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        doc="Hours between transfers (0 = no cooldown)"
    )
    
    # Role-based rewards (JSON)
    role_rewards: Mapped[dict] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
        doc="Role ID to minimum received amount mapping"
    )
    
    def __init__(self, **kwargs):
        """Initialize BytesConfig with default values per specification."""
        # Set defaults for fields not provided
        kwargs.setdefault('starting_balance', 100)
        kwargs.setdefault('daily_amount', 10)
        kwargs.setdefault('streak_bonuses', {8: 2, 16: 4, 32: 8, 64: 16})
        kwargs.setdefault('max_transfer', 1000)
        kwargs.setdefault('transfer_cooldown_hours', 0)
        kwargs.setdefault('role_rewards', {})
        super().__init__(**kwargs)
    
    @classmethod
    def get_defaults(cls, guild_id: str) -> 'BytesConfig':
        """Get default configuration for a guild.
        
        Args:
            guild_id: Discord guild ID
            
        Returns:
            BytesConfig instance with default values
        """
        return cls(
            guild_id=guild_id,
            starting_balance=100,
            daily_amount=10,
            streak_bonuses={8: 2, 16: 4, 32: 8, 64: 16},
            max_transfer=1000,
            transfer_cooldown_hours=0,
            role_rewards={}
        )


class Squad(Base):
    """Squad definition for team-based groupings.
    
    Represents a team that users can join, with configurable costs
    and member limits. Connected to Discord roles for permissions.
    """
    
    __tablename__ = "squads"
    
    # Primary key
    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        doc="Unique squad identifier"
    )
    
    # Guild and role linkage
    guild_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Discord guild (server) snowflake ID"
    )
    role_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Discord role snowflake ID associated with this squad"
    )
    
    # Squad metadata
    name: Mapped[str] = mapped_column(
        String(100),  # Max 100 chars as per specification
        nullable=False,
        doc="Display name of the squad"
    )
    description: Mapped[Optional[str]] = mapped_column(
        String(500),  # Max 500 chars as per specification
        nullable=True,
        doc="Optional description of the squad"
    )
    
    # Squad settings
    switch_cost: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=50,  # Default 50 as per specification
        doc="Cost in bytes to switch to this squad"
    )
    max_members: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        doc="Maximum number of members (null = no limit)"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        doc="Whether this squad is active and accepting members"
    )
    is_default: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        doc="Whether this is the default squad for auto-assignment when users earn bytes"
    )
    welcome_message: Mapped[Optional[str]] = mapped_column(
        String(500),  # Max 500 chars for welcome message
        nullable=True,
        doc="Custom welcome message shown when users join this squad"
    )
    announcement_channel: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
        doc="Discord channel ID for squad announcements (optional)"
    )
    
    # Relationships
    challenge_submissions: Mapped[list["ChallengeSubmission"]] = relationship(
        "ChallengeSubmission",
        back_populates="squad",
        cascade="all, delete-orphan"
    )
    
    # Indexes and constraints for common queries
    __table_args__ = (
        Index("ix_squads_guild_id", "guild_id"),
        Index("ix_squads_role_id", "role_id"),
        Index("ix_squads_guild_active", "guild_id", "is_active"),
        Index("ix_squads_guild_default", "guild_id", "is_default"),
        UniqueConstraint("guild_id", "role_id", name="uq_squads_guild_role"),  # Unique per specification
        # Note: The unique constraint for default squads is handled in the migration
        # because SQLAlchemy doesn't support partial unique constraints directly
    )
    
    def __init__(self, **kwargs):
        """Initialize Squad with auto-generated ID and defaults."""
        kwargs.setdefault('id', uuid4())
        kwargs.setdefault('switch_cost', 50)
        kwargs.setdefault('is_active', True)
        kwargs.setdefault('is_default', False)
        kwargs.setdefault('welcome_message', "Welcome to the squad! We're glad to have you aboard.")
        super().__init__(**kwargs)


class SquadMembership(Base):
    """Membership relationship between users and squads.
    
    Tracks which users belong to which squads. Uses compound primary key
    (squad_id, user_id) which is an improvement over the original spec's
    (guild_id, user_id) as it better enforces the business constraint.
    """
    
    __tablename__ = "squad_memberships"
    
    # Compound primary key (improved design)
    squad_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("squads.id", ondelete="CASCADE"),
        primary_key=True,
        doc="UUID of the squad"
    )
    user_id: Mapped[str] = mapped_column(
        String,
        primary_key=True,
        doc="Discord user snowflake ID"
    )
    
    # Additional fields per specification
    guild_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Discord guild (server) snowflake ID for indexing and queries"
    )
    joined_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        doc="Timestamp when the user joined this squad"
    )
    
    # Indexes for common queries
    __table_args__ = (
        Index("ix_squad_memberships_squad_id", "squad_id"),
        Index("ix_squad_memberships_user_id", "user_id"),
        Index("ix_squad_memberships_guild_id", "guild_id"),
        Index("ix_squad_memberships_guild_user", "guild_id", "user_id"),
    )
    
    def __init__(self, **kwargs):
        """Initialize SquadMembership with default joined_at timestamp."""
        kwargs.setdefault('joined_at', datetime.now(timezone.utc))
        super().__init__(**kwargs)


class HelpConversation(Base):
    """Help agent conversation tracking for audit and analytics.
    
    Stores complete conversation data including user questions, bot responses,
    context messages, and performance metrics. Designed for admin auditing,
    analytics, and system improvement with privacy controls and data retention.
    """
    
    __tablename__ = "help_conversations"
    
    # Primary identification
    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        doc="Unique identifier for the conversation"
    )
    session_id: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        index=True,
        doc="Session identifier for linking related conversations"
    )
    
    # Discord context
    guild_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
        doc="Discord guild (server) snowflake ID"
    )
    channel_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
        doc="Discord channel snowflake ID"
    )
    user_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
        doc="Discord user snowflake ID"
    )
    user_username: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        doc="Username at time of conversation"
    )
    
    # Conversation metadata
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
        doc="When the conversation started"
    )
    last_activity_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
        doc="Most recent activity timestamp"
    )
    interaction_type: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        doc="Type of interaction: 'slash_command' or 'mention'"
    )
    is_resolved: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        index=True,
        doc="Whether the conversation was resolved successfully"
    )
    
    # Content (with privacy controls)
    context_messages: Mapped[Optional[list]] = mapped_column(
        JSON,
        nullable=True,
        doc="Sanitized context messages from channel history"
    )
    user_question: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        doc="User's question or request"
    )
    bot_response: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        doc="Bot's generated response"
    )
    
    # Performance tracking
    tokens_used: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        doc="AI tokens consumed for response generation"
    )
    response_time_ms: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        doc="Response generation time in milliseconds"
    )
    
    # Privacy and retention
    retention_policy: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="standard",
        doc="Data retention policy: 'standard', 'minimal', 'sensitive'"
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
        doc="Auto-deletion timestamp based on retention policy"
    )
    is_sensitive: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        index=True,
        doc="Whether conversation contains sensitive information"
    )
    
    # Analytics metadata
    command_metadata: Mapped[Optional[dict]] = mapped_column(
        JSON,
        nullable=True,
        doc="Command-specific metadata for analytics and tracking"
    )
    
    # Audit fields
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="When the record was created"
    )
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        onupdate=func.now(),
        doc="When the record was last updated"
    )
    content_purged_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
        doc=(
            "When the Discord-sourced text on this row was scrubbed by the "
            "retention sweep. NULL means the content is still present."
        ),
    )

    # Database constraints and indexes
    # Note: expires_at and is_sensitive already have column-level index=True
    __table_args__ = (
        Index("ix_help_conversations_guild_started", "guild_id", "started_at"),
        Index("ix_help_conversations_user_started", "user_id", "started_at"),
        Index("ix_help_conversations_session_started", "session_id", "started_at"),
        Index("ix_help_conversations_tokens_started", "tokens_used", "started_at"),
    )
    
    def __init__(self, **kwargs):
        """Initialize HelpConversation with default timestamps."""
        now = datetime.now(timezone.utc)
        kwargs.setdefault('started_at', now)
        kwargs.setdefault('last_activity_at', now)
        kwargs.setdefault('created_at', now)
        
        # Every conversation expires on the same retention window, whatever its
        # policy label: the text here is Discord message content the user never
        # explicitly submitted to us, so it is scrubbed by the retention sweep
        # (smarter_dev.web.retention) as soon as the window elapses.
        kwargs.setdefault(
            'expires_at', kwargs['created_at'] + CONTENT_RETENTION_WINDOW
        )


        super().__init__(**kwargs)
    
    def __repr__(self) -> str:
        """String representation of the help conversation."""
        return f"<HelpConversation(id='{self.id}', user='{self.user_username}', tokens={self.tokens_used})>"


class ForumAgent(Base):
    """Forum monitoring agent configuration for AI-driven post responses.

    Stores per-guild agent configurations that monitor forum channels and
    automatically evaluate new posts to determine if they warrant AI responses.
    Each agent has a customizable system prompt and configurable thresholds.
    """

    __tablename__ = "forum_agents"

    # Primary key
    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        doc="Unique identifier for the forum agent"
    )

    # Guild context (index defined in __table_args__)
    guild_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Discord guild (server) snowflake ID"
    )
    
    # Agent identification
    name: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        doc="Human-readable name for the agent"
    )
    description: Mapped[str] = mapped_column(
        String(500),
        nullable=False,
        default="",
        doc="Optional description of the agent's purpose"
    )
    
    # Agent configuration
    system_prompt: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        doc="System prompt that defines agent behavior and response criteria"
    )
    monitored_forums: Mapped[list] = mapped_column(
        JSON,
        nullable=False,
        default=list,
        doc="List of Discord forum channel IDs to monitor"
    )
    
    # Response settings
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        index=True,
        doc="Whether this agent is actively monitoring and responding"
    )
    response_threshold: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        default=0.7,
        doc="Minimum confidence score (0.0-1.0) required to post a response"
    )
    max_responses_per_hour: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=5,
        doc="Maximum number of responses this agent can make per hour"
    )
    
    # User tagging settings
    enable_user_tagging: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        index=True,
        doc="Whether this agent performs topic classification for user tagging"
    )
    enable_responses: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        index=True,
        doc="Whether this agent generates AI responses to posts"
    )
    notification_topics: Mapped[list] = mapped_column(
        JSON,
        nullable=False,
        default=list,
        doc="List of topics this agent can classify posts into (max 25)"
    )
    
    # Audit fields
    created_by: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        doc="Username or identifier of who created this agent"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="Timestamp when the agent was created"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        doc="Timestamp when the agent was last modified"
    )
    
    # Database constraints and indexes
    __table_args__ = (
        Index("ix_forum_agents_guild_id", "guild_id"),
        Index("ix_forum_agents_guild_active", "guild_id", "is_active"),
        Index("ix_forum_agents_created_by", "created_by"),
        UniqueConstraint("guild_id", "name", name="uq_forum_agents_guild_name"),
        # Validation constraints
        CheckConstraint("response_threshold >= 0.0 AND response_threshold <= 1.0", name="ck_forum_agents_threshold_range"),
        CheckConstraint("max_responses_per_hour >= 0", name="ck_forum_agents_max_responses_positive"),
    )
    
    def __init__(self, **kwargs):
        """Initialize ForumAgent with default timestamps."""
        now = datetime.now(timezone.utc)
        kwargs.setdefault('created_at', now)
        kwargs.setdefault('updated_at', now)
        super().__init__(**kwargs)
    
    def __repr__(self) -> str:
        """String representation of the forum agent."""
        status = "active" if self.is_active else "inactive"
        return f"<ForumAgent(name='{self.name}', guild_id='{self.guild_id}', status='{status}')>"


class ForumAgentResponse(Base):
    """Record of forum agent post evaluation and response.
    
    Tracks each time an agent evaluates a forum post, including the AI's
    decision-making process, confidence score, token usage, and whether
    a response was actually posted. Used for analytics and audit purposes.
    """
    
    __tablename__ = "forum_agent_responses"
    
    # Primary key
    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        doc="Unique identifier for this response record"
    )
    
    # Agent relationship
    agent_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("forum_agents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        doc="Forum agent that evaluated this post"
    )
    
    # Discord context
    guild_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
        doc="Discord guild (server) snowflake ID"
    )
    channel_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
        doc="Discord forum channel snowflake ID"
    )
    thread_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
        doc="Discord thread (forum post) snowflake ID"
    )
    
    # Original post data
    post_title: Mapped[str] = mapped_column(
        String(300),
        nullable=False,
        doc="Title of the forum post"
    )
    post_content: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        doc="Content of the forum post"
    )
    author_display_name: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        doc="Display name of the post author"
    )
    post_tags: Mapped[list] = mapped_column(
        JSON,
        nullable=False,
        default=list,
        doc="Forum post tags as list of strings"
    )
    attachments: Mapped[list] = mapped_column(
        JSON,
        nullable=False,
        default=list,
        doc="List of attachment filenames from the post"
    )
    
    # AI evaluation results
    decision_reason: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        doc="AI's reasoning for whether to respond or not"
    )
    confidence_score: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        doc="AI confidence score (0.0-1.0) for the response decision"
    )
    response_content: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        doc="AI-generated response content (empty if no response)"
    )
    
    # Performance tracking
    tokens_used: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        doc="Total AI tokens consumed for evaluation and response generation"
    )
    response_time_ms: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        doc="Time taken for AI evaluation and response generation in milliseconds"
    )
    
    # Response status
    responded: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        index=True,
        doc="Whether a response was actually posted to Discord"
    )
    responded_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,

        doc="Timestamp when the response was posted (if responded=True)"
    )
    
    # Audit timestamp
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
        doc="Timestamp when the post was evaluated"
    )
    content_purged_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
        doc=(
            "When the post/response text on this row was scrubbed by the "
            "retention sweep. NULL means the content is still present."
        ),
    )

    # Database constraints and indexes
    __table_args__ = (
        Index("ix_forum_agent_responses_agent_created", "agent_id", "created_at"),
        Index("ix_forum_agent_responses_guild_created", "guild_id", "created_at"),
        Index("ix_forum_agent_responses_channel_created", "channel_id", "created_at"),
        Index("ix_forum_agent_responses_responded_at", "responded_at"),
        Index("ix_forum_agent_responses_tokens_created", "tokens_used", "created_at"),
        # Validation constraints
        CheckConstraint("confidence_score >= 0.0 AND confidence_score <= 1.0", name="ck_forum_agent_responses_confidence_range"),
        CheckConstraint("tokens_used >= 0", name="ck_forum_agent_responses_tokens_positive"),
        CheckConstraint("response_time_ms >= 0", name="ck_forum_agent_responses_time_positive"),
    )
    
    def __init__(self, **kwargs):
        """Initialize ForumAgentResponse with automatic timestamps."""
        now = datetime.now(timezone.utc)
        kwargs.setdefault('created_at', now)
        
        # Auto-set responded_at if responded is True
        if kwargs.get('responded', False) and 'responded_at' not in kwargs:
            kwargs['responded_at'] = now
            
        super().__init__(**kwargs)
    
    def __repr__(self) -> str:
        """String representation of the forum agent response."""
        status = "responded" if self.responded else "evaluated"
        return f"<ForumAgentResponse(agent_id='{self.agent_id}', thread_id='{self.thread_id}', status='{status}')>"


class ForumNotificationTopic(Base):
    """Available notification topics for forum user tagging.
    
    Defines the topics that forum agents can classify posts into for
    user notifications. Each guild/forum combination can have up to 25 topics.
    """
    
    __tablename__ = "forum_notification_topics"

    # Primary key
    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        doc="Unique identifier for the notification topic"
    )

    # Guild and forum context (indexes defined in __table_args__)
    guild_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Discord guild (server) snowflake ID"
    )
    forum_channel_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Discord forum channel snowflake ID"
    )
    
    # Topic definition
    topic_name: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        doc="Name of the notification topic"
    )
    topic_description: Mapped[Optional[str]] = mapped_column(
        String(500),
        nullable=True,
        doc="Optional description of what this topic covers"
    )
    
    # Audit timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="Timestamp when the topic was created"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        doc="Timestamp when the topic was last updated"
    )
    
    # Database constraints and indexes
    __table_args__ = (
        Index("ix_forum_notification_topics_guild_id", "guild_id"),
        Index("ix_forum_notification_topics_forum_channel_id", "forum_channel_id"),
        Index("ix_forum_notification_topics_guild_forum", "guild_id", "forum_channel_id"),
        UniqueConstraint("guild_id", "forum_channel_id", "topic_name", name="uq_forum_notification_topics_guild_forum_topic"),
    )
    
    def __init__(self, **kwargs):
        """Initialize ForumNotificationTopic with default timestamps."""
        now = datetime.now(timezone.utc)
        kwargs.setdefault('created_at', now)
        kwargs.setdefault('updated_at', now)
        super().__init__(**kwargs)
    
    def __repr__(self) -> str:
        """String representation of the notification topic."""
        return f"<ForumNotificationTopic(topic_name='{self.topic_name}', guild_id='{self.guild_id}')>"


class ForumUserSubscription(Base):
    """User subscriptions to forum notification topics.
    
    Tracks which users want to be notified about specific topics in
    specific forum channels, with configurable expiration times.
    """
    
    __tablename__ = "forum_user_subscriptions"
    
    # Primary key
    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        doc="Unique identifier for the subscription"
    )
    
    # User and guild context
    guild_id: Mapped[str] = mapped_column(
        String,
        nullable=False,

        doc="Discord guild (server) snowflake ID"
    )
    user_id: Mapped[str] = mapped_column(
        String,
        nullable=False,

        doc="Discord user snowflake ID"
    )
    username: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        doc="Username for audit purposes (literal @username format)"
    )
    forum_channel_id: Mapped[str] = mapped_column(
        String,
        nullable=False,

        doc="Discord forum channel snowflake ID"
    )
    
    # Subscription settings
    subscribed_topics: Mapped[list] = mapped_column(
        JSON,
        nullable=False,
        default=list,
        doc="List of topic names the user is subscribed to"
    )
    notification_hours: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="Hours until user no longer wants notifications (-1 for forever)"
    )
    
    # Audit timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="Timestamp when the subscription was created"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        doc="Timestamp when the subscription was last updated"
    )
    
    # Database constraints and indexes
    __table_args__ = (
        Index("ix_forum_user_subscriptions_guild_id", "guild_id"),
        Index("ix_forum_user_subscriptions_user_id", "user_id"),
        Index("ix_forum_user_subscriptions_forum_channel_id", "forum_channel_id"),
        Index("ix_forum_user_subscriptions_guild_forum", "guild_id", "forum_channel_id"),
        UniqueConstraint("guild_id", "user_id", "forum_channel_id", name="uq_forum_user_subscriptions_guild_user_forum"),
        CheckConstraint("notification_hours = -1 OR (notification_hours >= 1 AND notification_hours <= 8760)", name="ck_forum_user_subscriptions_notification_hours_valid"),
    )
    
    def __init__(self, **kwargs):
        """Initialize ForumUserSubscription with default timestamps and subscribed topics."""
        now = datetime.now(timezone.utc)
        kwargs.setdefault('created_at', now)
        kwargs.setdefault('updated_at', now)
        kwargs.setdefault('subscribed_topics', [])
        super().__init__(**kwargs)
    
    @property
    def is_expired(self) -> bool:
        """Check if this subscription has expired based on notification_hours."""
        if self.notification_hours == -1:  # Forever
            return False
        
        expiry_time = self.updated_at + timedelta(hours=self.notification_hours)
        return datetime.now(timezone.utc) > expiry_time
    
    def __repr__(self) -> str:
        """String representation of the user subscription."""
        return f"<ForumUserSubscription(username='{self.username}', guild_id='{self.guild_id}', topics={len(self.subscribed_topics)})>"

class Quest(Base):
    __tablename__ = "quests"

    # Identity
    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        doc="Unique quest identifier",
    )

    guild_id: Mapped[str] = mapped_column(
        String,
        nullable=False,

        doc="Discord guild (server) snowflake ID this quest belongs to",
    )

    # Human-facing content
    title: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
        doc="Quest title",
    )

    prompt: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        doc="Quest instructions / prompt shown to users",
    )

    quest_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="daily",
        doc="Quest type (daily, weekly, one_off, etc.)",
    )

    # Execution / validation scripts
    python_script: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        doc="Reference Python solution or logic",
    )

    input_generator_script: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        doc="Script to generate quest input (optional)",
    )

    solution_validator_script: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        doc="Script to validate user submissions",
    )

    # Audit
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        Index("ix_quests_guild_id", "guild_id"),
    )

    def __repr__(self) -> str:
        return f"<Quest(title='{self.title}', guild_id='{self.guild_id}', type='{self.quest_type}')>"

class QuestInput(Base):
    __tablename__ = "quest_inputs"

    daily_quest_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("daily_quests.id", ondelete="CASCADE"),
        primary_key=True,
        doc="Daily quest instance this input belongs to",
    )

    input_data: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        doc="Generated quest input",
    )

    result_data: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        doc="Expected result for validation",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class DailyQuest(Base):
    """Quest instance active for a specific date in a guild.

    Example:
    2025-12-10 → Quest X is active for this guild until end of day (UTC).
    """

    __tablename__ = "daily_quests"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        doc="Unique daily quest instance identifier",
    )

    guild_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
        doc="Discord guild (server) snowflake ID",
    )

    quest_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("quests.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        doc="Quest template this instance is based on",
    )

    is_announced: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        index=True,
        doc="Whether this daily quest has been announced"
    )

    announced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
        doc="When the daily quest was announced"
    )

    # Rotation info
    active_date: Mapped[date] = mapped_column(
        Date,
        nullable=False,
        index=True,
        doc="Date this quest is active for (UTC-based)",
    )

    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        doc="UTC timestamp when this daily quest stops being valid",
    )

    # Soft-disable flag
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        index=True,
        doc="Whether this daily quest instance is active",
    )

    quest: Mapped["Quest"] = relationship(
        "Quest",
        lazy="joined",
    )

    __table_args__ = (
        UniqueConstraint(
            "guild_id",
            "quest_id",
            "active_date",
            name="uq_daily_quests_per_day",
        ),
        Index(
            "ix_daily_quests_guild_date",
            "guild_id",
            "active_date",
        ),
    )

    @property
    def is_expired(self) -> bool:
        return datetime.now(timezone.utc) >= self.expires_at

class QuestSubmission(Base):
    __tablename__ = "quest_submissions"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )

    daily_quest_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("daily_quests.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )

    guild_id: Mapped[str] = mapped_column(
        String,
        index=True,
        nullable=False,
    )

    squad_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        index=True,
        nullable=False,
    )

    user_id: Mapped[str] = mapped_column(
        String,
        index=True,
        nullable=False,
    )

    username: Mapped[str] = mapped_column(
        String,
        nullable=False,
    )

    submitted_solution: Mapped[str] = mapped_column(Text, nullable=False)

    is_correct: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
    )

    is_first_success: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        index=True,
    )

    points_earned: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
    )

    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        Index(
            "ix_quest_submissions_daily_squad_first",
            "daily_quest_id",
            "squad_id",
            "is_first_success",
        ),
    )


class QuestProgress(Base):
    """Per-user completion tracking for a daily quest instance."""

    __tablename__ = "quest_progress"

    daily_quest_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("daily_quests.id", ondelete="CASCADE"),
        primary_key=True,
        doc="Daily quest instance this progress relates to",
    )
    user_id: Mapped[str] = mapped_column(
        String,
        primary_key=True,
        doc="Discord user snowflake ID",
    )
    guild_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
        doc="Guild (server) where this progress applies",
    )

    completions: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        doc="How many times the user has completed this daily quest today",
    )
    last_completed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="When the user last completed this quest",
    )

    __table_args__ = (
        Index("ix_quest_progress_guild_user", "guild_id", "user_id"),
    )

class Campaign(Base):
    """Campaign definition for challenge competitions.
    
    Represents a timed series of challenges that are released on a schedule
    with configurable announcement channels and scoring systems.
    """
    
    __tablename__ = "campaigns"
    
    # Primary key
    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        doc="Unique campaign identifier"
    )
    
    # Guild context
    guild_id: Mapped[str] = mapped_column(
        String,
        nullable=False,

        doc="Discord guild (server) snowflake ID"
    )
    
    # Campaign metadata
    title: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
        doc="Campaign title/name"
    )
    description: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        doc="Detailed campaign description and rules"
    )
    
    # Campaign schedule
    start_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,

        doc="When the campaign begins and first challenge is released"
    )
    release_cadence_hours: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=24,
        doc="Hours between challenge releases (1-168)"
    )
    
    # Discord integration
    announcement_channels: Mapped[list] = mapped_column(
        JSON,
        nullable=False,
        default=list,
        doc="List of Discord channel IDs for challenge announcements"
    )
    
    # Campaign status
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        index=True,
        doc="Whether this campaign is active and running"
    )
    
    # Audit fields
    created_by: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        doc="Username or identifier of who created this campaign"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="Timestamp when the campaign was created"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        doc="Timestamp when the campaign was last modified"
    )
    
    # Relationships
    challenges: Mapped[list["Challenge"]] = relationship(
        "Challenge",
        back_populates="campaign",
        cascade="all, delete-orphan",
        order_by="Challenge.order_position"
    )
    scheduled_messages: Mapped[list["ScheduledMessage"]] = relationship(
        "ScheduledMessage",
        back_populates="campaign",
        cascade="all, delete-orphan",
        order_by="ScheduledMessage.scheduled_time"
    )
    
    # Database constraints and indexes
    __table_args__ = (
        Index("ix_campaigns_guild_id", "guild_id"),
        Index("ix_campaigns_guild_active", "guild_id", "is_active"),
        Index("ix_campaigns_start_time", "start_time"),
        Index("ix_campaigns_created_by", "created_by"),
        UniqueConstraint("guild_id", "title", name="uq_campaigns_guild_title"),
        # Validation constraints
        CheckConstraint("release_cadence_hours >= 1 AND release_cadence_hours <= 168", name="ck_campaigns_cadence_range"),
    )
    
    def __init__(self, **kwargs):
        """Initialize Campaign with default timestamps."""
        now = datetime.now(timezone.utc)
        kwargs.setdefault('created_at', now)
        kwargs.setdefault('updated_at', now)
        kwargs.setdefault('release_cadence_hours', 24)
        kwargs.setdefault('description', '')
        kwargs.setdefault('announcement_channels', [])
        super().__init__(**kwargs)
    
    @property
    def is_started(self) -> bool:
        """Check if the campaign has started."""
        return datetime.now(timezone.utc) >= self.start_time
    
    @property
    def days_until_start(self) -> Optional[int]:
        """Get days until campaign starts (None if already started)."""
        if self.is_started:
            return None
        delta = self.start_time - datetime.now(timezone.utc)
        return delta.days
    
    def __repr__(self) -> str:
        """String representation of the campaign."""
        status = "active" if self.is_active else "inactive"
        return f"<Campaign(title='{self.title}', guild_id='{self.guild_id}', status='{status}')>"


class Challenge(Base):
    """Individual challenge within a campaign.
    
    Represents a single coding challenge with input generation and solution
    validation scripts, released according to the campaign schedule.
    """
    
    __tablename__ = "challenges"
    
    # Primary key
    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        doc="Unique challenge identifier"
    )
    
    # Campaign relationship
    campaign_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("campaigns.id", ondelete="CASCADE"),
        nullable=False,

        doc="Campaign this challenge belongs to"
    )
    
    # Challenge metadata
    title: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
        doc="Challenge title/name"
    )
    description: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        doc="Problem statement and requirements"
    )
    
    # Challenge configuration
    order_position: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        index=True,
        doc="Order position in campaign (1-based)"
    )
    points_value: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=100,
        doc="Base points awarded for correct solution"
    )
    
    # Challenge scripts
    python_script: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        doc="Main Python script content for the challenge"
    )
    input_generator_script: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        doc="Python script to generate personalized inputs"
    )
    solution_validator_script: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        doc="Python script to validate submitted answers"
    )
    
    # Release tracking
    is_released: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,

        doc="Whether this challenge has been released to participants"
    )
    released_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,

        doc="Timestamp when the challenge was released"
    )
    
    # Announcement tracking
    is_announced: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,

        doc="Whether this challenge has been announced to Discord channels"
    )
    announced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,

        doc="Timestamp when the challenge was announced to Discord channels"
    )
    
    # Audit timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="Timestamp when the challenge was created"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        doc="Timestamp when the challenge was last modified"
    )
    
    # Relationships
    campaign: Mapped["Campaign"] = relationship(
        "Campaign",
        back_populates="challenges"
    )
    challenge_inputs: Mapped[list["ChallengeInput"]] = relationship(
        "ChallengeInput",
        back_populates="challenge",
        cascade="all, delete-orphan"
    )
    submissions: Mapped[list["ChallengeSubmission"]] = relationship(
        "ChallengeSubmission",
        back_populates="challenge",
        cascade="all, delete-orphan"
    )
    
    # Database constraints and indexes
    __table_args__ = (
        Index("ix_challenges_campaign_id", "campaign_id"),
        Index("ix_challenges_campaign_position", "campaign_id", "order_position"),
        Index("ix_challenges_is_released", "is_released"),
        Index("ix_challenges_released_at", "released_at"),
        Index("ix_challenges_is_announced", "is_announced"),
        Index("ix_challenges_announced_at", "announced_at"),
        UniqueConstraint("campaign_id", "order_position", name="uq_challenges_campaign_position"),
        # Validation constraints
        CheckConstraint("order_position >= 1", name="ck_challenges_position_positive"),
        CheckConstraint("points_value >= 0", name="ck_challenges_points_non_negative"),
    )
    
    def __init__(self, **kwargs):
        """Initialize Challenge with default timestamps."""
        now = datetime.now(timezone.utc)
        kwargs.setdefault('created_at', now)
        kwargs.setdefault('updated_at', now)
        kwargs.setdefault('points_value', 100)
        kwargs.setdefault('is_released', False)
        kwargs.setdefault('is_announced', False)
        
        # Auto-set timestamps if flags are True
        if kwargs.get('is_released', False) and 'released_at' not in kwargs:
            kwargs['released_at'] = now
        
        if kwargs.get('is_announced', False) and 'announced_at' not in kwargs:
            kwargs['announced_at'] = now
            
        super().__init__(**kwargs)
    
    def calculate_release_time(self, campaign_start_time: datetime, release_cadence_hours: int) -> datetime:
        """Calculate when this challenge should be released based on campaign schedule."""
        hours_offset = (self.order_position - 1) * release_cadence_hours
        return campaign_start_time + timedelta(hours=hours_offset)
    
    def should_be_released(self, campaign_start_time: datetime, release_cadence_hours: int) -> bool:
        """Check if this challenge should be released based on current time."""
        release_time = self.calculate_release_time(campaign_start_time, release_cadence_hours)
        return datetime.now(timezone.utc) >= release_time
    
    def __repr__(self) -> str:
        """String representation of the challenge."""
        status = "released" if self.is_released else "pending"
        return f"<Challenge(title='{self.title}', position={self.order_position}, status='{status}')>"


class ChallengeInput(Base):
    """Squad-specific input data for challenges.
    
    Stores generated inputs and expected results for challenges on a per-squad basis.
    All members of the same squad receive the same input data to ensure fairness
    and consistent problem-solving conditions.
    """
    
    __tablename__ = "challenge_inputs"
    
    # Compound primary key (challenge_id, squad_id)
    challenge_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("challenges.id", ondelete="CASCADE"),
        primary_key=True,
        doc="UUID of the challenge"
    )
    squad_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("squads.id", ondelete="CASCADE"),
        primary_key=True,
        doc="UUID of the squad"
    )
    
    # Generated data
    input_data: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        doc="Generated input data for the challenge (JSON string or plain text)"
    )
    result_data: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        doc="Expected result/solution for the input data"
    )
    
    # Note: created_at and updated_at are automatically added by Base class
    
    # Relationships
    challenge: Mapped["Challenge"] = relationship(
        "Challenge",
        doc="Challenge this input belongs to"
    )
    squad: Mapped["Squad"] = relationship(
        "Squad",
        doc="Squad this input is generated for"
    )
    
    # Database constraints and indexes
    __table_args__ = (
        Index("ix_challenge_inputs_challenge_id", "challenge_id"),
        Index("ix_challenge_inputs_squad_id", "squad_id"),
        Index("ix_challenge_inputs_created_at", "created_at"),
    )
    
    # No custom __init__ needed - Base class handles timestamps
    
    def __repr__(self) -> str:
        """String representation of the challenge input."""
        return f"<ChallengeInput(challenge_id={self.challenge_id}, squad_id={self.squad_id})>"


class ScheduledMessage(Base):
    """Scheduled message definition for campaigns.
    
    Represents messages that are sent at specific times to campaign announcement channels.
    Unlike challenges, these messages have no interactive buttons and are informational only.
    """
    
    __tablename__ = "scheduled_messages"
    
    # Primary key
    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        doc="Unique scheduled message identifier"
    )
    
    # Campaign relationship
    campaign_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("campaigns.id", ondelete="CASCADE"),
        nullable=False,

        doc="Campaign this scheduled message belongs to"
    )
    
    # Message content
    title: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
        doc="Message title"
    )
    description: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        doc="Detailed message description (sent to squad channels)"
    )
    announcement_channel_message: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        doc="Optional message for campaign announcement channels (if not set, description is used)"
    )
    
    # Scheduling
    scheduled_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,

        doc="When this message should be sent"
    )
    
    # Status tracking
    is_sent: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,

        doc="Whether this scheduled message has been sent"
    )
    sent_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        doc="When the message was actually sent"
    )
    
    # Audit fields
    created_by: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        doc="Username or identifier of who created this message"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="Timestamp when the message was created"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        doc="Timestamp when the message was last modified"
    )
    
    # Relationships
    campaign: Mapped["Campaign"] = relationship(
        "Campaign",
        back_populates="scheduled_messages"
    )
    
    # Database constraints and indexes
    __table_args__ = (
        Index("ix_scheduled_messages_campaign_id", "campaign_id"),
        Index("ix_scheduled_messages_scheduled_time", "scheduled_time"),
        Index("ix_scheduled_messages_is_sent", "is_sent"),
        Index("ix_scheduled_messages_sent_at", "sent_at"),
        Index("ix_scheduled_messages_campaign_time", "campaign_id", "scheduled_time"),
        # Validation constraints
        CheckConstraint("scheduled_time IS NOT NULL", name="ck_scheduled_messages_time_required"),
    )
    
    def __init__(self, **kwargs):
        """Initialize ScheduledMessage with default timestamps."""
        now = datetime.now(timezone.utc)
        kwargs.setdefault('created_at', now)
        kwargs.setdefault('updated_at', now)
        kwargs.setdefault('description', '')
        kwargs.setdefault('is_sent', False)
        
        # Auto-set sent_at if is_sent is True
        if kwargs.get('is_sent', False) and 'sent_at' not in kwargs:
            kwargs['sent_at'] = now
            
        super().__init__(**kwargs)
    
    @property
    def is_due(self) -> bool:
        """Check if this scheduled message is due to be sent."""
        return not self.is_sent and datetime.now(timezone.utc) >= self.scheduled_time
    
    def __repr__(self) -> str:
        """String representation of the scheduled message."""
        status = "sent" if self.is_sent else "pending"
        return f"<ScheduledMessage(title='{self.title}', scheduled={self.scheduled_time}, status='{status}')>"


class ChallengeSubmission(Base):
    """Model for tracking challenge solution submissions and success records."""
    
    __tablename__ = "challenge_submissions"
    
    # Primary key
    id: Mapped[UUID] = mapped_column(
        PostgresUUID,
        primary_key=True,
        default=uuid4,
        doc="Unique identifier for the submission"
    )
    
    # Foreign keys
    challenge_id: Mapped[UUID] = mapped_column(
        PostgresUUID,
        ForeignKey("challenges.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        doc="Reference to the challenge"
    )
    squad_id: Mapped[UUID] = mapped_column(
        PostgresUUID,
        ForeignKey("squads.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        doc="Reference to the squad making the submission"
    )
    
    # User who submitted
    user_id: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        index=True,
        doc="Discord user ID who submitted the solution"
    )
    username: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        doc="Username of the submitting user for audit purposes"
    )
    
    # Submission data
    submitted_solution: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        doc="The solution text submitted by the user"
    )
    is_correct: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        doc="Whether the submitted solution matches the expected result"
    )
    is_first_success: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        doc="Whether this is the first correct submission for this squad/challenge"
    )
    points_earned: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        doc="Points earned for this submission (only for correct first submissions)"
    )
    
    # Timestamps
    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="Timestamp when the solution was submitted"
    )
    
    # Relationships
    challenge: Mapped["Challenge"] = relationship("Challenge", back_populates="submissions")
    squad: Mapped["Squad"] = relationship("Squad", back_populates="challenge_submissions")
    
    # Database constraints and indexes
    __table_args__ = (
        Index("ix_challenge_submissions_challenge_squad", "challenge_id", "squad_id"),
        Index("ix_challenge_submissions_user_submitted", "user_id", "submitted_at"),
        Index("ix_challenge_submissions_first_success", "is_first_success", "submitted_at"),
    )
    
    def __repr__(self) -> str:
        """String representation of the challenge submission."""
        status = "correct" if self.is_correct else "incorrect"
        first = " (first success)" if self.is_first_success else ""
        return f"<ChallengeSubmission(challenge_id={self.challenge_id}, squad_id={self.squad_id}, status='{status}'{first})>"


class SquadSaleEvent(Base):
    """Squad sale event model for timed discount events on squad joining/switching.
    
    Allows administrators to create special sale events with configurable discounts
    for squad joining and switching costs. Events are time-based with automatic
    start/end based on duration.
    """
    
    __tablename__ = "squad_sale_events"
    
    # Primary key
    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        doc="Unique identifier for the sale event"
    )
    
    # Guild context
    guild_id: Mapped[str] = mapped_column(
        String,
        nullable=False,

        doc="Discord guild (server) snowflake ID"
    )
    
    # Event metadata
    name: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        doc="Name of the sale event"
    )
    description: Mapped[str] = mapped_column(
        String(500),
        nullable=False,
        default="",
        doc="Description of the sale event"
    )
    
    # Event timing
    start_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,

        doc="When the sale event starts"
    )
    duration_hours: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="Duration of the sale event in hours"
    )
    
    # Discount configuration
    join_discount_percent: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        doc="Percentage discount for joining a squad (0-100)"
    )
    switch_discount_percent: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        doc="Percentage discount for switching squads (0-100)"
    )
    
    # Event status
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        index=True,
        doc="Whether this sale event is active"
    )
    
    # Audit fields
    created_by: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        doc="Username or identifier of who created this event"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="Timestamp when the event was created"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        doc="Timestamp when the event was last modified"
    )
    
    # Database constraints and indexes
    __table_args__ = (
        Index("ix_squad_sale_events_guild_id", "guild_id"),
        Index("ix_squad_sale_events_guild_active", "guild_id", "is_active"),
        Index("ix_squad_sale_events_start_time", "start_time"),
        Index("ix_squad_sale_events_created_by", "created_by"),
        UniqueConstraint("guild_id", "name", name="uq_squad_sale_events_guild_name"),
        # Validation constraints
        CheckConstraint("join_discount_percent >= 0 AND join_discount_percent <= 100", name="ck_squad_sale_events_join_discount_range"),
        CheckConstraint("switch_discount_percent >= 0 AND switch_discount_percent <= 100", name="ck_squad_sale_events_switch_discount_range"),
        CheckConstraint("duration_hours >= 1", name="ck_squad_sale_events_duration_positive"),
    )
    
    def __init__(self, **kwargs):
        """Initialize SquadSaleEvent with default timestamps."""
        now = datetime.now(timezone.utc)
        kwargs.setdefault('created_at', now)
        kwargs.setdefault('updated_at', now)
        kwargs.setdefault('description', '')
        kwargs.setdefault('join_discount_percent', 0)
        kwargs.setdefault('switch_discount_percent', 0)
        kwargs.setdefault('is_active', True)
        super().__init__(**kwargs)
    
    @property
    def end_time(self) -> datetime:
        """Calculate when the sale event ends."""
        return self.start_time + timedelta(hours=self.duration_hours)
    
    @property
    def is_currently_active(self) -> bool:
        """Check if the sale event is currently active based on time and status."""
        if not self.is_active:
            return False
        now = datetime.now(timezone.utc)
        return self.start_time <= now <= self.end_time
    
    @property
    def days_until_start(self) -> Optional[int]:
        """Get days until sale starts (None if already started)."""
        if self.has_started:
            return None
        delta = self.start_time - datetime.now(timezone.utc)
        return delta.days
    
    @property
    def has_started(self) -> bool:
        """Check if the sale event has started."""
        return datetime.now(timezone.utc) >= self.start_time
    
    @property
    def has_ended(self) -> bool:
        """Check if the sale event has ended."""
        return datetime.now(timezone.utc) > self.end_time
    
    @property
    def time_remaining_hours(self) -> Optional[int]:
        """Get hours remaining in the sale (None if not active)."""
        if not self.is_currently_active:
            return None
        delta = self.end_time - datetime.now(timezone.utc)
        return max(0, int(delta.total_seconds() // 3600))
    
    def calculate_discounted_cost(self, original_cost: int, is_switch: bool) -> int:
        """Calculate the discounted cost for squad joining/switching.
        
        Args:
            original_cost: The original cost before discount
            is_switch: True if this is a squad switch, False if first join
            
        Returns:
            The discounted cost
        """
        if not self.is_currently_active:
            return original_cost
        
        discount_percent = self.switch_discount_percent if is_switch else self.join_discount_percent
        if discount_percent == 0:
            return original_cost
        
        discount_amount = int(original_cost * discount_percent / 100)
        return max(0, original_cost - discount_amount)
    
    def __repr__(self) -> str:
        """String representation of the squad sale event."""
        status = "active" if self.is_currently_active else "inactive"
        return f"<SquadSaleEvent(name='{self.name}', guild_id='{self.guild_id}', status='{status}')>"


class RepeatingMessage(Base):
    """Repeating scheduled message model for guild channels.
    
    Allows administrators to create messages that repeat at regular intervals
    in specified Discord channels, with optional role mentions and UTC timing.
    """
    
    __tablename__ = "repeating_messages"
    
    # Primary key
    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        doc="Unique identifier for the repeating message"
    )
    
    # Guild and channel context
    guild_id: Mapped[str] = mapped_column(
        String,
        nullable=False,

        doc="Discord guild (server) snowflake ID"
    )
    channel_id: Mapped[str] = mapped_column(
        String,
        nullable=False,

        doc="Discord channel snowflake ID where messages are sent"
    )
    
    # Message content
    message_content: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        doc="The message text to send repeatedly"
    )
    role_id: Mapped[Optional[str]] = mapped_column(
        String,
        nullable=True,
        doc="Optional Discord role ID to mention with the message"
    )
    
    # Scheduling configuration
    start_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
        doc="UTC datetime when the first message should be sent"
    )
    interval_minutes: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="Minutes between repeated messages (minimum 1)"
    )
    
    # Runtime state
    next_send_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,

        doc="UTC datetime when the next message should be sent"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        index=True,
        doc="Whether this repeating message is active"
    )
    
    # Statistics
    total_sent: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        doc="Total number of messages sent successfully"
    )
    last_sent_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        doc="When the last message was successfully sent"
    )
    
    # Audit fields
    created_by: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        doc="Username or identifier of who created this repeating message"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="Timestamp when the repeating message was created"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        doc="Timestamp when the repeating message was last modified"
    )
    
    # Database constraints and indexes
    __table_args__ = (
        Index("ix_repeating_messages_guild_id", "guild_id"),
        Index("ix_repeating_messages_channel_id", "channel_id"),
        Index("ix_repeating_messages_next_send_time", "next_send_time"),
        Index("ix_repeating_messages_guild_active", "guild_id", "is_active"),
        Index("ix_repeating_messages_due", "is_active", "next_send_time"),
        Index("ix_repeating_messages_created_by", "created_by"),
        # Validation constraints
        CheckConstraint("interval_minutes >= 1", name="ck_repeating_messages_interval_positive"),
        CheckConstraint("total_sent >= 0", name="ck_repeating_messages_total_sent_non_negative"),
    )
    
    def __init__(self, **kwargs):
        """Initialize RepeatingMessage with default timestamps and next_send_time."""
        now = datetime.now(timezone.utc)
        kwargs.setdefault('created_at', now)
        kwargs.setdefault('updated_at', now)
        kwargs.setdefault('total_sent', 0)
        kwargs.setdefault('is_active', True)
        
        # Set next_send_time to start_time if not provided
        if 'next_send_time' not in kwargs and 'start_time' in kwargs:
            kwargs['next_send_time'] = kwargs['start_time']
        
        super().__init__(**kwargs)
    
    @property
    def is_due(self) -> bool:
        """Check if this repeating message is due to be sent."""
        return self.is_active and datetime.now(timezone.utc) >= self.next_send_time
    
    @property
    def has_started(self) -> bool:
        """Check if the repeating message schedule has started."""
        return datetime.now(timezone.utc) >= self.start_time
    
    def calculate_next_send_time(self) -> datetime:
        """Calculate the next send time maintaining the original schedule interval.
        
        Rule: If we missed xx:11 and it's now xx:13, the next send should be xx:13 (xx:11 + 2min),
        NOT xx:15 (xx:13 + 2min). Always calculate from the original missed time.
        """
        
        now = datetime.now(timezone.utc)
        
        old_next_send_time = self.next_send_time
        
        # Calculate next send from the ORIGINAL scheduled time (not current time)
        candidate_next_send_time = self.next_send_time + timedelta(minutes=self.interval_minutes)
        
        # If we're still behind (multiple missed intervals), advance to current time
        # but maintain the original schedule pattern
        while candidate_next_send_time < now:
            candidate_next_send_time += timedelta(minutes=self.interval_minutes)
        
        print(f"🔄 SCHEDULE CALC for {self.id}: missed_time={old_next_send_time}, now={now}, interval={self.interval_minutes}min, next={candidate_next_send_time}")
        logger.warning(f"SCHEDULE CALC for {self.id}: missed_time={old_next_send_time}, now={now}, interval={self.interval_minutes}min, next={candidate_next_send_time}")
        
        return candidate_next_send_time
    
    def update_after_send(self) -> None:
        """Update statistics and next send time after successful message send."""
        
        now = datetime.now(timezone.utc)
        old_next_send_time = self.next_send_time
        
        self.total_sent += 1
        self.last_sent_at = now
        self.next_send_time = self.calculate_next_send_time()
        self.updated_at = now
        
        print(f"📤 UPDATE AFTER SEND {self.id}: sent_at={now}, old_next={old_next_send_time}, new_next={self.next_send_time}, total={self.total_sent}")
        logger.warning(f"UPDATE AFTER SEND {self.id}: sent_at={now}, old_next={old_next_send_time}, new_next={self.next_send_time}, total={self.total_sent}")
    
    def get_formatted_message(self) -> str:
        """Get the message content formatted with optional role mention."""
        if self.role_id:
            return f"{self.message_content}\n\n<@&{self.role_id}>"
        return self.message_content
    
    def __repr__(self) -> str:
        """String representation of the repeating message."""
        status = "active" if self.is_active else "inactive"
        return f"<RepeatingMessage(guild_id='{self.guild_id}', channel_id='{self.channel_id}', status='{status}')>"


class AuditLogConfig(Base):
    """Audit log configuration per guild for Discord event logging.

    Stores guild-specific settings for audit logging events like member join/leave,
    bans, message edits/deletes, and user changes. Logs are sent as embeds to the
    configured audit channel.
    """

    __tablename__ = "audit_log_configs"

    # Primary key
    guild_id: Mapped[str] = mapped_column(
        String,
        primary_key=True,
        doc="Discord guild (server) snowflake ID"
    )

    # Audit channel configuration
    audit_channel_id: Mapped[Optional[str]] = mapped_column(
        String,
        nullable=True,
        doc="Discord channel ID where audit logs are sent"
    )

    # Member event logging
    log_member_join: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        doc="Log when members join the guild"
    )
    log_member_leave: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        doc="Log when members leave the guild"
    )
    log_member_ban: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        doc="Log when members are banned"
    )
    log_member_unban: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        doc="Log when members are unbanned"
    )

    # Message event logging
    log_message_edit: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        doc="Log when messages are edited"
    )
    log_message_delete: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        doc="Log when messages are deleted"
    )

    # User change event logging
    log_username_change: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        doc="Log when users change their username"
    )
    log_nickname_change: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        doc="Log when users change their nickname in the guild"
    )
    log_role_change: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        doc="Log when user roles are added or removed"
    )

    # Audit timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="Timestamp when the config was created"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        doc="Timestamp when the config was last updated"
    )

    # Database constraints and indexes
    __table_args__ = (
        Index("ix_audit_log_configs_guild_id", "guild_id"),
    )

    def __init__(self, **kwargs):
        """Initialize AuditLogConfig with default values."""
        now = datetime.now(timezone.utc)
        kwargs.setdefault('created_at', now)
        kwargs.setdefault('updated_at', now)
        kwargs.setdefault('log_member_join', True)
        kwargs.setdefault('log_member_leave', True)
        kwargs.setdefault('log_member_ban', True)
        kwargs.setdefault('log_member_unban', True)
        kwargs.setdefault('log_message_edit', False)
        kwargs.setdefault('log_message_delete', False)
        kwargs.setdefault('log_username_change', False)
        kwargs.setdefault('log_nickname_change', False)
        kwargs.setdefault('log_role_change', False)
        super().__init__(**kwargs)

    @classmethod
    def get_defaults(cls, guild_id: str) -> 'AuditLogConfig':
        """Get default configuration for a guild.

        Args:
            guild_id: Discord guild ID

        Returns:
            AuditLogConfig instance with default values
        """
        return cls(guild_id=guild_id)

    def __repr__(self) -> str:
        """String representation of the audit log config."""
        return f"<AuditLogConfig(guild_id='{self.guild_id}', channel='{self.audit_channel_id}')>"


class AdventOfCodeConfig(Base):
    """Advent of Code configuration per guild for daily challenge threads.

    Stores guild-specific settings for automatic creation of daily Advent of Code
    discussion threads in a designated forum channel.

    Retained for its data only. The bot feature, its API and its admin page were
    removed in 2026-10; nothing reads or writes this table. The model stays so
    the table keeps its alembic owner and autogenerate never proposes dropping
    it. Dropping it is a separate, deliberate migration.
    """

    __tablename__ = "advent_of_code_configs"

    # Primary key
    guild_id: Mapped[str] = mapped_column(
        String,
        primary_key=True,
        doc="Discord guild (server) snowflake ID"
    )

    # Forum channel configuration
    forum_channel_id: Mapped[Optional[str]] = mapped_column(
        String,
        nullable=True,
        doc="Discord forum channel ID where AoC threads are created"
    )

    # Feature toggle
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        doc="Whether automatic thread creation is enabled"
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="When this config was created"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        doc="When this config was last updated"
    )

    # Relationship to posted threads
    posted_threads: Mapped[list["AdventOfCodeThread"]] = relationship(
        "AdventOfCodeThread",
        back_populates="config",
        cascade="all, delete-orphan"
    )

    def __init__(self, **kwargs):
        """Initialize AdventOfCodeConfig with default values."""
        now = datetime.now(timezone.utc)
        kwargs.setdefault('created_at', now)
        kwargs.setdefault('updated_at', now)
        kwargs.setdefault('is_active', False)
        super().__init__(**kwargs)

    def __repr__(self) -> str:
        """String representation of the AoC config."""
        return f"<AdventOfCodeConfig(guild_id='{self.guild_id}', channel='{self.forum_channel_id}', active={self.is_active})>"


class AdventOfCodeThread(Base):
    """Tracks Advent of Code threads that have been created.

    Records which day's threads have been successfully posted to prevent
    duplicate thread creation and provide audit history.

    Retained for its data only, like :class:`AdventOfCodeConfig`.
    """

    __tablename__ = "advent_of_code_threads"

    # Primary key
    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        doc="Unique identifier for the thread record"
    )

    # Foreign key to config
    guild_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("advent_of_code_configs.guild_id", ondelete="CASCADE"),
        nullable=False,
        doc="Discord guild (server) snowflake ID"
    )

    # Day tracking
    year: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="Advent of Code year"
    )
    day: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="Day of the challenge (1-25)"
    )

    # Thread details
    thread_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Discord thread/post snowflake ID"
    )
    thread_title: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Title of the created thread"
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="When the thread was created"
    )

    # Relationship back to config
    config: Mapped["AdventOfCodeConfig"] = relationship(
        "AdventOfCodeConfig",
        back_populates="posted_threads"
    )

    # Constraints
    __table_args__ = (
        # Ensure unique thread per guild/year/day
        UniqueConstraint("guild_id", "year", "day", name="uq_aoc_thread_guild_year_day"),
        Index("ix_aoc_threads_guild_id", "guild_id"),
        Index("ix_aoc_threads_year_day", "year", "day"),
    )

    def __init__(self, **kwargs):
        """Initialize AdventOfCodeThread."""
        kwargs.setdefault('id', uuid4())
        kwargs.setdefault('created_at', datetime.now(timezone.utc))
        super().__init__(**kwargs)

    def __repr__(self) -> str:
        """String representation of the AoC thread record."""
        return f"<AdventOfCodeThread(guild='{self.guild_id}', year={self.year}, day={self.day})>"



class ModerationFilterConfig(Base):
    """Per-guild configuration for the bot-core content filters.

    One row per guild: blocked TLDs, Discord invites and the webhook killer
    (:mod:`smarter_dev.bot.content_filter`), edited on the admin Content
    Filters page. Every filter ships disabled.

    The spam engine, spam ring, staff-role and report-channel columns this
    table used to carry moved to the guild's moderation policy
    (``moderation_policies``, #241) and were dropped in #242.
    """

    __tablename__ = "moderation_filter_configs"

    # Primary key
    guild_id: Mapped[str] = mapped_column(
        String,
        primary_key=True,
        doc="Discord guild (server) snowflake ID"
    )

    content_filter_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        doc="Master toggle for message content filtering (TLD, invite, webhook killer)"
    )
    blocked_tlds: Mapped[list] = mapped_column(
        JSON,
        nullable=False,
        default=list,
        doc="Blocked top-level domains including the leading dot (e.g. ['.gay', '.xxx'])"
    )
    invite_filter_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        doc="Whether Discord invite links are removed from messages"
    )
    invite_filter_exempt_category_ids: Mapped[list] = mapped_column(
        JSON,
        nullable=False,
        default=list,
        doc="Channel category snowflake IDs where the invite filter does not apply"
    )
    webhook_killer_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        doc="Whether webhooks posting filtered content are deleted on detection"
    )
    mod_log_channel_id: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        default=None,
        doc=(
            "Channel snowflake ID saved by the Content Filters form. Not read "
            "at runtime since #242: content-filter incidents are reported to "
            "the moderation policy's report channel"
        )
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="When this config was created"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        doc="When this config was last updated"
    )

    # Database constraints and indexes
    __table_args__ = (
        Index("ix_moderation_filter_configs_guild_id", "guild_id"),
    )

    def __init__(self, **kwargs):
        """Initialize ModerationFilterConfig with every filter off."""
        now = datetime.now(UTC)
        kwargs.setdefault("created_at", now)
        kwargs.setdefault("updated_at", now)

        kwargs.setdefault("content_filter_enabled", False)
        kwargs.setdefault("blocked_tlds", [])
        kwargs.setdefault("invite_filter_enabled", False)
        kwargs.setdefault("invite_filter_exempt_category_ids", [])
        kwargs.setdefault("webhook_killer_enabled", False)

        super().__init__(**kwargs)

    @classmethod
    def get_defaults(cls, guild_id: str) -> ModerationFilterConfig:
        """The default configuration for a guild: every filter off."""
        return cls(guild_id=guild_id)

    def __repr__(self) -> str:
        """String representation of the moderation filter config."""
        return (
            f"<ModerationFilterConfig(guild_id='{self.guild_id}', "
            f"content_filter={self.content_filter_enabled})>"
        )


class GuildRulesConfig(Base):
    """Per-guild rules, authored as one markdown document by an admin.

    One row per guild. The document is stored verbatim; turning it into the
    ordered, individually addressable rules the ``/rule`` command cites is the
    job of :func:`smarter_dev.web.guild_rules.parse_guild_rules`, which owns the
    format (one markdown heading per rule) and never raises on malformed input.
    Storing the raw text rather than parsed rows keeps the admin's document the
    single source of truth and lets the format evolve without a migration.
    """

    __tablename__ = "guild_rules_configs"

    # Primary key
    guild_id: Mapped[str] = mapped_column(
        String,
        primary_key=True,
        doc="Discord guild (server) snowflake ID"
    )

    rules_markdown: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        doc=(
            "The guild's rules as admin-authored markdown, stored verbatim with "
            "LF line endings. One heading (e.g. '## No self-promotion') starts "
            "each rule; text before the first heading is a preamble. Empty means "
            "the guild has not written any rules yet."
        )
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        doc="When this config was created"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        doc="When this config was last updated"
    )

    # Database constraints and indexes
    __table_args__ = (
        Index("ix_guild_rules_configs_guild_id", "guild_id"),
    )

    def __init__(self, **kwargs):
        """Initialize GuildRulesConfig with an empty rules document."""
        now = datetime.now(UTC)
        kwargs.setdefault("created_at", now)
        kwargs.setdefault("updated_at", now)
        kwargs.setdefault("rules_markdown", "")

        super().__init__(**kwargs)

    @classmethod
    def get_defaults(cls, guild_id: str) -> GuildRulesConfig:
        """Get the default rules configuration for a guild.

        Args:
            guild_id: Discord guild ID

        Returns:
            GuildRulesConfig instance with an empty rules document
        """
        return cls(guild_id=guild_id)

    def __repr__(self) -> str:
        """String representation of the guild rules config."""
        return (
            f"<GuildRulesConfig(guild_id='{self.guild_id}', "
            f"markdown_chars={len(self.rules_markdown or '')})>"
        )


class SearchResultPreview(Base):
    """Short-lived, immutable preview of results an agent web search saw.

    The public URL carries a random capability token; only its SHA-256 hash is
    stored here. A preview is reserved before the search starts so the bot can
    link to it in the initial tool-use message, then populated when Brave
    returns. Loading the preview never initiates a search.
    """

    __tablename__ = "search_result_previews"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    access_token_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    query: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    results: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'ready', 'failed')",
            name="search_result_previews_status",
        ),
    )


class ResearchSession(Base):
    """A research session created by the Scan research agent."""

    __tablename__ = "research_sessions"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    query: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    slug: Mapped[Optional[str]] = mapped_column(
        String(250), nullable=True, unique=True, index=True,
    )
    user_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    guild_id: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    channel_id: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="running"
    )
    response: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    sources: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True, default=list)
    tool_log: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True, default=list)
    followups: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True, default=list)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    context: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    pipeline_mode: Mapped[str] = mapped_column(String(20), default="lite")
    cache_read_tokens: Mapped[int] = mapped_column(default=0)
    cache_write_tokens: Mapped[int] = mapped_column(default=0)
    model_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    cost_usd: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 6), nullable=True)

    def __repr__(self) -> str:
        return f"<ResearchSession(id='{self.id}', status='{self.status}')>"


class ScanUserProfile(Base):
    """Evolving profile of a Scan user built from their research queries.

    Each time a user submits a query, Gemini 3 Flash evaluates it against the
    existing profile and writes an updated 2-5 paragraph summary describing
    the user's interests, skill level, and research patterns.
    """

    __tablename__ = "scan_user_profiles"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    user_id: Mapped[str] = mapped_column(
        String(100), nullable=False, unique=True, index=True,
    )
    profile: Mapped[str] = mapped_column(Text, nullable=False, default="")
    technologies: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    recent_queries: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    query_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    suggested_queries: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    opt_out_narrative: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    opt_out_technologies: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    def __repr__(self) -> str:
        return f"<ScanUserProfile(user_id='{self.user_id}', queries={self.query_count})>"


class ScanServiceUsage(Base):
    """Internal service usage tracking for Scan background tasks.

    Tracks costs that are not user-facing (e.g. profiler LLM calls) separately
    from per-session costs.  Each row is a single invocation of an internal agent.
    """

    __tablename__ = "scan_service_usage"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    task_type: Mapped[str] = mapped_column(
        String(50), nullable=False, index=True,
    )
    model_name: Mapped[str] = mapped_column(String(100), nullable=False)
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    cache_read_tokens: Mapped[int] = mapped_column(default=0)
    cache_write_tokens: Mapped[int] = mapped_column(default=0)
    cost_usd: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 6), nullable=True)
    user_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    session_id: Mapped[Optional[UUID]] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=True,
    )

    def __repr__(self) -> str:
        return f"<ScanServiceUsage(task='{self.task_type}', cost={self.cost_usd})>"


class SpamRingIncident(Base):
    """One spam ring the bot swept, with the transcript saved before deletion.

    Written by ``smarter_dev/bot/spam_ring.py`` and committed BEFORE any message
    is deleted, so the evidence survives even if the rest of the sweep fails.
    The transcript is member content: the hourly retention sweep deletes the
    whole row once it is ``MODERATION_TRANSCRIPT_MAX`` (90 days) old. The
    per-account ``moderation_actions`` rows stay, as every moderation record does.
    """

    __tablename__ = "spam_ring_incidents"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    guild_id: Mapped[str] = mapped_column(String, nullable=False)
    channel_id: Mapped[str] = mapped_column(String, nullable=False)
    trigger_message_id: Mapped[str] = mapped_column(
        String, nullable=False, doc="The ad that confirmed the ring"
    )
    participant_user_ids: Mapped[list] = mapped_column(
        JSON, nullable=False, default=list, doc="Every account the sweep actioned"
    )
    transcript: Mapped[str] = mapped_column(
        Text, nullable=False, doc="Plain-text transcript, follow-up lines appended"
    )
    report_channel_id: Mapped[str | None] = mapped_column(String, nullable=True)
    report_message_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
    )

    __table_args__ = (
        Index("ix_spam_ring_incidents_created_at", "created_at"),
        Index("ix_spam_ring_incidents_guild_channel", "guild_id", "channel_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<SpamRingIncident(guild='{self.guild_id}', channel='{self.channel_id}', "
            f"participants={len(self.participant_user_ids or [])})>"
        )


class ModerationAction(Base):
    """Unified tracking table for all moderation actions.

    Records warns, kicks, bans, unbans, and timeouts regardless of source
    (AI agent, manual slash command, or Discord audit log detection).

    Since the action gateway (``smarter_dev.web.moderation_gateway``) every
    automated and manual action of the bot writes one row per confirmed
    effect, linked to its incident and operation. Rows written before that,
    and actions other people took (``source="audit_log"``), have no incident.
    """

    __tablename__ = "moderation_actions"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    guild_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Discord guild snowflake ID",
    )
    target_user_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Discord user ID of the actioned user",
    )
    target_username: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Username snapshot at action time",
    )
    moderator_user_id: Mapped[Optional[str]] = mapped_column(
        String,
        nullable=True,
        doc="Discord user ID of moderator (null for AI actions)",
    )
    moderator_username: Mapped[Optional[str]] = mapped_column(
        String,
        nullable=True,
        doc="Moderator username snapshot",
    )
    action_type: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        doc="Action type: warn, kick, ban, unban, timeout",
    )
    reason: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        doc="Reason for the moderation action",
    )
    duration_seconds: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        doc="Duration in seconds (for timeouts)",
    )
    source: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="ai",
        server_default="ai",
        doc="Action source: ai, manual, audit_log, handler",
    )
    channel_id: Mapped[Optional[str]] = mapped_column(
        String,
        nullable=True,
        doc="Channel where the trigger occurred",
    )
    trigger_message_id: Mapped[Optional[str]] = mapped_column(
        String,
        nullable=True,
        doc="Message ID that triggered AI moderation",
    )
    ai_context_summary: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        doc="AI's summary of the situation (AI-initiated actions only)",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    content_purged_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
        doc=(
            "When ``ai_context_summary`` was scrubbed by the retention sweep. "
            "The action record itself — who, what, when, and the reason given "
            "— is kept as a moderation audit trail; only the retelling of the "
            "channel conversation goes."
        ),
    )
    incident_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("moderation_incidents.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        doc="The incident this effect belongs to (gateway actions only)",
    )
    operation_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("moderation_operations.id", ondelete="SET NULL"),
        nullable=True,
        unique=True,
        doc="The gateway operation that confirmed this effect; one row per operation",
    )
    actor: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        doc="Which system acted: spam_engine, spam_ring, triage, handler:<name>, manual",
    )
    rule: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        doc="The rules or detectors that fired, as the incident report names them",
    )
    applied_duration_seconds: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        doc="For a timeout, how long Discord actually holds it from the moment it landed",
    )
    evidence: Mapped[dict | None] = mapped_column(
        JSON,
        nullable=True,
        doc="Ids only (messages, channels, expiry): never message text",
    )
    audit_entry_id: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="Discord audit-log entry that echoes this action, once linked",
    )

    __table_args__ = (
        Index("ix_mod_actions_guild_user", "guild_id", "target_user_id"),
        Index("ix_mod_actions_guild_type", "guild_id", "action_type"),
    )

    def __repr__(self) -> str:
        return f"<ModerationAction(type='{self.action_type}', target='{self.target_username}', source='{self.source}')>"


class ModerationIncident(Base):
    """One moderation incident: every detector and effect about one situation.

    The action gateway (``smarter_dev.web.moderation_gateway``) opens one when
    a detector first proposes an action and joins later proposals to it: the
    same target with a related trigger (the same message, a copy of it posted
    elsewhere, a ring alias) inside :data:`active_until`. It owns the one
    report in the moderators' channel, which it edits as the incident grows.

    The row holds ids and bookkeeping only. What members wrote is in
    ``moderation_incident_entries`` and ages out there; the incident itself
    is a moderation record and is kept.
    """

    __tablename__ = "moderation_incidents"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    guild_id: Mapped[str] = mapped_column(String, nullable=False)
    subject_user_id: Mapped[str | None] = mapped_column(
        String, nullable=True, doc="Whose message or behaviour opened it"
    )
    channel_id: Mapped[str | None] = mapped_column(String, nullable=True)
    trigger_message_id: Mapped[str | None] = mapped_column(String, nullable=True)
    opened_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
    )
    active_until: Mapped[float] = mapped_column(
        Float, nullable=False, doc="Epoch seconds; related proposals join until then"
    )
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    report_channel_id: Mapped[str | None] = mapped_column(String, nullable=True)
    report_message_id: Mapped[str | None] = mapped_column(String, nullable=True)
    report_revision: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        doc="The incident revision the report last showed",
    )
    report_state: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="none",
        server_default="none",
        doc="none, posting, posted, unknown (a post may have landed) or failed",
    )
    report_lease_until: Mapped[float | None] = mapped_column(Float, nullable=True)
    report_ping_role_id: Mapped[str | None] = mapped_column(String, nullable=True)
    report_attachment_sent: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    report_pinged: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        doc="Whether report_ping_role_id was pinged, on the report or after it",
    )

    __table_args__ = (
        Index("ix_moderation_incidents_guild_subject", "guild_id", "subject_user_id"),
        Index("ix_moderation_incidents_opened_at", "opened_at"),
    )


class ModerationIncidentLink(Base):
    """A key that finds its incident: a message id, or an alias like a ring's.

    Unique per guild, so one message or alias belongs to one incident however
    many processes race to claim it.
    """

    __tablename__ = "moderation_incident_links"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    incident_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("moderation_incidents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    guild_id: Mapped[str] = mapped_column(String, nullable=False)
    link_key: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
    )

    __table_args__ = (
        UniqueConstraint("guild_id", "link_key", name="uq_moderation_incident_links_key"),
    )


class ModerationIncidentEntry(Base):
    """One line of an incident: a reason that fired, a note, or evidence.

    ``kind`` decides how long it is kept (``smarter_dev/web/retention.py``):

    * ``reason`` and ``note`` are the system's own words about what fired and
      what it did. Kept with the incident.
    * ``evidence`` and ``transcript`` hold what a member posted, saved before
      it was deleted. Deleted ``MODERATION_TRANSCRIPT_MAX`` (90 days) after
      they were written, like ``spam_ring_incidents``.
    * ``assessment`` is a model's retelling (the triage agent's assessment, a
      handler's report). Deleted after ``CONTENT_RETENTION_WINDOW`` (5 hours),
      like ``moderation_actions.ai_context_summary``.
    * ``deleted_summary`` is a model's one line on what a deleted message was
      (#378), written to be shown in the report. Kept with the incident; a
      deletion request removes it with the person's evidence.
    """

    __tablename__ = "moderation_incident_entries"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    incident_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("moderation_incidents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    guild_id: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    source: Mapped[str] = mapped_column(String(100), nullable=False)
    rule: Mapped[str | None] = mapped_column(Text, nullable=True)
    target_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    channel_id: Mapped[str | None] = mapped_column(String, nullable=True)
    message_id: Mapped[str | None] = mapped_column(String, nullable=True)
    fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
    )

    __table_args__ = (
        Index("ix_moderation_incident_entries_created_at", "created_at"),
        Index(
            "ix_moderation_incident_entries_fingerprint",
            "guild_id",
            "target_user_id",
            "fingerprint",
        ),
    )


class ModerationOperation(Base):
    """One effect the gateway asked Discord for, and what became of it.

    Written as an intent and claimed BEFORE the REST call, then settled:
    ``confirmed`` (a ``moderation_actions`` row says so), ``failed``
    (Discord refused), ``absent`` (a delete found the message already gone),
    ``skipped`` (never sent: protected, weaker than what the incident already
    did, overridden by a moderator) or ``unknown`` (the call may have landed;
    reconciliation reads Discord before anything is sent again).

    ``idempotency_key`` is unique per guild, so the same effect proposed twice
    is one operation however many detectors or processes propose it.
    """

    __tablename__ = "moderation_operations"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    incident_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("moderation_incidents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    guild_id: Mapped[str] = mapped_column(String, nullable=False)
    target_user_id: Mapped[str] = mapped_column(String, nullable=False)
    target_username: Mapped[str | None] = mapped_column(String, nullable=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    actor: Mapped[str] = mapped_column(String(100), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    channel_id: Mapped[str | None] = mapped_column(String, nullable=True)
    message_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    requested: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    claim_key: Mapped[str | None] = mapped_column(
        String(200), nullable=True, doc="A timeout's claim; a release ends it"
    )
    expires_at: Mapped[float | None] = mapped_column(
        Float, nullable=True, doc="A timeout's expiry as Discord stored it, epoch seconds"
    )
    released_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    lease_until: Mapped[float | None] = mapped_column(
        Float, nullable=True, doc="A claimed call past this is reconciled"
    )
    audit_entry_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        server_default=func.now(),
    )

    __table_args__ = (
        UniqueConstraint(
            "guild_id", "idempotency_key", name="uq_moderation_operations_key"
        ),
        Index(
            "ix_moderation_operations_target",
            "guild_id",
            "target_user_id",
            "kind",
            "state",
        ),
        Index("ix_moderation_operations_state", "state"),
    )


class ModerationOutbox(Base):
    """A delivery that follows a confirmed effect: a notice, a DM, an announcement.

    Committed in the same transaction as the effect it follows, so a crash
    cannot lose it; ``dedupe_key`` is unique per guild, so two detectors
    asking for the same notice or DM produce one. A delivery that may have
    gone out (``unknown``) is never sent again. The payload is cleared once a
    row is settled, and settled rows are deleted after ``OPERATIONAL_MAX``.
    """

    __tablename__ = "moderation_outbox"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    incident_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("moderation_incidents.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    guild_id: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(200), nullable=False)
    target_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # SQL NULL once settled, not a JSON null, so "has a payload" is a plain test.
    payload: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    lease_until: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
    )
    settled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        UniqueConstraint("guild_id", "dedupe_key", name="uq_moderation_outbox_key"),
        Index("ix_moderation_outbox_state", "state"),
        Index("ix_moderation_outbox_created_at", "created_at"),
    )


class ModerationMemberLock(Base):
    """A lease that serialises every gateway action on one member.

    The bot and the handler workers are separate processes; a row here is how
    they take turns. ``expires_at`` bounds a holder that died.
    """

    __tablename__ = "moderation_member_locks"

    guild_id: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    token: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[float] = mapped_column(Float, nullable=False)


class ModerationOwnership(Base):
    """Who moderates a guild: the legacy actors or the coordinator.

    Written only by ``scripts/moderation_cutover.py``. ``generation`` goes up
    on every switch and the coordinator checks it before every action, so a
    decision made under an older generation never acts. No row means
    ``legacy``. ``rules`` and ``legacy_state`` are the #240 cutover's record
    of the rules it handed over and the legacy switches it turned off; since
    #242 they are neither read nor written (what runs is the guild's
    moderation policy).
    """

    __tablename__ = "moderation_ownership"

    guild_id: Mapped[str] = mapped_column(String, primary_key=True)
    owner: Mapped[str] = mapped_column(String(20), nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rules: Mapped[list | None] = mapped_column(JSON, nullable=True)
    legacy_state: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    changed_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ModerationShadowDecision(Base):
    """What the moderation coordinator would have done, next to what was done.

    One row per judged message revision while the coordinator runs in shadow
    (``smarter_dev.bot.moderation_coordinator.shadow``). Ids, rule names,
    labels and decisions only: never the message text. ``legacy`` is filled in
    a couple of minutes later from the gateway's operations on the same
    message, and ``agreement`` compares the two. Rows go after
    ``SHADOW_MAX`` (30 days) and with their author's data on a deletion
    request: they are an experiment's record, not moderation history.
    """

    __tablename__ = "moderation_shadow_decisions"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    guild_id: Mapped[str] = mapped_column(String, nullable=False)
    channel_id: Mapped[str] = mapped_column(String, nullable=False)
    message_id: Mapped[str] = mapped_column(String, nullable=False)
    revision: Mapped[str] = mapped_column(String(80), nullable=False)
    is_edit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    author_id: Mapped[str] = mapped_column(String, nullable=False)
    message_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    policy: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    rules: Mapped[list | None] = mapped_column(JSON, nullable=True)
    labels: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    classifier: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    decision: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    strongest_action: Mapped[str | None] = mapped_column(String(20), nullable=True)
    target_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    staff_excluded: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    provisional: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Why the revision was not judged (a policy read failed); NULL when it was.
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    legacy: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    legacy_strongest_action: Mapped[str | None] = mapped_column(
        String(20), nullable=True
    )
    legacy_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    agreement: Mapped[str | None] = mapped_column(String(30), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "guild_id",
            "message_id",
            "revision",
            name="uq_moderation_shadow_decisions_revision",
        ),
        Index("ix_moderation_shadow_decisions_created_at", "created_at"),
        Index("ix_moderation_shadow_decisions_author_id", "author_id"),
        Index(
            "ix_moderation_shadow_decisions_unchecked",
            "legacy_checked_at",
            "created_at",
        ),
    )


class ModerationPolicy(Base):
    """A guild's moderation policy: the current revision (#241).

    ``document`` is what :func:`smarter_dev.shared.moderation_policy.validate`
    accepts. ``revision`` goes up by one on every save, and every revision is
    kept in ``moderation_policy_revisions``. The bot reads ``revision`` with
    every message (one primary-key read) and reloads when it moved, so a save
    reaches the next message without a restart. No row: the guild runs on the
    old config tables, as before the policy existed.
    """

    __tablename__ = "moderation_policies"

    guild_id: Mapped[str] = mapped_column(String, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    document: Mapped[dict] = mapped_column(JSON, nullable=False)
    updated_by: Mapped[str | None] = mapped_column(String(100), nullable=True)


class ModerationPolicyRevision(Base):
    """Every saved revision of a guild's policy, for its history.

    Settings, role and channel ids only: never a member's content. Kept as
    the record of who changed moderation and when.
    """

    __tablename__ = "moderation_policy_revisions"

    guild_id: Mapped[str] = mapped_column(String, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    document: Mapped[dict] = mapped_column(JSON, nullable=False)
    changed_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    #: ``import`` (from the old config tables), ``admin`` or ``api``.
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    #: The dotted paths this revision changed.
    changed_fields: Mapped[list | None] = mapped_column(JSON, nullable=True)


class ModerationPolicyLoad(Base):
    """Which policy revision one process has loaded for a guild, and since when.

    Upserted by the process when it loads a revision and on its heartbeat
    (``seen_at``); rows not seen for a day are pruned. The admin page shows
    them, so a process still on an old revision is visible.
    """

    __tablename__ = "moderation_policy_loads"

    process: Mapped[str] = mapped_column(String(200), primary_key=True)
    guild_id: Mapped[str] = mapped_column(String, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    loaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (Index("ix_moderation_policy_loads_seen_at", "seen_at"),)


class TrackedLinkCounter(Base):
    """Generic outbound-link click counter.

    Increments via /v2/api/track-click when a frontend `data-track-key` anchor is
    clicked (see themes/smarterdev/static/js/click-tracker.js). Keyed by a stable
    string so callers control the namespace (e.g. "vibe:course:fireship-...").
    """

    __tablename__ = "tracked_link_counters"

    key: Mapped[str] = mapped_column(
        String(200),
        primary_key=True,
    )
    url: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )
    count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default="0",
    )
    last_clicked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    def __repr__(self) -> str:
        return f"<TrackedLinkCounter(key='{self.key}', count={self.count})>"


# ─── /resources/* content ───────────────────────────────────────────────────


class ResourceDirectory(Base):
    """One of the five /resources/* directory pages."""

    __tablename__ = "resource_directories"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    slug: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    track_key_prefix: Mapped[str] = mapped_column(
        String(16), nullable=False, unique=True
    )
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False)

    categories: Mapped[list["ResourceCategory"]] = relationship(
        back_populates="directory",
        cascade="all, delete-orphan",
        order_by="ResourceCategory.sort_order",
    )
    spine_placements: Mapped[list["ResourceDirectorySpine"]] = relationship(
        back_populates="directory",
        cascade="all, delete-orphan",
        order_by="ResourceDirectorySpine.sort_order",
    )
    creators: Mapped[list["ResourceCreator"]] = relationship(
        back_populates="directory",
        cascade="all, delete-orphan",
        order_by="ResourceCreator.sort_order",
    )
    faqs: Mapped[list["ResourceFaq"]] = relationship(
        back_populates="directory",
        cascade="all, delete-orphan",
        order_by="ResourceFaq.sort_order",
    )

    def __repr__(self) -> str:
        return f"<ResourceDirectory(slug='{self.slug}')>"


class ResourceCategory(Base):
    """Section inside a directory ('Databases', 'Caching', etc.)."""

    __tablename__ = "resource_categories"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    directory_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("resource_directories.id", ondelete="CASCADE"),
        nullable=False,
    )
    slug: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    intro_html: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False)

    directory: Mapped[ResourceDirectory] = relationship(back_populates="categories")
    tools: Mapped[list["ResourceTool"]] = relationship(
        back_populates="category",
        cascade="all, delete-orphan",
        order_by="ResourceTool.sort_order",
    )

    __table_args__ = (
        UniqueConstraint("directory_id", "slug", name="uq_resource_categories_dir_slug"),
    )


class ResourceTool(Base):
    """A peer tool inside a category (Postgres, Terraform, ...)."""

    __tablename__ = "resource_tools"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    category_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("resource_categories.id", ondelete="CASCADE"),
        nullable=False,
    )
    slug: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    home_track_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    blurb: Mapped[str] = mapped_column(Text, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False)

    category: Mapped[ResourceCategory] = relationship(back_populates="tools")
    source_placements: Mapped[list["ResourceToolSource"]] = relationship(
        back_populates="tool",
        cascade="all, delete-orphan",
        order_by="ResourceToolSource.sort_order",
    )

    __table_args__ = (
        UniqueConstraint("category_id", "slug", name="uq_resource_tools_cat_slug"),
    )


class ResourceSource(Base):
    """A learning resource we link out to: tutorial, article, book, talk, course."""

    __tablename__ = "resource_sources"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    track_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    byline: Mapped[str] = mapped_column(String(256), nullable=False)
    blurb: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    learning_type: Mapped[str] = mapped_column(String(32), nullable=False)
    published_at: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    first_indexed_at: Mapped[date] = mapped_column(Date, nullable=False)
    jina_content: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    jina_fetched_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ResourceDirectorySpine(Base):
    """A source's placement in a directory's spine."""

    __tablename__ = "resource_directory_spine"

    directory_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("resource_directories.id", ondelete="CASCADE"),
        primary_key=True,
    )
    source_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("resource_sources.id", ondelete="CASCADE"),
        primary_key=True,
    )
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False)

    directory: Mapped[ResourceDirectory] = relationship(back_populates="spine_placements")
    source: Mapped[ResourceSource] = relationship()


class ResourceToolSource(Base):
    """A source's placement under one or more specific tools."""

    __tablename__ = "resource_tool_sources"

    tool_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("resource_tools.id", ondelete="CASCADE"),
        primary_key=True,
    )
    source_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("resource_sources.id", ondelete="CASCADE"),
        primary_key=True,
    )
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False)

    tool: Mapped[ResourceTool] = relationship(back_populates="source_placements")
    source: Mapped[ResourceSource] = relationship()


class ResourceCreator(Base):
    """A 'Creators to follow' entry, scoped per directory."""

    __tablename__ = "resource_creators"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    directory_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("resource_directories.id", ondelete="CASCADE"),
        nullable=False,
    )
    slug: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    handle: Mapped[str] = mapped_column(String(64), nullable=False)
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    track_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    blurb: Mapped[str] = mapped_column(Text, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False)

    directory: Mapped[ResourceDirectory] = relationship(back_populates="creators")

    __table_args__ = (
        UniqueConstraint("directory_id", "slug", name="uq_resource_creators_dir_slug"),
    )


class ResourceFaq(Base):
    """Per-directory FAQ entry."""

    __tablename__ = "resource_faqs"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    directory_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("resource_directories.id", ondelete="CASCADE"),
        nullable=False,
    )
    question: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[str] = mapped_column(Text, nullable=False)
    source_label: Mapped[str] = mapped_column(String(256), nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    source_track_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False)

    directory: Mapped[ResourceDirectory] = relationship(back_populates="faqs")


# ---------------------------------------------------------------------------
# Agent conversations — persisted Q&A sessions for the /resources agent (and
# future agent_types). Schema is agent-type-agnostic; the rendering template
# branches on AgentConversation.agent_type.
# ---------------------------------------------------------------------------


class AgentConversation(Base):
    """A persisted conversation between a user and a Skrift agent."""

    __tablename__ = "agent_conversations"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    agent_type: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # FK to skrift.users(id); declared manually in the migration since the
    # Skrift User model lives on a separate Base metadata.
    owner_user_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=False
    )
    meta: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    messages: Mapped[list[AgentMessage]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="AgentMessage.sequence",
    )

    __table_args__ = (
        Index("ix_agent_conversations_owner_created", "owner_user_id", "created_at"),
    )


class AgentMessage(Base):
    """One turn (user or assistant) within an AgentConversation."""

    __tablename__ = "agent_messages"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    conversation_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("agent_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    citations: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    usage: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)

    conversation: Mapped[AgentConversation] = relationship(back_populates="messages")

    __table_args__ = (
        UniqueConstraint("conversation_id", "sequence", name="uq_agent_messages_conv_seq"),
    )


# ---------------------------------------------------------------------------
# Smarter Dev web Chat. These tables are deliberately separate from the
# shareable Resources conversations above and from Discord's retention-bound
# chat tables below. Mode/intelligence are immutable by application and DB
# migration trigger; all content cascades with the Skrift owner account.
# ---------------------------------------------------------------------------


class SelectedModelKey(TypeDecorator):
    """A catalog key somebody selected, read back as its successor if retired.

    Only the server-wide chat settings use it — never a web conversation's
    picked model (retirements do not migrate chats; see ``RETIRED_SUCCESSORS``),
    never a channel pin, never history. Reading through
    :func:`successor_key` lets a deploy retire a model without rewriting these
    columns while pods on the previous build still read them; the ORM loads the
    successor as the committed value, so a read alone never writes it back.
    """

    impl = String(100)
    cache_ok = True

    def process_result_value(self, value, dialect):
        return successor_key(value) if value is not None else None


class ChatSettings(Base):
    __tablename__ = "chat_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    default_model_key: Mapped[str] = mapped_column(SelectedModelKey(), nullable=False)
    default_reasoning: Mapped[str | None] = mapped_column(String(16), nullable=True)
    default_intelligence_mode: Mapped[str] = mapped_column(String(40), nullable=False)
    summarizer_model_key: Mapped[str] = mapped_column(SelectedModelKey(), nullable=False)
    summarizer_fallback_model_key: Mapped[str | None] = mapped_column(
        SelectedModelKey(), nullable=True
    )
    compaction_model_key: Mapped[str] = mapped_column(SelectedModelKey(), nullable=False)
    compaction_fallback_model_key: Mapped[str | None] = mapped_column(
        SelectedModelKey(), nullable=True
    )
    # The model that decides, after a long silence in a Quick chat, whether the
    # returning message is a new subject. An administrator setting like the
    # summarizer and the compaction model: the person chatting never sees it.
    thread_evaluator_model_key: Mapped[str] = mapped_column(
        SelectedModelKey(),
        nullable=False,
        default="claude-haiku-5-5",
        server_default=text("'claude-haiku-5-5'"),
    )
    thread_evaluator_fallback_model_key: Mapped[str | None] = mapped_column(
        SelectedModelKey(), nullable=True
    )
    # How long a Quick chat must sit idle before the evaluator is worth running.
    # A setting rather than a constant because it will want tuning against real
    # behaviour.
    thread_idle_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=15, server_default=text("15")
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by_user_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=True
    )

    __table_args__ = (
        CheckConstraint("id = 1", name="chat_settings_singleton"),
        CheckConstraint(
            "thread_idle_minutes > 0", name="chat_settings_thread_idle_minutes"
        ),
    )


class ChatCatalogModel(Base):
    __tablename__ = "chat_catalog_models"

    model_key: Mapped[str] = mapped_column(String(100), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    cost_tier: Mapped[str] = mapped_column(String(16), nullable=False, default="medium")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (
        CheckConstraint(
            "cost_tier IN ('low','medium','high','ultra')",
            name="chat_catalog_cost_tier",
        ),
    )


class ChatSpendLimit(Base):
    __tablename__ = "chat_spend_limits"

    tier: Mapped[str] = mapped_column(String(16), primary_key=True)
    four_hour_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    daily_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    weekly_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)

    __table_args__ = (
        CheckConstraint("tier IN ('hacker','r','rw','rwx')", name="chat_spend_tier"),
        CheckConstraint(
            "four_hour_usd >= 0 AND daily_usd >= 0 AND weekly_usd >= 0",
            name="chat_spend_nonnegative",
        ),
    )


class WebChatConversation(Base):
    __tablename__ = "web_chat_conversations"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    owner_user_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=False
    )
    intelligence_mode: Mapped[str] = mapped_column(String(40), nullable=False)
    # A different axis from intelligence_mode, which sits directly above it.
    # intelligence_mode is how hard the agent works; chat_mode is which surface
    # the conversation lives on — 'standard' is the classic one-conversation-per-
    # topic rail, 'quick' is the single perpetual Quick chat cut into threads.
    chat_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="standard", server_default=text("'standard'")
    )
    # Stored and read back exactly as picked. A retired key stays here, and the
    # chat page asks the owner to choose an available model; nothing maps it to
    # a successor (``RETIRED_SUCCESSORS``).
    selected_model_key: Mapped[str] = mapped_column(String(100), nullable=False)
    reasoning_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    # A title nobody chose is fair game to overwrite: the first message's opening
    # words stand in until the agent names the conversation. Once the agent or
    # the owner has named it, nothing rewrites it behind their back.
    title_is_custom: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="idle")
    next_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    current_context_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    context_state: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    context_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (
        CheckConstraint(
            "intelligence_mode IN ('maximize_efficiency','efficient','intelligence','maximize_intelligence','ultra_intelligence')",
            name="web_chat_intelligence_mode",
        ),
        CheckConstraint(
            "chat_mode IN ('standard','quick')", name="web_chat_chat_mode"
        ),
        Index("ix_web_chat_conversations_owner_updated", "owner_user_id", "updated_at"),
        # A person has exactly one live Quick chat, so the get-or-create that
        # opens it is safe to run twice — a double-click loses the race at the
        # database rather than producing two perpetual chats.
        Index(
            "uq_web_chat_one_live_quick",
            "owner_user_id",
            unique=True,
            postgresql_where=text("chat_mode = 'quick' AND archived_at IS NULL"),
            sqlite_where=text("chat_mode = 'quick' AND archived_at IS NULL"),
        ),
    )


class WebChatThread(Base):
    """One subject inside a Quick chat: where the agent's context restarts.

    A Quick chat is never split into separate conversations — the messages stay
    in one scroll — so a thread is a boundary drawn through that scroll rather
    than a container. Membership is derived: a message belongs to the newest
    thread whose ``start_sequence`` it is at or past. Nothing here points at
    messages and no message points back, which is what keeps regeneration and
    version groups untouched by threading.

    There is deliberately no ``current_thread_id`` on the conversation. The
    current thread is the one with the highest ``start_sequence``, a fact that
    cannot drift out of sync with the rows it describes.
    """

    __tablename__ = "web_chat_threads"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    conversation_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("web_chat_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    start_sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    origin: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "conversation_id", "sequence", name="uq_web_chat_thread_sequence"
        ),
        # Load-bearing for idempotence: a worker that retries a turn it already
        # partly processed tries to open the same boundary twice, and this is
        # what makes the second attempt a no-op instead of a duplicate divider.
        UniqueConstraint(
            "conversation_id", "start_sequence", name="uq_web_chat_thread_start"
        ),
        CheckConstraint(
            "origin IN ('initial','agent','evaluator')", name="web_chat_thread_origin"
        ),
        Index(
            "ix_web_chat_threads_conversation_start",
            "conversation_id",
            "start_sequence",
        ),
    )


class ChatSpendWindow(Base):
    __tablename__ = "chat_spend_windows"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(PostgresUUID(as_uuid=True), nullable=False)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    overage_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 8), nullable=False, default=Decimal("0")
    )

    __table_args__ = (
        CheckConstraint("ends_at > starts_at", name="chat_spend_window_bounds"),
        Index("ix_chat_spend_windows_user_starts", "user_id", "starts_at"),
    )


class WebChatTurn(Base):
    __tablename__ = "web_chat_turns"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    conversation_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("web_chat_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    submission_key: Mapped[str] = mapped_column(String(128), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="message")
    regenerates_turn_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("web_chat_turns.id", ondelete="SET NULL"),
        nullable=True,
    )
    response_version_group: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=False, default=uuid4
    )
    response_sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    model_key: Mapped[str] = mapped_column(String(100), nullable=False)
    reasoning_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="submitted")
    stop_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cutoff_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    final_response_used: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    tool_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    searches: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    subagent_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    four_hour_window_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("chat_spend_windows.id", ondelete="SET NULL"),
        nullable=True,
    )
    worker_lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    worker_lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (
        UniqueConstraint(
            "conversation_id", "sequence", name="uq_web_chat_turn_sequence"
        ),
        UniqueConstraint(
            "conversation_id", "submission_key", name="uq_web_chat_turn_submission"
        ),
        Index(
            "uq_web_chat_turn_one_active",
            "conversation_id",
            unique=True,
            postgresql_where=text(
                "status IN ('submitted','queued','running','stopping')"
            ),
            sqlite_where=text("status IN ('submitted','queued','running','stopping')"),
        ),
    )


class WebChatMessage(Base):
    __tablename__ = "web_chat_messages"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    conversation_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("web_chat_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    turn_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("web_chat_turns.id", ondelete="CASCADE"),
        nullable=False,
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    model_message: Mapped[list | None] = mapped_column(JSON, nullable=True)
    tool_call_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    tool_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    version_group: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=False, default=uuid4
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    stopped: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    __table_args__ = (
        UniqueConstraint(
            "version_group", "version_number", name="uq_web_chat_message_version"
        ),
        Index(
            "ix_web_chat_messages_conversation_sequence",
            "conversation_id",
            "sequence",
        ),
        Index(
            "uq_web_chat_message_active_version",
            "version_group",
            unique=True,
            postgresql_where=text("is_active"),
            sqlite_where=text("is_active = 1"),
        ),
    )


class WebChatModelChange(Base):
    __tablename__ = "web_chat_model_changes"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    conversation_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("web_chat_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_user_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=False
    )
    from_model_key: Mapped[str] = mapped_column(String(100), nullable=False)
    to_model_key: Mapped[str] = mapped_column(String(100), nullable=False)
    warning: Mapped[str] = mapped_column(Text, nullable=False)
    confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class WebChatAttachment(Base):
    __tablename__ = "web_chat_attachments"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    conversation_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("web_chat_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_user_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=False
    )
    turn_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("web_chat_turns.id", ondelete="CASCADE"),
        nullable=True,
    )
    storage_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    original_name: Mapped[str] = mapped_column(String(255), nullable=False)
    media_type: Mapped[str] = mapped_column(String(120), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    extracted_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    summarization_instruction: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="ready")


class WebChatDocument(Base):
    __tablename__ = "web_chat_documents"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    conversation_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("web_chat_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    turn_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("web_chat_turns.id", ondelete="CASCADE"),
        nullable=False,
    )
    assistant_message_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("web_chat_messages.id", ondelete="CASCADE"),
        nullable=False,
    )
    tool_call_id: Mapped[str] = mapped_column(String(200), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    # The body arrives one provider delta at a time, so a row exists — and is
    # visible to the reader — long before it holds a whole document. status is
    # what separates "being written" from "safe to read, cite, or download":
    # streaming, complete, truncated (hit the output ceiling), stopped, failed.
    markdown_content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="streaming", server_default="complete"
    )

    __table_args__ = (
        UniqueConstraint(
            "turn_id", "tool_call_id", name="uq_web_chat_document_tool_call"
        ),
        Index(
            "ix_web_chat_documents_conversation_created",
            "conversation_id",
            "created_at",
        ),
    )


class WebChatCompaction(Base):
    __tablename__ = "web_chat_compactions"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    conversation_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("web_chat_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    through_sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    original_messages: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    compacted_messages: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    version_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    model_key: Mapped[str] = mapped_column(String(100), nullable=False)
    reasoning_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="complete")
    context_revision: Mapped[int] = mapped_column(Integer, nullable=False)


class WebChatSubagent(Base):
    __tablename__ = "web_chat_subagents"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    root_turn_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("web_chat_turns.id", ondelete="CASCADE"),
        nullable=False,
    )
    parent_subagent_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("web_chat_subagents.id", ondelete="SET NULL"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    task: Mapped[str] = mapped_column(Text, nullable=False)
    lineage: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    spawn_ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="queued")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reasoning_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    job_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 8), nullable=False, default=Decimal("0")
    )
    cancel_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    queued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    lease_fence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        UniqueConstraint("root_turn_id", "name", name="uq_web_chat_subagent_name"),
    )


class ChatSpendReservation(Base):
    __tablename__ = "chat_spend_reservations"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    operation_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    operation_type: Mapped[str] = mapped_column(String(40), nullable=False)
    user_id: Mapped[UUID] = mapped_column(PostgresUUID(as_uuid=True), nullable=False)
    conversation_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=True
    )
    root_turn_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=True
    )
    window_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("chat_spend_windows.id", ondelete="CASCADE"),
        nullable=False,
    )
    intelligence_mode: Mapped[str] = mapped_column(String(40), nullable=False)
    reserved_usd: Mapped[Decimal] = mapped_column(Numeric(14, 8), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class UsageCostRow(Base):
    __tablename__ = "usage_cost_rows"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    operation_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    product_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    operation_type: Mapped[str] = mapped_column(String(40), nullable=False)
    user_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=True
    )
    discord_user_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    conversation_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=True
    )
    root_turn_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=True
    )
    subagent_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=True
    )
    provider_key: Mapped[str] = mapped_column(String(40), nullable=False)
    catalog_model_key: Mapped[str] = mapped_column(String(100), nullable=False)
    model_id: Mapped[str] = mapped_column(String(200), nullable=False)
    reasoning_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    intelligence_mode: Mapped[str | None] = mapped_column(String(40), nullable=True)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 8), nullable=False, default=Decimal("0")
    )
    overage_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 8), nullable=False, default=Decimal("0")
    )
    four_hour_window_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("chat_spend_windows.id", ondelete="SET NULL"),
        nullable=True,
    )
    metered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    details: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    __table_args__ = (
        CheckConstraint(
            "product_mode IN ('resources','chat','discord','search')",
            name="usage_product_mode",
        ),
        CheckConstraint(
            "input_tokens >= 0 AND output_tokens >= 0 AND cache_read_tokens >= 0 AND cache_write_tokens >= 0",
            name="usage_tokens_nonnegative",
        ),
        Index("ix_usage_cost_rows_product_metered", "product_mode", "metered_at"),
        Index("ix_usage_cost_rows_user_metered", "user_id", "metered_at"),
    )


class WebChatRuntimeEvent(Base):
    __tablename__ = "web_chat_runtime_events"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    conversation_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("web_chat_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    turn_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("web_chat_turns.id", ondelete="CASCADE"),
        nullable=False,
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    __table_args__ = (
        UniqueConstraint(
            "turn_id", "sequence", name="uq_web_chat_runtime_event_sequence"
        ),
    )


class WorkDispatch(Base):
    """Transactional outbox entry for every durable worker handoff."""

    __tablename__ = "work_dispatches"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    job_type: Mapped[str] = mapped_column(String(80), nullable=False)
    aggregate_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=False
    )
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    queue: Mapped[str] = mapped_column(String(40), nullable=False, default="agents")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    worker_job_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    dispatched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("job_type", "aggregate_id", name="uq_work_dispatch_aggregate"),
        Index("ix_work_dispatch_pending", "status", "next_attempt_at"),
    )


class ResourceAgentRun(Base):
    __tablename__ = "resource_agent_runs"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    conversation_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("agent_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_user_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=False
    )
    user_sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    submission_key: Mapped[str] = mapped_column(String(128), nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="submitted")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    worker_lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    worker_lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        UniqueConstraint(
            "conversation_id", "user_sequence", name="uq_resource_agent_run_turn"
        ),
        UniqueConstraint(
            "owner_user_id", "submission_key", name="uq_resource_agent_run_submission"
        ),
    )


class AccountDeletionRequest(Base):
    __tablename__ = "account_deletion_requests"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=False, unique=True
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    subscription_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


# ---------------------------------------------------------------------------
# Discord chat agent — engagement / turn / compaction tables for the
# operator dashboard. One engagement = one ChannelEngine lifecycle; one
# turn = one agent fire (SendResponse OR NoResponse).
# ---------------------------------------------------------------------------


class ChatAgentEngagement(Base):
    """One row per Discord chat-agent engine lifecycle in a channel."""

    __tablename__ = "chat_agent_engagements"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )

    # Discord context
    guild_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    channel_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    guild_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    channel_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)

    # Activation trigger snapshot
    activation_user_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    activation_username: Mapped[str] = mapped_column(String(100), nullable=False)
    activation_message_id: Mapped[str] = mapped_column(String, nullable=False)

    # Lifecycle
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
    )
    ended_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    deactivation_reason: Mapped[Optional[str]] = mapped_column(
        String(40),
        nullable=True,
        doc=(
            "no_response_quota / inactivity / continue_watching_false / "
            "stop_phrase / max_runtime / shutdown / crash"
        ),
    )

    # Denormalised latest values for the list view
    last_topic: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Aggregate tokens across all turns
    total_chat_tokens_input: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_chat_tokens_output: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_compaction_tokens_input: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_compaction_tokens_output: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_voice_tokens_input: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_voice_tokens_output: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Aggregate USD cost — broken out by bucket so operators can see
    # which model is driving spend. ``total_cost_usd`` is the convenience
    # sum of the three.
    total_chat_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6), nullable=False, default=Decimal("0")
    )
    total_voice_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6), nullable=False, default=Decimal("0")
    )
    total_compaction_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6), nullable=False, default=Decimal("0")
    )
    total_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6), nullable=False, default=Decimal("0")
    )

    content_purged_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
        doc=(
            "When the denormalised topic/notes on this row were scrubbed by "
            "the retention sweep. Token and cost aggregates survive."
        ),
    )

    turns: Mapped[list["ChatAgentTurn"]] = relationship(
        back_populates="engagement",
        cascade="all, delete-orphan",
        order_by="ChatAgentTurn.started_at",
    )

    __table_args__ = (
        Index(
            "ix_chat_agent_engagements_guild_started", "guild_id", "started_at"
        ),
        Index(
            "ix_chat_agent_engagements_channel_started",
            "channel_id",
            "started_at",
        ),
        Index(
            "ix_chat_agent_engagements_user_started",
            "activation_user_id",
            "started_at",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<ChatAgentEngagement(id='{self.id}', channel='{self.channel_name}', "
            f"started_at='{self.started_at}', reason='{self.deactivation_reason}')>"
        )


class ChatAgentError(Base):
    """One failed Discord chat-agent run, retained for admin diagnostics."""

    __tablename__ = "chat_agent_errors"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    engagement_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("chat_agent_engagements.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    request_id: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    guild_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    channel_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    model_name: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    reasoning_level: Mapped[str | None] = mapped_column(String(16), nullable=True)

    error_type: Mapped[str] = mapped_column(String(255), nullable=False)
    error_message: Mapped[str] = mapped_column(Text, nullable=False)
    traceback: Mapped[str] = mapped_column(Text, nullable=False)
    provider_status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provider_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_context: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
    )
    content_purged_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
        doc=(
            "When ``provider_body`` was scrubbed by the retention sweep — a "
            "provider error body can echo the prompt, and the prompt carries "
            "message content. The error type/traceback are kept."
        ),
    )

    __table_args__ = (
        Index("ix_chat_agent_errors_guild_occurred", "guild_id", "occurred_at"),
        Index("ix_chat_agent_errors_model_occurred", "model_name", "occurred_at"),
    )

    def __repr__(self) -> str:
        return (
            f"<ChatAgentError(id='{self.id}', type='{self.error_type}', "
            f"model='{self.model_name}')>"
        )


class ChatAgentTurn(Base):
    """One row per chat-agent fire (SendResponse OR NoResponse)."""

    __tablename__ = "chat_agent_turns"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    engagement_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("chat_agent_engagements.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    request_id: Mapped[str] = mapped_column(String(16), nullable=False)
    turn_kind: Mapped[str] = mapped_column(
        String(16), nullable=False, doc="initial or followup"
    )
    output_kind: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        doc="send_response or no_response",
    )

    # Snapshots of what the agent saw and produced
    triggering_messages: Mapped[list] = mapped_column(
        JSON,
        nullable=False,
        doc=(
            "List of `Message` dicts: activation_message on initial, "
            "new_messages on followup."
        ),
    )
    agent_output: Mapped[dict] = mapped_column(
        JSON,
        nullable=False,
        doc=(
            "Full SendResponse or NoResponse model_dump — includes message, "
            "voice_summary, voice_instruction, topic, notes, reply_to_message_id, "
            "continue_watching, kind."
        ),
    )
    model_messages_delta: Mapped[Optional[list]] = mapped_column(
        JSON,
        nullable=True,
        doc=(
            "Pydantic AI messages added during this turn "
            "(result.new_messages() JSON-serialised). Used to render tool "
            "calls/returns inline in the timeline."
        ),
    )

    # Timing
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
    )
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Token / cost bucket: chat
    chat_tokens_input: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    chat_tokens_output: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    chat_model_name: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    # ReasoningLevel wire value (e.g. "high") in effect for the chat model call,
    # or NULL when the model has no reasoning knob / an ad-hoc model was used.
    chat_reasoning_level: Mapped[str | None] = mapped_column(
        String(16), nullable=True, default=None
    )
    # Prompt-cache split for the chat model call. A SUBSET of chat_tokens_input
    # (provider-reporting convention). NULL on historical rows written before
    # the split was captured — the split for those is unknowable.
    chat_cache_read_tokens: Mapped[int | None] = mapped_column(
        Integer, nullable=True, default=None
    )
    chat_cache_write_tokens: Mapped[int | None] = mapped_column(
        Integer, nullable=True, default=None
    )
    chat_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6), nullable=False, default=Decimal("0")
    )

    # Token / cost bucket: voice (zero unless voice_summary was sent)
    voice_tokens_input: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    voice_tokens_output: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    voice_model_name: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    voice_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6), nullable=False, default=Decimal("0")
    )
    voice_sent_ok: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    voice_send_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    content_purged_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
        doc=(
            "When the triggering messages, agent output and model-message "
            "delta on this row were scrubbed by the retention sweep. Token, "
            "cost, timing and model fields survive."
        ),
    )

    engagement: Mapped[ChatAgentEngagement] = relationship(back_populates="turns")
    compaction_events: Mapped[list["ChatAgentCompactionEvent"]] = relationship(
        back_populates="turn",
        cascade="all, delete-orphan",
        order_by="ChatAgentCompactionEvent.id",
    )

    def __repr__(self) -> str:
        return (
            f"<ChatAgentTurn(id='{self.id}', kind='{self.turn_kind}', "
            f"output='{self.output_kind}', tokens_in={self.chat_tokens_input})>"
        )


class ChatAgentCompactionEvent(Base):
    """One row per part that the history compactor summarised, during a turn."""

    __tablename__ = "chat_agent_compaction_events"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    turn_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("chat_agent_turns.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    event_kind: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        doc="user_prompt / assistant_text / tool_call_args / tool_return",
    )
    tool_name: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)

    # Full content — no truncation. Operator wants to review the
    # summariser's quality and can't do that with a snippet.
    original_content: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    original_chars: Mapped[int] = mapped_column(Integer, nullable=False)
    summary_chars: Mapped[int] = mapped_column(Integer, nullable=False)
    chars_saved: Mapped[int] = mapped_column(Integer, nullable=False)

    summarizer_tokens_input: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    summarizer_tokens_output: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    summarizer_model_name: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    # ReasoningLevel wire value in effect for the summarizer call (the summarizer
    # runs at a fixed level), or NULL when it has no reasoning knob configured.
    summarizer_reasoning_level: Mapped[str | None] = mapped_column(
        String(16), nullable=True, default=None
    )
    # Prompt-cache split for the summarizer call. A SUBSET of
    # summarizer_tokens_input (provider-reporting convention). NULL on
    # historical rows written before the split was captured.
    summarizer_cache_read_tokens: Mapped[int | None] = mapped_column(
        Integer, nullable=True, default=None
    )
    summarizer_cache_write_tokens: Mapped[int | None] = mapped_column(
        Integer, nullable=True, default=None
    )
    summarizer_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6), nullable=False, default=Decimal("0")
    )
    content_purged_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
        doc=(
            "When the original content and its summary were scrubbed by the "
            "retention sweep. The char counts and summariser cost survive, so "
            "the compaction-ratio dashboards keep working."
        ),
    )

    turn: Mapped[ChatAgentTurn] = relationship(back_populates="compaction_events")

    def __repr__(self) -> str:
        return (
            f"<ChatAgentCompactionEvent(kind='{self.event_kind}', "
            f"{self.original_chars}c->{self.summary_chars}c)>"
        )


class ChatAgentGuildMemory(Base):
    """What the chat agent remembers about one guild, long-term.

    Exactly one row per guild holding four durable blocks, all loaded whole at
    every chat activation and edited only by the nightly dream session:

    - ``content`` — the memory: a markdown document of at most
      :data:`MAX_MEMORY_BLOB_CHARS` characters about the people here, the
      running jokes, the opinions it has formed.
    - ``behavior`` — at most :data:`MAX_BEHAVIOR_CHARS` characters of learned
      instructions for how to act in this guild.
    - ``personality`` — at most :data:`MAX_PERSONALITY_CHARS` characters about
      itself and how it wants others to feel about it.
    - ``facts`` — at most :data:`MAX_FACTS_CHARS` characters of durable facts
      about the bot, its setup and the server, and what the owner or an admin
      decided.

    The public ``/chat-agent`` page (#103) shows the three blocks with every
    person masked (#104), only for the guild whose ``public_page_enabled`` is
    on.

    This is authored prose, not captured message content, so it is exempt from
    the retention sweep (see :mod:`smarter_dev.web.retention`).
    """

    __tablename__ = "chat_agent_guild_memory"
    __table_args__ = (
        UniqueConstraint("guild_id", name="uq_chat_agent_guild_memory_guild_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    guild_id: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[str] = mapped_column(
        String(MAX_MEMORY_BLOB_CHARS),
        nullable=False,
        default="",
        doc="The markdown blob, verbatim as the last dream wrote it.",
    )
    behavior: Mapped[str] = mapped_column(
        String(MAX_BEHAVIOR_CHARS),
        nullable=False,
        default="",
        server_default="",
        doc="Learned instructions for how to act here; kept unless the dream revises them.",
    )
    personality: Mapped[str] = mapped_column(
        String(MAX_PERSONALITY_CHARS),
        nullable=False,
        default="",
        server_default="",
        doc="Who the agent is and how it wants to be felt about; changed sparingly.",
    )
    facts: Mapped[str] = mapped_column(
        String(MAX_FACTS_CHARS),
        nullable=False,
        default="",
        server_default="",
        doc="Durable facts about the bot, its setup and the server; never aged out.",
    )
    revision: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        doc="Bumped by every successful dream; the upsert increments atomically.",
    )
    last_dream_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        doc=(
            "When a dream last ran for this guild: stamped by a night that wrote "
            "a revision, a quiet night that changed nothing, and a night with "
            "nothing the model may read, so a repeat visit the same night is "
            "a no-op."
        ),
    )
    notes_consumed: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        doc="How many mid-term notes the last dream folded in.",
    )
    model_name: Mapped[str | None] = mapped_column(
        String(100), nullable=True, doc="Model that wrote the current blob."
    )
    memory_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
        doc=(
            "Per-guild pause switch. Setting it false keeps every stored "
            "block, note and revision as it is: dreams skip the guild and "
            "activations load nothing. It is not a reset; nothing blanks "
            "or deletes the memory."
        ),
    )
    public_page_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        doc=(
            "Whether /chat-agent shows this guild's blocks. Off by default; at "
            "most one guild has it on, and the page 404s while none does."
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<ChatAgentGuildMemory(guild_id='{self.guild_id}', "
            f"revision={self.revision}, chars={len(self.content or '')})>"
        )


class ChatAgentMemoryNote(Base):
    """One thing the chat agent chose to keep during a conversation.

    Written by the ``remember`` tool, read back into the same day's
    activations, and consumed by that night's dream — which deletes the notes
    it folded into the blob. Nothing here is meant to outlive a day, so the
    retention sweep leaves it alone: the dream is the deleter. The one
    exception is a guild the proactive agent does not run, which no dream
    visits; the sweep deletes its notes after two days
    (``delete_unowned_memory_notes``).

    ``engagement_id`` is a soft link with no foreign key on purpose. A note
    outliving the engagement that produced it is normal and fine, and a memory
    must never be cascade-deleted by engagement housekeeping.
    """

    __tablename__ = "chat_agent_memory_notes"
    __table_args__ = (
        Index("ix_chat_agent_memory_notes_guild_created", "guild_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    guild_id: Mapped[str] = mapped_column(String(20), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(20), nullable=False)
    channel_name: Mapped[str | None] = mapped_column(
        String(120),
        nullable=True,
        doc=(
            "Denormalised at write time so the dream session can render "
            "'#dev-help' without ever talking to Discord."
        ),
    )
    content: Mapped[str] = mapped_column(
        String(MAX_MEMORY_NOTE_CHARS),
        nullable=False,
        doc="The note in the agent's own first person, one thought per row.",
    )
    engagement_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True),
        nullable=True,
        doc="Soft link to the engagement the note came from. Deliberately no FK.",
    )

    def __repr__(self) -> str:
        return (
            f"<ChatAgentMemoryNote(guild_id='{self.guild_id}', "
            f"channel='{self.channel_name}')>"
        )


class ChatAgentMemoryRevision(Base):
    """A past night's dream output for one guild.

    Kept so a blob that went wrong can be read back and diagnosed — pruned to
    :data:`MEMORY_REVISIONS_KEPT` rows per guild. It lives in its own table so
    the hot per-activation blob read never drags cold history along with it.
    """

    __tablename__ = "chat_agent_memory_revisions"
    __table_args__ = (
        Index(
            "ix_chat_agent_memory_revisions_guild_revision",
            "guild_id",
            "revision",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    guild_id: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[str] = mapped_column(
        String(MAX_MEMORY_BLOB_CHARS), nullable=False
    )
    behavior: Mapped[str] = mapped_column(
        String(MAX_BEHAVIOR_CHARS), nullable=False, default="", server_default=""
    )
    personality: Mapped[str] = mapped_column(
        String(MAX_PERSONALITY_CHARS), nullable=False, default="", server_default=""
    )
    facts: Mapped[str] = mapped_column(
        String(MAX_FACTS_CHARS), nullable=False, default="", server_default=""
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    notes_consumed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    model_name: Mapped[str | None] = mapped_column(String(100), nullable=True)

    def __repr__(self) -> str:
        return (
            f"<ChatAgentMemoryRevision(guild_id='{self.guild_id}', "
            f"revision={self.revision})>"
        )


# ---------------------------------------------------------------------------
# Blog metadata — sidecar tables for Skrift's page-type=blog.
#
# Skrift's Page model lives on its own metadata, so we can't add columns to it
# from this Base. Instead we keep blog-specific fields (agent-author flag,
# reviewer, tags) on adjacent project-owned tables and join in the view layer.
# ---------------------------------------------------------------------------


class AuthorProfile(Base):
    """Per-user blog publishing profile (extension of Skrift's User)."""

    __tablename__ = "author_profiles"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    # FK to skrift.users(id); declared raw in the migration.
    user_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=False, unique=True
    )
    is_agent: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )


class BlogPostMeta(Base):
    """Blog-specific sidecar fields for a Skrift page with type='blog'."""

    __tablename__ = "blog_post_meta"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    # FK to skrift.pages(id); declared raw in the migration.
    page_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=False, unique=True
    )
    # FK to skrift.users(id); declared raw in the migration.
    reviewed_by_user_id: Mapped[Optional[UUID]] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=True
    )


class Tag(Base):
    """A taxonomy tag, shared across blog posts (and reusable later)."""

    __tablename__ = "tags"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    slug: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)


class BlogPostTag(Base):
    """Many-to-many join between blog posts (pages) and tags."""

    __tablename__ = "blog_post_tags"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    # FK to skrift.pages(id); declared raw in the migration.
    page_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=False
    )
    tag_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("tags.id", ondelete="CASCADE"),
        nullable=False,
    )

    __table_args__ = (
        UniqueConstraint(
            "page_id", "tag_id", name="uq_blog_post_tags_page_tag"
        ),
        Index("ix_blog_post_tags_page_id", "page_id"),
    )


# ---------------------------------------------------------------------------
# Authoring pipeline — admin-triggered multi-stage agent run that produces a
# blog post. The actual audit log is owned by Skrift's per-agent event log
# (stream `agents:run:{session_id}`); this row just carries the bookkeeping.
# ---------------------------------------------------------------------------


class AuthoringPipelineRun(Base):
    """One admin-triggered execution of the 4-stage blogging pipeline."""

    __tablename__ = "authoring_pipeline_runs"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )

    # queued -> running -> completed | failed
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="queued"
    )

    # FK to skrift.users(id); declared raw in the migration.
    kicked_off_by_user_id: Mapped[Optional[UUID]] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=True
    )

    # Root Skrift Agent session for the lineage tree; each stage's session
    # is a child of this. Stored on the run row so the admin can replay /
    # subscribe via Skrift's event_log without a join.
    root_session_id: Mapped[Optional[UUID]] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=True
    )

    # Per-stage session ids populated as each stage completes:
    # {"review": "<uuid>", "scout": "<uuid>", ...}
    stage_session_ids: Mapped[dict] = mapped_column(
        JSON, nullable=False, default=dict, server_default="{}"
    )

    # FK to skrift.pages(id); declared raw in the migration. Set by the
    # Synthesis stage once the post lands.
    result_page_id: Mapped[Optional[UUID]] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=True
    )

    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        Index(
            "ix_authoring_pipeline_runs_status_created",
            "status",
            "created_at",
        ),
    )


# ---------------------------------------------------------------------------
# Agentic handler system
# ---------------------------------------------------------------------------

# Allowed trigger families for a member-created (standard-tier) handler. This
# vocabulary does not grow — the five member/thread triggers below are admin-only.
HANDLER_TRIGGER_TYPES = ("message", "reaction", "schedule", "timer")
# Event (gateway-dispatched) triggers for the standard tier; time triggers coexist.
HANDLER_EVENT_TRIGGERS = ("message", "reaction")

# Admin-tier-only gateway triggers: guild-shaped member lifecycle events, thread
# creation (see docs/v2/feature-parity/threads-and-member-events.md §6), and the
# inbound-DM trigger (docs/v2/feature-parity/staff-communication-channels.md E1 —
# a member-authored channel handler must never see other users' DMs, so the
# standard tier's ck_channel_handlers_trigger_type is deliberately NOT extended).
# Standard create paths reject these; only the admin tier admits them.
ADMIN_ONLY_TRIGGER_TYPES = (
    "member_join",
    "member_leave",
    "member_rules_accepted",
    "member_role_change",
    "thread_create",
    "dm_message",
    # Human message edits (hikari.GuildMessageUpdateEvent). Channel-keyed like
    # thread_create — edits are a common @everyone/evasion vector, so an admin
    # auto-mod handler must see the new (and best-effort cached old) content.
    # See docs/v2/feature-parity/automated-and-command-moderation.md §3.3.
    "message_edit",
)
# Admin-tier SYNTHETIC triggers: fired by the bot explicitly (not from a gateway
# event) after a domain write. mod_action rides the /handlers/dispatch endpoint
# like a member event (guild-scoped, no home channel) but has no hikari listener —
# a bot-side helper POSTs it after each ModerationAction commit. Kept OUT of
# ADMIN_ONLY_TRIGGER_TYPES (which feeds the per-guild member-events raid gate) so
# a mass-ban wave is bounded by the per-handler ADMIN_FIRES_PER_MIN window, not
# the raid window. See docs/v2/feature-parity/automated-and-command-moderation.md
# §3.5.
ADMIN_SYNTHETIC_TRIGGER_TYPES = ("mod_action",)
# The admin tier's full trigger vocabulary: the standard four plus the gateway and
# synthetic admin-only triggers. Used to validate what an admin handler may author.
ADMIN_HANDLER_TRIGGER_TYPES = (
    HANDLER_TRIGGER_TYPES + ADMIN_ONLY_TRIGGER_TYPES + ADMIN_SYNTHETIC_TRIGGER_TYPES
)
# Admin event (dispatch-guarded) triggers: standard events plus the gateway and
# synthetic admin-only triggers, used by the admin active-channels query so the
# bot's dispatch guard knows a guild has (e.g.) mod_action handlers. Time triggers
# stay excluded (they self-schedule, never routed through the dispatch guard).
ADMIN_HANDLER_EVENT_TRIGGERS = (
    HANDLER_EVENT_TRIGGERS + ADMIN_ONLY_TRIGGER_TYPES + ADMIN_SYNTHETIC_TRIGGER_TYPES
)


class ChannelHandler(Base):
    """A member-created automation: a sandboxed script run when a trigger fires.

    ``id`` is the public ``handler_id`` surfaced by ``list_handlers`` and used by
    ``delete_handler``. ``name`` is the author-chosen label members and the
    authoring agent refer to a handler by — unique within a channel. Any number
    of handlers may share a (channel, trigger); every enabled one fires.
    """

    __tablename__ = "channel_handlers"
    __table_args__ = (
        CheckConstraint(
            "trigger_type IN ('message', 'reaction', 'schedule', 'timer')",
            name="ck_channel_handlers_trigger_type",
        ),
        Index("ix_channel_handlers_channel_id", "channel_id"),
        Index(
            "uq_channel_handlers_channel_name", "channel_id", "name", unique=True
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    guild_id: Mapped[str] = mapped_column(String(20), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    trigger_type: Mapped[str] = mapped_column(String(20), nullable=False)
    settings: Mapped[dict] = mapped_column(
        JSON, nullable=False, default=dict, server_default="{}"
    )
    description: Mapped[str] = mapped_column(Text, nullable=False)
    script: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[str] = mapped_column(String(20), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    # Persistent per-handler key/value store: the script reads/writes it via the
    # memory_* functions and it survives across fires (counters, seen-sets, etc.).
    memory: Mapped[dict] = mapped_column(
        JSON, nullable=False, default=dict, server_default="{}"
    )
    # Queue job id for the next scheduled fire (time triggers), so delete can
    # cancel it.
    scheduled_job_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)


class HandlerRun(Base):
    """Durable audit of a single handler firing, including budget spend.

    Written on every fire (ok, cap_exceeded, or error) so cost is auditable.
    """

    __tablename__ = "handler_runs"
    __table_args__ = (
        CheckConstraint(
            # 'skipped'  — a retry declined to re-run a script an earlier attempt
            #              had already started (see handler_caps.claim_fire_attempt).
            # 'rearmed'  — not a fire at all: the schedule sweeper recording that it
            #              revived a stalled recurring chain (see handler_sweep).
            "outcome IN ('ok', 'cap_exceeded', 'error', 'rejected', 'skipped', "
            "'rearmed')",
            name="ck_handler_runs_outcome",
        ),
        Index("ix_handler_runs_handler_id", "handler_id"),
        # Serves the admin error log: a handler's recent runs by time.
        Index("ix_handler_runs_handler_id_fired_at", "handler_id", "fired_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    handler_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=False
    )
    fired_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    trigger_context: Mapped[dict] = mapped_column(
        JSON, nullable=False, default=dict, server_default="{}"
    )
    # 'standard' (member ChannelHandler) or 'admin' (AdminHandler) — handler_id
    # references the matching table by kind.
    handler_kind: Mapped[str] = mapped_column(
        String(20), nullable=False, default="standard", server_default="standard"
    )
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)
    cap: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    messages_sent: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    web_searches: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    web_reads: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    agent_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Moderation actions (ban/kick/timeout/delete) — admin handlers only.
    mod_actions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Metered Discord reads (list_threads), mutating thread ops
    # (create/close/lock/reopen/delete thread), and role grants/revokes
    # (add_role/remove_role) — the last two admin handlers only.
    discord_reads: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    thread_ops: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    role_changes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # One-shot timers armed via schedule_timer this fire (both tiers).
    timers_scheduled: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # Metered mod-audit reads (list_mod_actions / get_member_info /
    # search_guild_members) — admin handlers only, distinct from discord_reads.
    lookups: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    content_purged_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
        doc=(
            "When the message text inside ``trigger_context`` — and the script "
            "error message, which can quote it — was scrubbed by the retention "
            "sweep. The non-content trigger fields (ids, flags, trigger type), "
            "the outcome and every counter survive."
        ),
    )


class AdminHandler(Base):
    """Admin-only sandboxed handler with moderation powers.

    A separate tier from ``ChannelHandler``: created only via the admin slash
    command (author-written script, never editable by regular members). The
    script may call moderation external functions (ban/kick/timeout/delete) and
    send to any channel. ``channel_ids`` is the scope — empty/null means ALL
    channels in the guild; otherwise the listed channel ids. ``name`` is the
    author-chosen label admins and the authoring agent refer to a handler by —
    unique within a guild.
    """

    __tablename__ = "admin_handlers"
    __table_args__ = (
        CheckConstraint(
            "trigger_type IN ('message', 'reaction', 'schedule', 'timer', "
            "'member_join', 'member_leave', 'member_rules_accepted', "
            "'member_role_change', 'thread_create', 'dm_message', "
            "'message_edit', 'mod_action')",
            name="ck_admin_handlers_trigger_type",
        ),
        Index("ix_admin_handlers_guild_id", "guild_id"),
        Index("uq_admin_handlers_guild_name", "guild_id", "name", unique=True),
        Index(
            "ix_admin_handlers_extension_install_id", "extension_install_id"
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    guild_id: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    # 32, not 20: the longest admin trigger, "member_rules_accepted", is 21
    # chars — a varchar(20) truncation-errored every insert of that handler.
    trigger_type: Mapped[str] = mapped_column(String(32), nullable=False)
    settings: Mapped[dict] = mapped_column(
        JSON, nullable=False, default=dict, server_default="{}"
    )
    # Scope: [] / null = all channels in the guild; else the listed channel ids.
    channel_ids: Mapped[list] = mapped_column(
        JSON, nullable=False, default=list, server_default="[]"
    )
    description: Mapped[str] = mapped_column(Text, nullable=False)
    script: Mapped[str] = mapped_column(Text, nullable=False)
    created_by_admin: Mapped[str] = mapped_column(String(20), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    # Persistent per-handler key/value store (see ChannelHandler.memory).
    memory: Mapped[dict] = mapped_column(
        JSON, nullable=False, default=dict, server_default="{}"
    )
    scheduled_job_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Set when this row was materialised by an extension install; NULL for
    # hand-authored handlers. No FK by house style (cf. handler_runs.handler_id,
    # guild_handler_memory) — the install service owns integrity, and only ever
    # mutates/deletes rows whose extension_install_id matches its own install.
    extension_install_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=True
    )
    # The manifest HandlerTemplate.key this row materialises. Update and
    # config-edit reconcile rows by (extension_install_id, key) so a re-render
    # preserves the row id and its per-handler ``memory``.
    extension_handler_key: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )


class ExtensionInstall(Base):
    """One guild's installation of a catalog extension.

    Records which extension (``extension_slug``), at which catalog
    ``installed_version``, with which admin-supplied ``config``, and owns the
    materialised ``admin_handlers`` rows via
    ``AdminHandler.extension_install_id`` — uninstall deletes exactly those
    rows. One install per (guild, extension), enforced by
    ``uq_extension_installs_guild_slug``. ``installed_version`` is compared
    against the in-repo manifest's version to surface "update available".
    """

    __tablename__ = "extension_installs"
    __table_args__ = (
        UniqueConstraint(
            "guild_id", "extension_slug", name="uq_extension_installs_guild_slug"
        ),
        Index("ix_extension_installs_guild_id", "guild_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    guild_id: Mapped[str] = mapped_column(String(20), nullable=False)
    extension_slug: Mapped[str] = mapped_column(String(64), nullable=False)
    installed_version: Mapped[int] = mapped_column(Integer, nullable=False)
    # The cleaned config the current rows were rendered from; re-rendered on
    # config-edit and update.
    config: Mapped[dict] = mapped_column(
        JSON, nullable=False, default=dict, server_default="{}"
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    # Skrift admin identity (username/email) who performed the install.
    installed_by: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class GuildHandlerMemory(Base):
    """One key/value row of a guild's shared admin-handler memory.

    Guild-scoped shared state (see
    :class:`~smarter_dev.web.handler_guild_memory.GuildMemory`): unlike the
    private per-handler ``memory`` blob, every admin handler in the guild reads
    and writes this same store, so a fact can cross handler rows (e.g. the
    DM-relay auto-bind target shared by the mirror and relay handlers). Rows are
    PER KEY (not one blob) so two handler fires writing different keys on the
    concurrent ``agents`` queue never clobber each other; a same-key write is
    last-write-wins via the ``UNIQUE(guild_id, key)`` upsert.
    """

    __tablename__ = "guild_handler_memory"
    __table_args__ = (
        UniqueConstraint(
            "guild_id", "key", name="uq_guild_handler_memory_guild_key"
        ),
        Index("ix_guild_handler_memory_guild_id", "guild_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    guild_id: Mapped[str] = mapped_column(String(20), nullable=False)
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    value: Mapped[dict] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class MemberActivity(Base):
    """Per-(guild, member) message activity: first and most recent message times.

    Fed by the bot's batched activity reports (all human guild messages) and
    updated synchronously at handler dispatch. Handler trigger contexts derive
    "first message ever" / "first message in N days" facts from this, so
    scripts never track per-user history in their size-capped memory.
    """

    __tablename__ = "member_activity"
    __table_args__ = (
        Index("uq_member_activity_guild_user", "guild_id", "user_id", unique=True),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    guild_id: Mapped[str] = mapped_column(String(20), nullable=False)
    user_id: Mapped[str] = mapped_column(String(20), nullable=False)
    first_message_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    last_message_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class ChannelModelOverride(Base):
    """An admin-set LLM model override + token budgets for a single channel.

    Set via the admin ``/model`` slash command: it pins which catalog model the
    chat agent uses in ``channel_id`` and caps spend with daily/hourly token
    budgets (``0`` means unlimited; enforcement lives in the chat runtime, not
    here). Exactly one row per channel — the slash command's PUT is an upsert, so
    reopening the modal edits the existing row rather than stacking duplicates.

    ``model_key`` is a stable ``key`` from
    :data:`smarter_dev.shared.model_catalog.MODEL_CATALOG`; the wire
    ``model_id`` is resolved from it at request time, so re-verifying a model's
    wire id never needs a migration here.
    """

    __tablename__ = "channel_model_overrides"
    __table_args__ = (
        UniqueConstraint(
            "channel_id", name="uq_channel_model_overrides_channel_id"
        ),
        Index("ix_channel_model_overrides_guild_id", "guild_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    guild_id: Mapped[str] = mapped_column(String(20), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(20), nullable=False)
    # A stable catalog ``key``, or NULL to keep the server default model while
    # the budgets/auto-respond/filter below still apply.
    model_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # A ReasoningLevel value (e.g. "high"), or NULL to use the model's default.
    # Resolved/clamped against the selected model at request time, so a level the
    # model no longer supports never needs a migration here.
    reasoning_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 0 == unlimited for both budgets (enforced in the chat runtime).
    daily_token_budget: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    hourly_token_budget: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # When true the chat bot activates on ANY channel message, not just @mentions.
    auto_respond: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # A stable catalog ``key`` to fall back to when the primary model is
    # unavailable, or NULL to use no fallback.
    fallback_model_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Free-text instructions describing which messages deserve a response, or NULL
    # to respond without a content filter.
    response_filter: Mapped[str | None] = mapped_column(Text, nullable=True)
    # A stable catalog ``key`` for the cheap two-stage DRAFTER (worker) model.
    # When set/non-empty the channel runs the drafter+writer two-stage chat mode
    # (the primary ``model_key`` is the answering WRITER, ``drafter_model`` the
    # cheap context-gathering worker); NULL keeps today's single-agent behaviour.
    drafter_model: Mapped[str | None] = mapped_column(String(64), nullable=True)


class ProactiveChannelSettings(Base):
    """Per-channel switch and watcher state for the proactive chat bot.

    Set via the admin ``/proactive`` slash command. ``enabled`` gates the
    whole two-pass loop for the channel (default off everywhere).
    ``watch_addendum`` is the agent-written extension of the watcher's wake
    criteria — the agent's only cross-wake continuity channel, persisted so
    it survives bot restarts. Exactly one row per channel; the slash
    command's PUT is an upsert.
    """

    __tablename__ = "proactive_channel_settings"
    __table_args__ = (
        UniqueConstraint(
            "channel_id", name="uq_proactive_channel_settings_channel_id"
        ),
        Index("ix_proactive_channel_settings_guild_id", "guild_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    guild_id: Mapped[str] = mapped_column(String(20), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(20), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # Agent-written extension of the watcher wake criteria; empty means the
    # seed policy alone.
    watch_addendum: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )
    # The row switches on a whole forum (#248): its posts are the channels.
    # Only a consumer that asks for forum rows is shown it.
    is_forum: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # A forum's row only (#297): a new post's opening message wakes the agent
    # without the watcher's classifier. Replies in the post are still gated.
    new_posts_to_agent: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )


class ProactiveScheduledWake(Base):
    """One row per reminder or series. A dead letter loses its text and routing ids."""

    __tablename__ = "proactive_scheduled_wakes"

    id: Mapped[UUID] = mapped_column(PostgresUUID(as_uuid=True), primary_key=True, default=uuid4)
    guild_id: Mapped[str | None] = mapped_column(String(20), index=True)
    channel_id: Mapped[str | None] = mapped_column(String(20))
    note: Mapped[str | None] = mapped_column(String(500))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    repeat_every_seconds: Mapped[int | None] = mapped_column(Integer)
    runs_left: Mapped[int | None] = mapped_column(BigInteger)
    run_id: Mapped[UUID | None] = mapped_column(PostgresUUID(as_uuid=True))
    first_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(String(32))


class ProactiveAgentHistory(Base):
    """Durable recovery copy of one guild's proactive-agent model history.

    Redis remains the hot read/write path for the extracted worker.  This row
    is written through the bot API after a short debounce and is used only when
    the Redis copy is absent or invalid.  ``revision`` is monotonically
    increasing so a stale worker cannot overwrite history produced by the
    current guild owner.
    """

    __tablename__ = "proactive_agent_histories"

    guild_id: Mapped[str] = mapped_column(String(20), primary_key=True)
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    revision: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    history: Mapped[list] = mapped_column(JSON, nullable=False)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)


# Recipe limits (#267); the admin form and the API share them.
PROACTIVE_RECIPE_NAME_MAX = 80
PROACTIVE_RECIPE_INSTRUCTIONS_MAX = 20_000
PROACTIVE_RECIPE_PREVIEW_DEFAULT = 300
PROACTIVE_RECIPE_PREVIEW_MIN = 50
PROACTIVE_RECIPE_PREVIEW_MAX = 2000


class ProactiveRecipe(Base):
    """An admin-written recipe the proactive agent can open on demand (#267).

    The agent sees each enabled recipe's name and preview (its first
    paragraph, cut to the guild's ``preview_chars``) and opens one by name to
    read ``instructions`` whole. Only admins write recipes; the agent cannot.
    ``revision`` goes up whenever the name or instructions change (switching
    a recipe on or off does not), which is how the agent learns that a copy
    it opened is out of date. ``name_key`` is the name casefolded with its
    whitespace collapsed: names are unique per guild in that form, and the
    agent opens a recipe by it.
    """

    __tablename__ = "proactive_recipes"
    __table_args__ = (
        UniqueConstraint("guild_id", "name_key", name="uq_proactive_recipes_name"),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    guild_id: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(PROACTIVE_RECIPE_NAME_MAX), nullable=False)
    name_key: Mapped[str] = mapped_column(
        String(PROACTIVE_RECIPE_NAME_MAX), nullable=False
    )
    instructions: Mapped[str] = mapped_column(Text, nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )


class ProactiveRecipeSettings(Base):
    """A guild's recipe settings: how long a preview the agent is shown.

    A guild without a row uses :data:`PROACTIVE_RECIPE_PREVIEW_DEFAULT`.
    """

    __tablename__ = "proactive_recipe_settings"

    guild_id: Mapped[str] = mapped_column(String(20), primary_key=True)
    preview_chars: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=PROACTIVE_RECIPE_PREVIEW_DEFAULT,
        server_default=str(PROACTIVE_RECIPE_PREVIEW_DEFAULT),
    )


class WebSearchRun(Base):
    """One dashboard web search: the model's queries, Brave's results, Jev's ranking.

    The agent-worker writes each stage here before it notifies the browser, so
    a page that reloads or reconnects mid-search paints from this row."""

    __tablename__ = "web_search_runs"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    owner_user_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=False
    )
    submission_key: Mapped[str] = mapped_column(String(64), nullable=False)
    request: Mapped[str] = mapped_column(Text, nullable=False)
    # queued → planning → searching → ranking → [answering →] complete, or error.
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    # [{query, angle, status, count, domains}] once the model has written them.
    queries: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # Unique results, best first once Jev has ranked them.
    results: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    ranked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # The query model decides while planning whether the request needs a written answer.
    needs_answer: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # {status, markdown, html, reads: [{number, domain, status}], error} once
    # the answer starts.
    answer: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Model names, token counts and costs per stage.
    usage: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Bumped on every write so the browser can drop a stale notification.
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        UniqueConstraint(
            "owner_user_id", "submission_key", name="uq_web_search_run_submission"
        ),
        Index("ix_web_search_runs_owner_created", "owner_user_id", "created_at"),
        # Delete all's pages: a member's runs in id order, after a cursor.
        Index("ix_web_search_runs_owner_id", "owner_user_id", "id"),
    )


class WebSearchForgottenKey(Base):
    """A site chat turn's search key whose run the site asked to forget.

    The site starts a member's search with one key per chat turn. When the
    start's reply is lost, the site never learns the run's id, so it forgets
    the run by its key: the run goes if there is one, and this mark makes a
    start with the key still on its way refuse (410), rather than make a run
    nobody will delete. The forget and the start both lock the member's user
    row, so one of them always sees the other. Purged with the account."""

    __tablename__ = "web_search_forgotten_keys"

    owner_user_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True
    )
    submission_key: Mapped[str] = mapped_column(String(64), primary_key=True)


class WebSearchLink(Base):
    """A user's search link: a URL with a secret token they add to their
    browser as a search engine (``/s/<token>?q=%s``).

    The token says whose link it is and holds its options. It never signs
    anyone in: a visitor who isn't logged in gets the anonymous tier, whose
    searches aren't saved. Making a new link replaces the token."""

    __tablename__ = "web_search_links"

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    owner_user_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=False, unique=True
    )
    token: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    # When Jev judges that a request is a web address, open it instead of searching.
    open_addresses: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )


class ChatBotBlockedUser(Base):
    """A Discord user whose messages the chat bot must never read again.

    Written when an admin starts a purge for the user, because a purge that
    lets the next wake re-read the person's old Discord messages would be
    undone within hours. Both runtimes (the bot and the external proactive
    worker) read the list through the bot API and replace the person's
    messages with ``[BLOCKED BY USER]`` before anything reaches a model.

    ``source`` says why the person is on the list: ``purge`` (an admin's
    deletion request) or ``opt_out`` (the person opted out of the AI assistant
    from ``/privacy``, #92). Only an ``opt_out`` row can be removed, by the
    person opting back in; a ``purge`` row outlives the purge request that
    wrote it (the request is stripped to a bare receipt) and is what keeps the
    deletion true, so a purge turns an existing ``opt_out`` row into one.
    """

    __tablename__ = "chat_bot_blocked_users"

    # Snowflakes are 15-22 digits (the purge contract's pattern).
    discord_user_id: Mapped[str] = mapped_column(String(22), primary_key=True)
    source: Mapped[str] = mapped_column(String(20), nullable=False)


class ChatBotBlockedUsersRevision(Base):
    """One row holding the block list's revision, bumped on every change.

    Runtimes report the revision they enforce, and a purge waits until both
    report at least the revision that added its user, so the order of "stop
    reading the person" and "rewrite what was read" is checked, not assumed.
    """

    __tablename__ = "chat_bot_blocked_users_revision"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )


class ChatBotOptIn(Base):
    """A person who opted out of the AI assistant and then back in (#92).

    Opting back in applies to new messages only, so the block-list row goes
    and this row holds the moment it went: both runtimes keep hiding the
    person's messages written before ``read_from``, which Discord history
    would otherwise hand straight back to them. Only the Discord user id and
    the time are stored.
    """

    __tablename__ = "chat_bot_opt_ins"

    discord_user_id: Mapped[str] = mapped_column(String(22), primary_key=True)
    read_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ChatBotReplyMentionSetting(Base):
    """A person's "replies and mentions only" setting for the AI assistant.

    ``replies_and_mentions_only`` true: both runtimes read only the person's
    messages that @mention the bot or reply to one of the bot's messages; every
    other message of theirs reads as ``[BLOCKED BY USER]``.

    ``all_from`` is set when the person goes back from that setting to every
    message: their ordinary messages written before it stay hidden, so
    widening the setting never shows a message that was hidden. Only the
    Discord user id, a flag and a time are stored. Being on the block list
    (an opt-out or a deletion) removes the row.
    """

    __tablename__ = "chat_bot_reply_mention_settings"

    discord_user_id: Mapped[str] = mapped_column(String(22), primary_key=True)
    replies_and_mentions_only: Mapped[bool] = mapped_column(Boolean, nullable=False)
    all_from: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ChatBotPurgeRequest(Base):
    """An admin's request to remove one Discord user from the chat bot.

    The target's ID and names are needed only while the purge runs and the
    admin reviews its check. Closing the request clears both, leaving a bare
    receipt: when it was asked, when it finished and how it went, in counts.

    ``steps`` holds the per-guild outcome of each part of the current run
    (guild memory here, history acknowledgements from the bot and the worker)
    and ``check_report`` the last deterministic search of every store. Both
    record locations and counts, never stored content.
    """

    __tablename__ = "chat_bot_purge_requests"
    __table_args__ = (
        # One open request per user: a second submit restarts it.
        Index(
            "uq_chat_bot_purge_requests_open_user",
            "discord_user_id",
            unique=True,
            postgresql_where=text("status <> 'closed'"),
            sqlite_where=text("status <> 'closed'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    discord_user_id: Mapped[str | None] = mapped_column(String(22), nullable=True)
    names: Mapped[list | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    run_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True), nullable=True
    )
    steps: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    check_report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    requested_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


# The shared jam channels: the key, and the ``JamDiscordSetup`` column that
# stores the created channel's id.
JAM_CHANNEL_COLUMNS: dict[str, str] = {
    "news": "news_channel_id",
    "chat": "chat_channel_id",
    "showcase": "showcase_channel_id",
}

# Channels a scheduled jam message can go to. The showcase is a forum, which
# takes posts rather than plain messages.
JAM_MESSAGE_CHANNEL_KEYS: tuple[str, ...] = ("news", "chat")

JAM_MESSAGE_STATUSES: tuple[str, ...] = ("pending", "sending", "sent", "failed")

# A jam's launch message is written on the jam's form and waits for the jam
# to launch; every other message is scheduled for a time of its own.
JAM_MESSAGE_SCHEDULED = "scheduled"
JAM_MESSAGE_LAUNCH = "launch"


class JamDiscordSetup(Base):
    """The Discord category, channels and role a guild's jams share.

    One row per guild. Jams reuse the same channels, so these ids belong to
    the guild rather than to any one jam. Every id is nullable so a
    half-finished setup is a state the row can hold and the admin can finish.
    """

    __tablename__ = "jam_discord_setups"

    guild_id: Mapped[str] = mapped_column(String(22), primary_key=True)
    category_id: Mapped[str | None] = mapped_column(String(22), nullable=True)
    news_channel_id: Mapped[str | None] = mapped_column(String(22), nullable=True)
    chat_channel_id: Mapped[str | None] = mapped_column(String(22), nullable=True)
    showcase_channel_id: Mapped[str | None] = mapped_column(String(22), nullable=True)
    role_id: Mapped[str | None] = mapped_column(String(22), nullable=True)

    def channel_id_for(self, key: str) -> str | None:
        """The stored Discord id of one of the shared channels, by key."""
        return getattr(self, JAM_CHANNEL_COLUMNS[key])

    @property
    def missing_parts(self) -> list[str]:
        """Which shared Discord pieces have not been created yet."""
        missing = [] if self.category_id else ["category"]
        missing += [key for key in JAM_CHANNEL_COLUMNS if not self.channel_id_for(key)]
        if not self.role_id:
            missing.append("role")
        return missing


class Jam(Base):
    """A code jam hosted in a Discord guild.

    A guild's jams share one set of channels (:class:`JamDiscordSetup`) and
    never overlap in time. What is a jam's own in Discord is two tags on the
    showcase forum: one for the jam and one for the year it starts in.
    """

    __tablename__ = "jams"
    __table_args__ = (
        Index("ix_jams_guild_id_starts_at", "guild_id", "starts_at"),
        CheckConstraint("max_team_size >= 1", name="max_team_size_positive"),
        CheckConstraint("submissions_close_at > starts_at", name="closes_after_start"),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    guild_id: Mapped[str] = mapped_column(String(22), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    # The jam's tag on the showcase forum; Discord caps a tag name at 20.
    tag_name: Mapped[str] = mapped_column(String(20), nullable=False)
    max_team_size: Mapped[int] = mapped_column(Integer, nullable=False, default=4)

    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    submissions_close_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    voting_ends_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    winners_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    showcase_tag_id: Mapped[str | None] = mapped_column(String(22), nullable=True)
    year_tag_id: Mapped[str | None] = mapped_column(String(22), nullable=True)

    # When the bot finished telling the teams that submissions closed and
    # locking their threads. ``None`` until then.
    teams_closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # When the bot counted the reactions on the entries, after voting ended.
    votes_counted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # When the jam's own Discord pieces were made at its start, which is also
    # what releases its launch message. ``None`` until then.
    launched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # When launching was last tried, and why that try failed (``None`` once a
    # try succeeds). A failed launch is tried again.
    launch_tried_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    launch_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # When the showcase forum was closed for new posts after this jam's
    # submissions closed, or found already closed. ``None`` while that is
    # still to do; cleared if the jam takes entries again.
    showcase_closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # When closing it was last tried. A failed try is made again later.
    showcase_close_tried_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_by: Mapped[str] = mapped_column(String(100), nullable=False)

    messages: Mapped[list["JamMessage"]] = relationship(
        back_populates="jam", cascade="all, delete-orphan", passive_deletes=True
    )

    @property
    def ends_at(self) -> datetime:
        """When the jam is over: its last scheduled date."""
        return self.winners_at or self.voting_ends_at or self.submissions_close_at

    @property
    def year_tag_name(self) -> str:
        """The year tag for the jam's entries: the year it starts in."""
        return str(self.starts_at.year)

    @property
    def missing_tags(self) -> list[str]:
        """Which of the jam's showcase tags have not been created yet."""
        missing = [] if self.showcase_tag_id else [self.tag_name]
        if not self.year_tag_id:
            missing.append(self.year_tag_name)
        return missing


class JamMessage(Base):
    """A one-off message scheduled into one of a jam's channels.

    A jam's launch message is one of these with ``kind`` ``launch``.

    The bot claims a due message (``pending`` -> ``sending``) before it posts,
    so a message is handed to the bot once. That is not a promise of one post:
    the bot's REST client may ask Discord again after a timeout. A send the bot
    reports as failed, or a claim it never reports on, stays visible to the
    admin, who can retry it.
    """

    __tablename__ = "jam_messages"
    __table_args__ = (
        Index("ix_jam_messages_jam_id", "jam_id"),
        Index("ix_jam_messages_due", "status", "send_at"),
        CheckConstraint(
            "status IN ('pending', 'sending', 'sent', 'failed')",
            name="status",
        ),
        CheckConstraint(
            "channel_key IN ('news', 'chat')",
            name="channel_key",
        ),
        CheckConstraint("kind IN ('scheduled', 'launch')", name="kind"),
        # A jam has at most one launch message.
        Index(
            "uq_jam_messages_launch",
            "jam_id",
            unique=True,
            postgresql_where=text("kind = 'launch'"),
            sqlite_where=text("kind = 'launch'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    jam_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("jams.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Which of the shared jam channels, by key; resolved to an id when it is
    # sent, so a message can be scheduled before setup has finished.
    channel_key: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    mention_role: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    send_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # ``launch`` for the jam's launch message: it is held until the jam has
    # launched, and its ``send_at`` follows the jam's start until then.
    kind: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=JAM_MESSAGE_SCHEDULED,
        server_default=JAM_MESSAGE_SCHEDULED,
    )

    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_by: Mapped[str] = mapped_column(String(100), nullable=False)

    jam: Mapped["Jam"] = relationship(back_populates="messages")


class JamTeam(Base):
    """A team in one jam, and its private thread in the jam chat channel.

    A team belongs to the jam it was made in. Its members are
    :class:`JamTeamMember` rows; the people Discord shows in the thread are
    not the roster (a moderator can add anyone to a thread).
    """

    __tablename__ = "jam_teams"
    __table_args__ = (
        Index("ix_jam_teams_jam_id", "jam_id"),
        UniqueConstraint("thread_id", name="uq_jam_teams_thread_id"),
        # The target of the member rows' two-column key, which keeps a
        # member's jam the same as their team's.
        UniqueConstraint("id", "jam_id", name="uq_jam_teams_id_jam_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    jam_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("jams.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    thread_id: Mapped[str] = mapped_column(String(22), nullable=False)
    # The Discord id of the member who made the team.
    created_by: Mapped[str] = mapped_column(String(22), nullable=False)

    members: Mapped[list["JamTeamMember"]] = relationship(
        back_populates="team", cascade="all, delete-orphan", passive_deletes=True
    )


class JamTeamMember(Base):
    """One member of one team.

    ``jam_id`` repeats the team's jam so the database can hold a member to one
    team per jam: the pair (jam, member) is unique.
    """

    __tablename__ = "jam_team_members"
    __table_args__ = (
        Index("ix_jam_team_members_team_id", "team_id"),
        UniqueConstraint(
            "jam_id", "user_id", name="uq_jam_team_members_jam_id_user_id"
        ),
        ForeignKeyConstraint(
            ["team_id", "jam_id"],
            ["jam_teams.id", "jam_teams.jam_id"],
            name="fk_jam_team_members_team_id_jam_id_jam_teams",
            ondelete="CASCADE",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    team_id: Mapped[UUID] = mapped_column(PostgresUUID(as_uuid=True), nullable=False)
    jam_id: Mapped[UUID] = mapped_column(PostgresUUID(as_uuid=True), nullable=False)
    user_id: Mapped[str] = mapped_column(String(22), nullable=False)

    team: Mapped["JamTeam"] = relationship(back_populates="members")


class JamSubmission(Base):
    """A post in the showcase forum made while a jam took submissions.

    ``team_id`` is the author's team when they posted, or ``None`` for a
    member working alone. Every post is kept. A team or a solo member has one
    entry, their earliest post; later ones are shown to the admin as extra.
    A post an administrator removed counts for nothing until it is restored.
    """

    __tablename__ = "jam_submissions"
    __table_args__ = (
        Index("ix_jam_submissions_jam_id", "jam_id"),
        UniqueConstraint("thread_id", name="uq_jam_submissions_thread_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    jam_id: Mapped[UUID] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("jams.id", ondelete="CASCADE"),
        nullable=False,
    )
    # The showcase post; a forum post is a thread.
    thread_id: Mapped[str] = mapped_column(String(22), nullable=False)
    author_id: Mapped[str] = mapped_column(String(22), nullable=False)
    team_id: Mapped[UUID | None] = mapped_column(
        PostgresUUID(as_uuid=True),
        ForeignKey("jam_teams.id", ondelete="CASCADE"),
        nullable=True,
    )
    # Counted once, after voting ends; ``None`` before. ``reaction_count`` is
    # every reaction on the post's first message, as Discord shows them.
    # ``reactor_count`` is how many different people left them.
    reaction_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reactor_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Set when an administrator stops counting the post. The row is kept so
    # the bot does not find the post in the forum and record it again.
    removed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    team: Mapped["JamTeam | None"] = relationship()


class ProactiveFile(Base):
    """Guild-local long-term agent storage. Directories are path prefixes."""

    __tablename__ = "proactive_files"
    __table_args__ = (
        UniqueConstraint("guild_id", "path", name="uq_proactive_file_path"),
        CheckConstraint("length(content) <= 20000", name="ck_proactive_file_size"),
    )

    id: Mapped[UUID] = mapped_column(PostgresUUID(as_uuid=True), primary_key=True, default=uuid4)
    guild_id: Mapped[str] = mapped_column(String(20))
    path: Mapped[str] = mapped_column(String(200))
    content: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer, server_default="1")
