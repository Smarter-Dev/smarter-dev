"""Pydantic schemas for API request and response models.

This module defines all the request and response schemas used by the FastAPI
endpoints, providing proper validation, serialization, and documentation.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Dict, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field, ConfigDict, StringConstraints, field_validator, field_serializer

from smarter_dev.shared.model_catalog import ReasoningLevel, is_valid_model_key
from smarter_dev.web.models import MAX_MEMORY_NOTE_CHARS


class BaseAPIModel(BaseModel):
    """Base model for all API schemas with common configuration."""
    
    model_config = ConfigDict(
        from_attributes=True,
        use_enum_values=True,
        str_strip_whitespace=True,
        validate_assignment=True,
        arbitrary_types_allowed=False,
    )


# ============================================================================
# Authentication Schemas
# ============================================================================

class TokenResponse(BaseAPIModel):
    """Response model for token validation."""
    
    valid: bool = Field(description="Whether the token is valid")
    expires_at: Optional[datetime] = Field(None, description="Token expiration time")
    
    @field_serializer('expires_at')
    def serialize_expires_at(self, value: Optional[datetime]) -> Optional[str]:
        return value.isoformat() if value else None


# ============================================================================
# Bytes Economy Schemas
# ============================================================================

class BytesBalanceResponse(BaseAPIModel):
    """Response model for user bytes balance."""
    
    guild_id: str = Field(description="Discord guild ID")
    user_id: str = Field(description="Discord user ID")
    balance: int = Field(ge=0, description="Current bytes balance")
    total_received: int = Field(ge=0, description="Total bytes received")
    total_sent: int = Field(ge=0, description="Total bytes sent")
    streak_count: int = Field(ge=0, description="Daily claim streak count")
    last_daily: Optional[date] = Field(None, description="Last daily claim date")
    created_at: datetime = Field(description="Record creation timestamp")
    updated_at: datetime = Field(description="Last update timestamp")
    
    @field_serializer('last_daily')
    def serialize_last_daily(self, value: Optional[date]) -> Optional[str]:
        return value.isoformat() if value else None
    
    @field_serializer('created_at', 'updated_at')
    def serialize_datetime(self, value: datetime) -> str:
        return value.isoformat()


class BytesTransactionCreate(BaseAPIModel):
    """Request model for creating a bytes transaction."""
    
    giver_id: str = Field(description="Discord ID of the giver")
    giver_username: str = Field(min_length=1, max_length=100, description="Username of the giver")
    receiver_id: str = Field(description="Discord ID of the receiver")
    receiver_username: str = Field(min_length=1, max_length=100, description="Username of the receiver")
    amount: int = Field(gt=0, le=10000, description="Amount to transfer")
    reason: Optional[str] = Field(None, max_length=200, description="Optional reason for transfer")
    
    @field_validator('giver_id', 'receiver_id')
    @classmethod
    def validate_discord_id(cls, v: str) -> str:
        """Validate Discord snowflake ID format."""
        try:
            id_int = int(v)
            if id_int <= 0:
                raise ValueError("ID must be positive")
            return v
        except ValueError:
            raise ValueError("Invalid Discord ID format")


class BytesTransactionResponse(BaseAPIModel):
    """Response model for bytes transaction."""
    
    id: UUID = Field(description="Transaction ID")
    guild_id: str = Field(description="Discord guild ID")
    giver_id: str = Field(description="Giver Discord ID")
    giver_username: str = Field(description="Giver username")
    receiver_id: str = Field(description="Receiver Discord ID")
    receiver_username: str = Field(description="Receiver username")
    amount: int = Field(description="Transfer amount")
    reason: Optional[str] = Field(description="Transfer reason")
    created_at: datetime = Field(description="Transaction timestamp")
    
    @field_serializer('created_at')
    def serialize_created_at(self, value: datetime) -> str:
        return value.isoformat()


class DailyClaimRequest(BaseAPIModel):
    """Request model for daily bytes claim."""
    
    user_id: str = Field(description="Discord user ID claiming daily")
    username: Optional[str] = Field(None, description="Discord username for transaction records")
    
    @field_validator('user_id')
    @classmethod
    def validate_user_id(cls, v: str) -> str:
        """Validate Discord user ID."""
        try:
            user_id_int = int(v)
            if user_id_int <= 0:
                raise ValueError("User ID must be positive")
            return v
        except ValueError:
            raise ValueError("Invalid Discord user ID format")


class DailyClaimResponse(BaseAPIModel):
    """Response model for daily claim result."""
    
    balance: BytesBalanceResponse = Field(description="Updated balance")
    reward_amount: int = Field(description="Amount awarded")
    streak_bonus: int = Field(description="Streak multiplier applied")
    next_claim_at: datetime = Field(description="When next claim is available")
    squad_assignment: Optional[SquadResponse] = Field(None, description="Squad assigned during this claim (if auto-assigned)")
    
    @field_serializer('next_claim_at')
    def serialize_next_claim_at(self, value: datetime) -> str:
        return value.isoformat()


class BytesConfigResponse(BaseAPIModel):
    """Response model for guild bytes configuration."""
    
    guild_id: str = Field(description="Discord guild ID")
    daily_amount: int = Field(ge=1, description="Base daily reward amount")
    starting_balance: int = Field(ge=0, description="Starting balance for new users")
    max_transfer: int = Field(ge=1, description="Maximum transfer amount")
    transfer_cooldown_hours: int = Field(ge=0, description="Hours between transfers")
    streak_bonuses: Dict[int, int] = Field(description="Streak day to multiplier mapping")
    role_rewards: Dict[str, int] = Field(description="Role ID to minimum reward mapping")
    created_at: datetime = Field(description="Configuration creation timestamp")
    updated_at: datetime = Field(description="Last update timestamp")
    
    @field_serializer('created_at', 'updated_at')
    def serialize_datetime(self, value: datetime) -> str:
        return value.isoformat()


class BytesConfigUpdate(BaseAPIModel):
    """Request model for updating bytes configuration."""
    
    daily_amount: Optional[int] = Field(None, ge=1, le=1000, description="Daily reward amount")
    starting_balance: Optional[int] = Field(None, ge=0, le=10000, description="Starting balance")
    max_transfer: Optional[int] = Field(None, ge=1, le=100000, description="Maximum transfer")
    daily_cooldown_hours: Optional[int] = Field(None, ge=1, le=48, description="Daily cooldown")
    streak_bonuses: Optional[Dict[int, int]] = Field(None, description="Streak bonuses")
    transfer_tax_rate: Optional[float] = Field(None, ge=0.0, le=1.0, description="Transfer tax")
    is_enabled: Optional[bool] = Field(None, description="Enable/disable system")


class LeaderboardResponse(BaseAPIModel):
    """Response model for bytes leaderboard."""
    
    guild_id: str = Field(description="Discord guild ID")
    users: List[BytesBalanceResponse] = Field(description="Top users by balance")
    total_users: int = Field(description="Total users in guild")
    generated_at: datetime = Field(description="Leaderboard generation time")
    
    @field_serializer('generated_at')
    def serialize_generated_at(self, value: datetime) -> str:
        return value.isoformat()


class TransactionHistoryResponse(BaseAPIModel):
    """Response model for transaction history."""
    
    guild_id: str = Field(description="Discord guild ID")
    transactions: List[BytesTransactionResponse] = Field(description="Transaction list")
    total_count: int = Field(description="Total transaction count")
    user_id: Optional[str] = Field(None, description="User filter if applied")


# ============================================================================
# Squad Management Schemas
# ============================================================================

class SquadResponse(BaseAPIModel):
    """Response model for squad information."""
    
    id: UUID = Field(description="Squad unique ID")
    guild_id: str = Field(description="Discord guild ID")
    role_id: str = Field(description="Discord role ID")
    name: str = Field(description="Squad name")
    description: Optional[str] = Field(description="Squad description")
    welcome_message: Optional[str] = Field(description="Custom welcome message")
    announcement_channel: Optional[str] = Field(description="Discord channel ID for squad announcements")
    max_members: Optional[int] = Field(description="Maximum member limit")
    switch_cost: int = Field(description="Original cost to join squad")
    member_count: int = Field(description="Current member count")
    is_active: bool = Field(description="Whether squad is active")
    is_default: bool = Field(description="Whether this is the default squad for auto-assignment")
    created_at: datetime = Field(description="Squad creation timestamp")
    updated_at: datetime = Field(description="Last update timestamp")
    
    # Sale information fields (populated dynamically)
    join_cost_info: Optional[SquadCostInfo] = Field(None, description="Cost information for joining this squad")
    switch_cost_info: Optional[SquadCostInfo] = Field(None, description="Cost information for switching to this squad")
    
    @field_serializer('created_at', 'updated_at')
    def serialize_datetime(self, value: datetime) -> str:
        return value.isoformat()


class SquadCreate(BaseAPIModel):
    """Request model for creating a squad."""
    
    role_id: str = Field(description="Discord role ID for squad")
    name: str = Field(min_length=1, max_length=100, description="Squad name")
    description: Optional[str] = Field(None, max_length=500, description="Squad description")
    welcome_message: Optional[str] = Field(None, max_length=500, description="Custom welcome message")
    announcement_channel: Optional[str] = Field(None, max_length=255, description="Discord channel ID for squad announcements")
    max_members: Optional[int] = Field(None, ge=1, le=1000, description="Member limit")
    switch_cost: int = Field(ge=0, le=10000, default=50, description="Cost to join")
    is_default: bool = Field(default=False, description="Whether this is the default squad for auto-assignment")
    
    @field_validator('role_id')
    @classmethod
    def validate_role_id(cls, v: str) -> str:
        """Validate Discord role ID format."""
        try:
            role_id_int = int(v)
            if role_id_int <= 0:
                raise ValueError("Role ID must be positive")
            return v
        except ValueError:
            raise ValueError("Invalid Discord role ID format")


class SquadUpdate(BaseAPIModel):
    """Request model for updating a squad."""
    
    name: Optional[str] = Field(None, min_length=1, max_length=100, description="Squad name")
    description: Optional[str] = Field(None, max_length=500, description="Description")
    welcome_message: Optional[str] = Field(None, max_length=500, description="Custom welcome message")
    announcement_channel: Optional[str] = Field(None, max_length=255, description="Discord channel ID for squad announcements")
    max_members: Optional[int] = Field(None, ge=1, le=1000, description="Member limit")
    switch_cost: Optional[int] = Field(None, ge=0, le=10000, description="Join cost")
    is_active: Optional[bool] = Field(None, description="Active status")
    is_default: Optional[bool] = Field(None, description="Whether this is the default squad for auto-assignment")


class SquadMembershipResponse(BaseAPIModel):
    """Response model for squad membership."""
    
    squad_id: UUID = Field(description="Squad ID")
    user_id: str = Field(description="Discord user ID")
    guild_id: str = Field(description="Discord guild ID")
    joined_at: datetime = Field(description="Membership start time")
    squad: SquadResponse = Field(description="Squad information")
    
    @field_serializer('joined_at')
    def serialize_joined_at(self, value: datetime) -> str:
        return value.isoformat()


class SquadJoinRequest(BaseAPIModel):
    """Request model for joining a squad."""
    
    user_id: str = Field(description="Discord user ID")
    username: Optional[str] = Field(None, max_length=100, description="Discord username for transaction records")
    
    @field_validator('user_id')
    @classmethod
    def validate_user_id(cls, v: str) -> str:
        """Validate Discord user ID."""
        if not v or not v.strip():
            raise ValueError("User ID cannot be empty")
        
        v = v.strip()
        
        try:
            user_id_int = int(v)
            if user_id_int <= 0:
                raise ValueError("User ID must be positive")
            # Discord IDs should be reasonable length (snowflakes are typically 17-19 digits)
            if len(v) < 10 or len(v) > 20:
                raise ValueError("User ID length is invalid for Discord snowflake")
            return v
        except ValueError as e:
            if "invalid literal" in str(e).lower():
                raise ValueError("User ID must contain only digits")
            raise e
    
    @field_validator('username')
    @classmethod
    def validate_username(cls, v: Optional[str]) -> Optional[str]:
        """Validate Discord username."""
        if v is None:
            return v
        
        # Strip whitespace
        v = v.strip()
        if not v:
            return None
        
        # Discord usernames can contain various characters, be permissive
        if len(v) > 100:
            raise ValueError("Username is too long (max 100 characters)")
        
        return v


class SquadLeaveRequest(BaseAPIModel):
    """Request model for leaving a squad."""
    
    user_id: str = Field(description="Discord user ID")
    
    @field_validator('user_id')
    @classmethod
    def validate_user_id(cls, v: str) -> str:
        """Validate Discord user ID."""
        try:
            user_id_int = int(v)
            if user_id_int <= 0:
                raise ValueError("User ID must be positive")
            return v
        except ValueError:
            raise ValueError("Invalid Discord user ID format")


class SquadMembersResponse(BaseAPIModel):
    """Response model for squad member list."""
    
    squad: SquadResponse = Field(description="Squad information")
    members: List[SquadMembershipResponse] = Field(description="Squad members")
    total_members: int = Field(description="Total member count")


class UserSquadResponse(BaseAPIModel):
    """Response model for user's current squad."""
    
    user_id: str = Field(description="Discord user ID")
    guild_id: str = Field(description="Discord guild ID")
    squad: Optional[SquadResponse] = Field(None, description="Current squad or None")
    membership: Optional[SquadMembershipResponse] = Field(None, description="Membership details")


# ============================================================================
# Error Response Schemas
# ============================================================================

class ErrorDetail(BaseAPIModel):
    """Individual error detail."""
    
    code: str = Field(description="Error code")
    message: str = Field(description="Human readable error message")
    field: Optional[str] = Field(None, description="Field that caused error")


class ErrorResponse(BaseAPIModel):
    """Standard error response format."""
    
    detail: str = Field(description="Main error message")
    type: str = Field(description="Error type")
    errors: Optional[List[ErrorDetail]] = Field(None, description="Detailed error list")
    timestamp: datetime = Field(description="Error timestamp")
    request_id: Optional[str] = Field(None, description="Request ID for tracking")
    
    @field_serializer('timestamp')
    def serialize_timestamp(self, value: datetime) -> str:
        return value.isoformat()


class ValidationErrorResponse(ErrorResponse):
    """Validation error response format."""
    
    type: str = Field(default="validation_error", description="Error type")
    errors: List[ErrorDetail] = Field(description="Validation error details")


# ============================================================================
# Utility Response Schemas
# ============================================================================

class SuccessResponse(BaseAPIModel):
    """Generic success response."""
    
    success: bool = Field(default=True, description="Operation success status")
    message: str = Field(description="Success message")
    timestamp: datetime = Field(description="Response timestamp")
    
    @field_serializer('timestamp')
    def serialize_timestamp(self, value: datetime) -> str:
        return value.isoformat()


class HealthResponse(BaseAPIModel):
    """Health check response."""
    
    status: str = Field(description="Service health status")
    version: str = Field(description="API version")
    timestamp: datetime = Field(description="Health check timestamp")
    database: bool = Field(description="Database connection status")
    redis: bool = Field(description="Redis connection status")
    
    @field_serializer('timestamp')
    def serialize_timestamp(self, value: datetime) -> str:
        return value.isoformat()


# ============================================================================
# Help Conversation Schemas
# ============================================================================

class HelpConversationCreate(BaseAPIModel):
    """Request model for creating a help conversation record."""
    
    session_id: str = Field(..., description="Session identifier for linking conversations")
    guild_id: str = Field(..., description="Discord guild ID")
    channel_id: str = Field(..., description="Discord channel ID") 
    user_id: str = Field(..., description="Discord user ID")
    user_username: str = Field(..., description="Username at time of conversation")
    interaction_type: str = Field(..., description="Type of interaction: 'slash_command' or 'mention'")
    context_messages: Optional[List[dict]] = Field(None, description="Sanitized context messages")
    user_question: str = Field(..., description="User's question or request")
    bot_response: str = Field(..., description="Bot's generated response")
    tokens_used: int = Field(..., description="AI tokens consumed")
    response_time_ms: Optional[int] = Field(None, description="Response generation time in milliseconds")
    retention_policy: str = Field("standard", description="Data retention policy")
    is_sensitive: bool = Field(False, description="Whether conversation contains sensitive information")
    command_metadata: Optional[dict] = Field(None, description="Command-specific metadata for analytics")


class HelpConversationResponse(BaseAPIModel):
    """Response model for help conversation data."""
    
    id: UUID = Field(..., description="Unique conversation identifier")
    session_id: str = Field(..., description="Session identifier")
    guild_id: str = Field(..., description="Discord guild ID")
    channel_id: str = Field(..., description="Discord channel ID")
    user_id: str = Field(..., description="Discord user ID")
    user_username: str = Field(..., description="Username at time of conversation")
    started_at: datetime = Field(..., description="When conversation started")
    last_activity_at: datetime = Field(..., description="Most recent activity")
    interaction_type: str = Field(..., description="Type of interaction")
    is_resolved: bool = Field(..., description="Whether conversation was resolved")
    context_messages: Optional[List[dict]] = Field(None, description="Context messages")
    user_question: str = Field(..., description="User's question")
    bot_response: str = Field(..., description="Bot's response")
    tokens_used: int = Field(..., description="Tokens consumed")
    response_time_ms: Optional[int] = Field(None, description="Response time in ms")
    retention_policy: str = Field(..., description="Retention policy")
    expires_at: Optional[datetime] = Field(None, description="Expiration timestamp")
    is_sensitive: bool = Field(..., description="Contains sensitive information")
    command_metadata: Optional[dict] = Field(None, description="Command-specific metadata for analytics")
    created_at: datetime = Field(..., description="Record creation time")
    updated_at: Optional[datetime] = Field(None, description="Last update time")


class HelpConversationListResponse(BaseAPIModel):
    """Response model for paginated conversation listings."""
    
    items: List[HelpConversationResponse] = Field(..., description="List of conversations")
    total: int = Field(..., description="Total number of conversations")
    page: int = Field(..., description="Current page number")
    size: int = Field(..., description="Number of items per page")
    pages: int = Field(..., description="Total number of pages")


class HelpConversationCreateResponse(BaseAPIModel):
    """Response model for conversation creation."""
    
    id: UUID = Field(..., description="Created conversation ID")
    message: str = Field(..., description="Success message")
    created_at: datetime = Field(..., description="Creation timestamp")


class HelpConversationStatsResponse(BaseAPIModel):
    """Response model for help conversation statistics."""
    
    total_conversations: int = Field(..., description="Total conversations")
    conversations_today: int = Field(..., description="Conversations today")
    total_tokens_used: int = Field(..., description="Total tokens consumed")
    tokens_used_today: int = Field(..., description="Tokens used today")
    average_response_time_ms: Optional[int] = Field(None, description="Average response time")
    top_users: List[dict] = Field(..., description="Most active users")
    conversation_types: dict = Field(..., description="Breakdown by interaction type")
    resolution_rate: float = Field(..., description="Percentage of resolved conversations")


# ============================================================================
# Squad Sale Event Schemas
# ============================================================================

class SquadSaleEventCreate(BaseAPIModel):
    """Request model for creating a squad sale event."""
    
    name: str = Field(min_length=1, max_length=100, description="Name of the sale event")
    description: str = Field(max_length=500, description="Description of the sale event")
    start_time: datetime = Field(description="When the sale event starts (UTC)")
    duration_hours: int = Field(ge=1, le=720, description="Duration of the sale event in hours (1-720)")
    join_discount_percent: int = Field(ge=0, le=100, description="Percentage discount for joining squads (0-100)")
    switch_discount_percent: int = Field(ge=0, le=100, description="Percentage discount for switching squads (0-100)")
    
    @field_validator('name')
    @classmethod
    def validate_name(cls, v: str) -> str:
        """Validate sale event name."""
        v = v.strip()
        if not v:
            raise ValueError("Name cannot be empty")
        return v
    
    @field_validator('description')
    @classmethod
    def validate_description(cls, v: str) -> str:
        """Validate sale event description."""
        return v.strip()
    
    @field_validator('start_time')
    @classmethod
    def validate_start_time(cls, v: datetime) -> datetime:
        """Validate start time is in the future."""
        from datetime import timezone
        now = datetime.now(timezone.utc)
        if v <= now:
            raise ValueError("Start time must be in the future")
        return v


class SquadSaleEventUpdate(BaseAPIModel):
    """Request model for updating a squad sale event."""
    
    name: Optional[str] = Field(None, min_length=1, max_length=100, description="Name of the sale event")
    description: Optional[str] = Field(None, max_length=500, description="Description of the sale event") 
    start_time: Optional[datetime] = Field(None, description="When the sale event starts (UTC)")
    duration_hours: Optional[int] = Field(None, ge=1, le=720, description="Duration of the sale event in hours")
    join_discount_percent: Optional[int] = Field(None, ge=0, le=100, description="Percentage discount for joining squads")
    switch_discount_percent: Optional[int] = Field(None, ge=0, le=100, description="Percentage discount for switching squads")
    is_active: Optional[bool] = Field(None, description="Whether the sale event is active")
    
    @field_validator('name')
    @classmethod
    def validate_name(cls, v: Optional[str]) -> Optional[str]:
        """Validate sale event name."""
        if v is not None:
            v = v.strip()
            if not v:
                raise ValueError("Name cannot be empty")
        return v
    
    @field_validator('description')
    @classmethod
    def validate_description(cls, v: Optional[str]) -> Optional[str]:
        """Validate sale event description."""
        return v.strip() if v is not None else v


class SquadSaleEventResponse(BaseAPIModel):
    """Response model for squad sale event."""
    
    id: UUID = Field(description="Unique identifier for the sale event")
    guild_id: str = Field(description="Discord guild ID")
    name: str = Field(description="Name of the sale event")
    description: str = Field(description="Description of the sale event")
    start_time: datetime = Field(description="When the sale event starts")
    duration_hours: int = Field(description="Duration of the sale event in hours")
    join_discount_percent: int = Field(description="Percentage discount for joining squads")
    switch_discount_percent: int = Field(description="Percentage discount for switching squads")
    is_active: bool = Field(description="Whether this sale event is active")
    created_by: str = Field(description="Who created this event")
    created_at: datetime = Field(description="When the event was created")
    updated_at: datetime = Field(description="When the event was last updated")
    
    # Computed fields
    end_time: Optional[datetime] = Field(None, description="When the sale event ends")
    is_currently_active: Optional[bool] = Field(None, description="Whether the event is currently active")
    has_started: Optional[bool] = Field(None, description="Whether the event has started")
    has_ended: Optional[bool] = Field(None, description="Whether the event has ended")
    time_remaining_hours: Optional[int] = Field(None, description="Hours remaining in the sale")
    days_until_start: Optional[int] = Field(None, description="Days until sale starts")
    
    @field_serializer('start_time', 'created_at', 'updated_at', 'end_time')
    def serialize_datetime(self, value: Optional[datetime]) -> Optional[str]:
        return value.isoformat() if value else None


class SquadSaleEventListResponse(BaseAPIModel):
    """Response model for paginated sale event listings."""
    
    items: List[SquadSaleEventResponse] = Field(description="List of sale events")
    total: int = Field(description="Total number of sale events")
    page: int = Field(description="Current page number")
    size: int = Field(description="Number of items per page")
    pages: int = Field(description="Total number of pages")


class SquadSaleEventCreateResponse(BaseAPIModel):
    """Response model for sale event creation."""
    
    id: UUID = Field(description="Created sale event ID")
    message: str = Field(description="Success message")
    created_at: datetime = Field(description="Creation timestamp")
    
    @field_serializer('created_at')
    def serialize_datetime(self, value: datetime) -> str:
        return value.isoformat()


class ActiveSaleEventResponse(BaseAPIModel):
    """Response model for active sale events affecting costs."""
    
    event_name: str = Field(description="Name of the active sale event")
    event_id: UUID = Field(description="ID of the active sale event")
    join_discount_percent: int = Field(description="Discount percentage for joining")
    switch_discount_percent: int = Field(description="Discount percentage for switching")
    time_remaining_hours: Optional[int] = Field(None, description="Hours remaining in sale")
    end_time: datetime = Field(description="When the sale ends")
    
    @field_serializer('end_time')
    def serialize_datetime(self, value: datetime) -> str:
        return value.isoformat()


class SquadCostInfo(BaseAPIModel):
    """Cost information including sale discounts."""

    original_cost: int = Field(description="Original cost before any discounts")
    current_cost: int = Field(description="Current cost after applying best available discount")
    discount_percent: Optional[int] = Field(None, description="Discount percentage applied (0-100)")
    active_sale: Optional[ActiveSaleEventResponse] = Field(None, description="Active sale event providing discount")
    is_on_sale: bool = Field(description="Whether this action is currently discounted")


# ============================================================================
# Chat Agent Conversation Schemas (Discord chat agent dashboard)
# ============================================================================


class ChatAgentEngagementStart(BaseAPIModel):
    guild_id: str
    channel_id: str
    guild_name: Optional[str] = None
    channel_name: Optional[str] = None
    activation_user_id: str
    activation_username: str
    activation_message_id: str


class ChatAgentEngagementStartResponse(BaseAPIModel):
    id: UUID
    started_at: datetime


class ChatAgentEngagementEnd(BaseAPIModel):
    deactivation_reason: str = Field(
        description=(
            "no_response_quota / inactivity / continue_watching_false / "
            "stop_phrase / max_runtime / shutdown / crash"
        ),
    )


class ChatAgentErrorCreate(BaseAPIModel):
    engagement_id: Optional[UUID] = None
    request_id: str
    guild_id: str
    channel_id: str
    model_name: Optional[str] = None
    reasoning_level: Optional[str] = None
    error_type: str
    error_message: str
    traceback: str
    # True when ``traceback`` holds only exception types and frames
    # (``exception_trace``); a raw traceback is not stored.
    trace_redacted: bool = False
    provider_status_code: Optional[int] = None
    provider_body: Optional[str] = None
    error_context: dict = Field(default_factory=dict)


class ChatAgentErrorCreateResponse(BaseAPIModel):
    id: UUID
    occurred_at: datetime
    admin_url: str


class RequestTokenUsage(BaseAPIModel):
    """One provider request's tokens; cache reads and writes are a subset of
    input. A long-context tier is decided per request, so these price it."""

    input_tokens: int = Field(0, ge=0)
    output_tokens: int = Field(0, ge=0)
    cache_read_tokens: int = Field(0, ge=0)
    cache_write_tokens: int = Field(0, ge=0)


# A bound on the per-request counts one payload carries: far above any run
# (a proactive wake's tool loop is a few dozen requests), so a report is
# never refused for its size.
MAX_METERED_REQUESTS = 1000


class MeteredStageUsage(BaseAPIModel):
    """One model's share of a metered run: its totals and each request's."""

    model_name: str = Field(min_length=1, max_length=200)
    input_tokens: int = Field(0, ge=0)
    output_tokens: int = Field(0, ge=0)
    cache_read_tokens: int = Field(0, ge=0)
    cache_write_tokens: int = Field(0, ge=0)
    requests: List[RequestTokenUsage] = Field(
        default_factory=list, max_length=MAX_METERED_REQUESTS
    )


class BotUsageOperationWrite(BaseAPIModel):
    """One of the bot's own model runs (a side agent, not a chat turn), for
    the usage ledger. Rows are keyed by ``operation_type`` and the bot's
    ``operation_id``, so a retried report writes nothing the second time."""

    operation_id: str = Field(
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9_.:-]+$",
        description="Bot-generated id of this run; replays are no-ops",
    )
    operation_type: str = Field(
        min_length=1,
        max_length=40,
        pattern=r"^[a-z0-9_-]+$",
        description="What the run was, e.g. length_summarizer",
    )
    metered_at: datetime
    discord_user_id: Optional[str] = Field(None, max_length=32)
    guild_id: Optional[str] = Field(None, max_length=32)
    channel_id: Optional[str] = Field(None, max_length=32)
    # The Discord chat engagement the run served, when it served one.
    engagement_id: Optional[UUID] = None
    reasoning_level: Optional[str] = Field(None, max_length=16)
    failed: bool = Field(
        False, description="The run raised; its billed requests still count"
    )
    stages: List[MeteredStageUsage] = Field(min_length=1, max_length=8)


class BotUsageOperationRead(BaseAPIModel):
    """How many ledger rows a bot usage report created."""

    recorded: int = Field(description="Rows written; 0 for a replayed report")


class ChatStageUsage(BaseAPIModel):
    """One model run's share of a turn's chat tokens: a two-stage turn's
    drafter and writer are two, possibly on different models. Each request is
    priced at its own model's rates and tier."""

    model_name: str
    input_tokens: int = Field(0, ge=0)
    output_tokens: int = Field(0, ge=0)
    cache_read_tokens: int = Field(0, ge=0)
    cache_write_tokens: int = Field(0, ge=0)
    requests: List[RequestTokenUsage] = Field(default_factory=list)


class ChatAgentCompactionEventCreate(BaseAPIModel):
    event_kind: str
    tool_name: Optional[str] = None
    original_content: str
    summary: str
    original_chars: int
    summary_chars: int
    summarizer_tokens_input: int = 0
    summarizer_tokens_output: int = 0
    summarizer_model_name: Optional[str] = None
    summarizer_reasoning_level: Optional[str] = None
    summarizer_cache_read_tokens: Optional[int] = None
    summarizer_cache_write_tokens: Optional[int] = None
    # Each summarizer request's own counts. Bots from before #199 send none,
    # and their fold is priced as the one request it almost always is.
    summarizer_request_tokens: Optional[List[RequestTokenUsage]] = None


class ChatAgentTurnCreate(BaseAPIModel):
    engagement_id: UUID
    request_id: str
    turn_kind: str = Field(description="initial or followup")
    output_kind: str = Field(description="send_response or no_response")
    triggering_messages: List[dict]
    agent_output: dict
    model_messages_delta: Optional[List[dict]] = None
    duration_ms: Optional[int] = None
    chat_tokens_input: int = 0
    chat_tokens_output: int = 0
    chat_model_name: Optional[str] = None
    chat_reasoning_level: Optional[str] = None
    chat_cache_read_tokens: Optional[int] = None
    chat_cache_write_tokens: Optional[int] = None
    # The model runs the chat totals add up. Bots from before #199's second
    # review send none, and the turn's priced from its model messages.
    chat_stages: Optional[List[ChatStageUsage]] = None
    voice_tokens_input: int = 0
    voice_tokens_output: int = 0
    voice_model_name: Optional[str] = None
    voice_sent_ok: Optional[bool] = None
    voice_send_error: Optional[str] = None
    compaction_events: List[ChatAgentCompactionEventCreate] = Field(default_factory=list)


class ChatAgentTurnCreateResponse(BaseAPIModel):
    id: UUID
    started_at: datetime
    chat_cost_usd: str  # serialised Decimal
    voice_cost_usd: str
    summarizer_cost_usd_total: str


class ChatUsageLeaderboardEntry(BaseAPIModel):
    """One channel/thread's summed chat tokens for the leaderboard window."""

    channel_id: str
    channel_name: str | None = None
    total_tokens: int


class ChatUsageLeaderboardResponse(BaseAPIModel):
    """Top channels by chat-token usage since ``since`` (``days`` ago).

    ``total_tokens_in_window`` sums the whole window across every channel
    (not just the listed top N); ``total_tokens_all_time`` is the guild's
    summed chat tokens with no time filter.
    """

    since: datetime
    days: int
    total_tokens_all_time: int
    total_tokens_in_window: int
    entries: list[ChatUsageLeaderboardEntry]


# ============================================================================
# Channel Model Override Schemas
# ============================================================================

class ChannelModelOverrideWrite(BaseAPIModel):
    """Request body for setting a channel's model override (upsert).

    ``model_key`` must name a model in the shared catalog; budgets are token
    caps where ``0`` means unlimited. Unknown keys and negative budgets are
    rejected with 422.
    """

    model_key: str | None = Field(
        None,
        description="Stable catalog key for the model; null keeps the server "
        "default model while budgets/auto-respond/filter still apply",
    )
    reasoning_level: str | None = Field(
        None,
        description="ReasoningLevel value (e.g. 'high'); null uses the model default",
    )
    daily_token_budget: int = Field(
        0, ge=0, le=2_147_483_647, description="Daily token cap (0 = unlimited)"
    )
    hourly_token_budget: int = Field(
        0, ge=0, le=2_147_483_647, description="Hourly token cap (0 = unlimited)"
    )
    auto_respond: bool = Field(
        False,
        description="When true the bot replies to any message, not just @mentions",
    )
    fallback_model_key: str | None = Field(
        None,
        description="Catalog key used when the primary model is unavailable; null for none",
    )
    response_filter: str | None = Field(
        None,
        max_length=4000,
        description="Free-text instructions for which messages deserve a response",
    )
    drafter_model: str | None = Field(
        None,
        description="Catalog key for the cheap two-stage DRAFTER (worker) model; "
        "when set the channel runs drafter+writer mode (model_key is the "
        "answering writer), null for single-agent mode",
    )

    @field_validator("model_key")
    @classmethod
    def _model_key_in_catalog(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not is_valid_model_key(value):
            raise ValueError(f"unknown model key: {value!r}")
        return value

    @field_validator("fallback_model_key")
    @classmethod
    def _fallback_model_key_in_catalog(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not is_valid_model_key(value):
            raise ValueError(f"unknown model key: {value!r}")
        return value

    @field_validator("drafter_model")
    @classmethod
    def _drafter_model_in_catalog(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not is_valid_model_key(value):
            raise ValueError(f"unknown model key: {value!r}")
        return value

    @field_validator("reasoning_level")
    @classmethod
    def _reasoning_level_is_known(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            ReasoningLevel(value)
        except ValueError:
            raise ValueError(f"unknown reasoning level: {value!r}")
        return value


class ChannelModelOverrideRead(BaseAPIModel):
    """Response model for a channel's model override."""

    guild_id: str = Field(description="Discord guild ID")
    channel_id: str = Field(description="Discord channel ID")
    model_key: str | None = Field(
        None,
        description="Stable catalog key for the model, or null for the server default",
    )
    reasoning_level: str | None = Field(
        None, description="Selected reasoning level, or null for the model default"
    )
    daily_token_budget: int = Field(description="Daily token cap (0 = unlimited)")
    hourly_token_budget: int = Field(description="Hourly token cap (0 = unlimited)")
    auto_respond: bool = Field(
        description="When true the bot replies to any message, not just @mentions"
    )
    fallback_model_key: str | None = Field(
        None, description="Fallback catalog key, or null for none"
    )
    response_filter: str | None = Field(
        None, description="Instructions for which messages deserve a response, or null"
    )
    drafter_model: str | None = Field(
        None,
        description="Cheap two-stage DRAFTER (worker) model catalog key, or null "
        "for single-agent mode",
    )
    created_at: datetime = Field(description="Override creation timestamp")
    updated_at: datetime = Field(description="Last update timestamp")

    @field_serializer("created_at", "updated_at")
    def _serialize_datetime(self, value: datetime) -> str:
        return value.isoformat()


# ============================================================================
# Chat Agent Guild Memory Schemas
# ============================================================================


class ChatMemoryNoteRead(BaseAPIModel):
    """One mid-term note the agent kept earlier today."""

    id: UUID = Field(description="Note id")
    channel_id: str = Field(description="Channel the note was written in")
    channel_name: str | None = Field(
        None, description="Channel name as it was at write time, or null"
    )
    content: str = Field(description="The note, in the agent's own first person")
    created_at: datetime = Field(description="When the note was kept")

    @field_serializer("created_at")
    def _serialize_created_at(self, value: datetime) -> str:
        return value.isoformat()


class ChatMemoryBundleRead(BaseAPIModel):
    """Everything a chat activation needs from persistent memory, in one payload.

    A guild with no memory yet answers 200 with ``content``/``revision`` null and
    an empty ``notes`` list — never a 404. The first activation in a brand-new
    guild is the normal case, not an error, and the bot's memory service is
    required never to raise.
    """

    guild_id: str = Field(description="Discord guild ID")
    content: str | None = Field(
        None, description="The long-term memory blob, or null if there is none yet"
    )
    behavior: str | None = Field(
        None,
        description="Learned instructions for how to act in this guild, or null if none",
    )
    personality: str | None = Field(
        None,
        description="Who the agent is here and how it wants to be felt about, or null",
    )
    facts: str | None = Field(
        None,
        description="Durable facts about the agent, its setup and the server, or null if none",
    )
    revision: int | None = Field(
        None, description="How many dreams have written the blob, or null"
    )
    updated_at: datetime | None = Field(
        None, description="When the blob was last written, or null"
    )
    memory_enabled: bool = Field(
        description="False when this guild's memory is switched off; the blob "
        "and notes are then withheld"
    )
    notes_since: datetime = Field(
        description="Midnight UTC of the current day — the window the notes "
        "were selected from, decided server-side"
    )
    notes: list[ChatMemoryNoteRead] = Field(
        default_factory=list,
        description="Today's notes, newest first, capped server-side",
    )

    @field_serializer("updated_at", "notes_since")
    def _serialize_datetime(self, value: datetime | None) -> str | None:
        return None if value is None else value.isoformat()


class ChatMemoryNoteCreate(BaseAPIModel):
    """Request body for the ``remember`` tool keeping one thought."""

    channel_id: str = Field(min_length=1, description="Channel the note came from")
    channel_name: str | None = Field(
        None,
        max_length=120,
        description="Channel name, denormalised so the dream never needs Discord",
    )
    content: str = Field(
        min_length=1,
        max_length=MAX_MEMORY_NOTE_CHARS,
        description="The note itself — one thought, first person",
    )
    engagement_id: UUID | None = Field(
        None, description="Soft link to the engagement the note came from"
    )
    about_user_ids: list[str] = Field(
        default_factory=list,
        max_length=200,
        description=(
            "Discord ids the note is about or came from; a note naming anyone "
            "on the blocked-users list is refused with reason 'opted_out'"
        ),
    )


class ChatMemoryNoteSaveResult(BaseAPIModel):
    """Whether the note was kept, and if not, why — never an error.

    A refused save is a normal outcome the agent is told about in plain words
    (``duplicate`` = it already kept this exact thought today, ``daily_cap`` =
    the guild has hit its runaway guard, ``opted_out`` = it is about or from
    someone who opted out of the AI assistant), so this stays a 200.
    """

    saved: bool = Field(description="Whether a note row was written")
    reason: str | None = Field(
        None,
        description="'duplicate', 'daily_cap' or 'opted_out' when saved is false",
    )
    id: UUID | None = Field(None, description="Note id when saved")
    created_at: datetime | None = Field(None, description="When it was kept")

    @field_serializer("created_at")
    def _serialize_created_at(self, value: datetime | None) -> str | None:
        return None if value is None else value.isoformat()


class ProactiveChannelSettingsWrite(BaseAPIModel):
    """Request body for the per-channel proactive-bot settings (upsert)."""

    enabled: bool = Field(
        description="Whether the two-pass proactive bot watches this channel"
    )
    watch_addendum: str = Field(
        "",
        max_length=4000,
        description="Agent-written extension of the watcher wake criteria; "
        "empty means the seed policy alone",
    )
    is_forum: bool | None = Field(
        None,
        description="The channel is a forum switched on as a whole; "
        "omitted keeps the stored mark",
    )
    new_posts_to_agent: bool | None = Field(
        None,
        description="A forum's new posts go straight to the agent, skipping "
        "the watcher; omitted keeps the stored setting",
    )


class ProactiveChannelSettingsRead(BaseAPIModel):
    """Response model for a channel's proactive-bot settings."""

    guild_id: str = Field(description="Discord guild ID")
    channel_id: str = Field(description="Discord channel ID")
    enabled: bool = Field(
        description="Whether the two-pass proactive bot watches this channel"
    )
    watch_addendum: str = Field(
        description="Agent-written extension of the watcher wake criteria"
    )
    is_forum: bool = Field(
        False, description="The channel is a forum switched on as a whole"
    )
    new_posts_to_agent: bool = Field(
        False,
        description="A forum's new posts go straight to the agent, skipping "
        "the watcher",
    )
    created_at: datetime = Field(description="Row creation time")
    updated_at: datetime = Field(description="Row last-update time")


class EnabledProactiveChannelRead(BaseAPIModel):
    """An enabled channel and its channel-specific watch instructions."""

    channel_id: str = Field(description="Discord channel ID")
    watch_addendum: str = Field(
        description="Agent-written extension of the watcher wake criteria"
    )
    is_forum: bool = Field(
        False, description="The channel is a forum switched on as a whole"
    )


class ProactiveRecipePreviewRead(BaseAPIModel):
    """An enabled recipe as the proactive agent's prompt lists it (#267)."""

    id: UUID = Field(description="Recipe id")
    name: str = Field(description="The name the agent opens it by")
    preview: str = Field(
        description="First paragraph, cut to the guild's preview length"
    )
    revision: int = Field(description="Goes up whenever the name or text changes")
    updated_at: datetime = Field(description="Last change")


class ProactiveRecipeListRead(BaseAPIModel):
    """A guild's enabled recipes, previews only."""

    preview_chars: int = Field(description="The guild's preview length")
    recipes: list[ProactiveRecipePreviewRead] = Field(default_factory=list)


class ProactiveRecipeRead(BaseAPIModel):
    """One enabled recipe, whole: what open_recipe returns to the agent."""

    id: UUID = Field(description="Recipe id")
    name: str = Field(description="Recipe name")
    instructions: str = Field(description="The full instructions")
    revision: int = Field(description="Goes up whenever the name or text changes")
    updated_at: datetime = Field(description="Last change")


class ProactiveUsageEntry(BaseAPIModel):
    """One model's token usage inside a single proactive wake."""

    model_id: str = Field(
        max_length=200, description="Wire model id as the bot ran it"
    )
    operation: Literal["watcher", "agent"] = Field(
        description="Which pass of the two-pass bot spent these tokens"
    )
    input_tokens: int = Field(0, ge=0)
    output_tokens: int = Field(0, ge=0)
    cache_read_tokens: int = Field(0, ge=0)
    # Like cache_read_tokens, a subset of input_tokens. Workers from before
    # #188 never send it; Claude's prompt-cache writes are the only ones.
    cache_write_tokens: int = Field(0, ge=0)
    # Each provider request's own counts, which these totals add up. A
    # long-context tier is decided per request, so the server prices each one
    # on its own when they are sent; workers from before #211 never send them,
    # and their totals are priced at the base rate as before.
    requests: Optional[List[RequestTokenUsage]] = Field(
        None, max_length=MAX_METERED_REQUESTS
    )


# Every string the ledger takes from a wake report is an id, a kind or a name
# of ours, never text a member wrote: the patterns refuse anything else.
_LedgerId = Annotated[str, StringConstraints(pattern=r"^[0-9A-Za-z_.:-]{1,64}$")]
_LedgerWord = Annotated[str, StringConstraints(pattern=r"^[0-9A-Za-z_.-]{1,64}$")]


class ProactiveJevDecision(BaseAPIModel):
    """What the watcher decided about one batch of messages (#528)."""

    wake: bool = Field(description="Whether the watcher woke the agent")
    confidence: float | None = Field(
        None, ge=0, le=1, description="The least confident judgment, when known"
    )
    abstained: bool = Field(False, description="Low confidence or a failure")
    failure: _LedgerWord | None = Field(
        None, description="Error class or cause when the classifier failed"
    )
    deterministic: bool = Field(
        False, description="A mention or reply woke it without the classifier"
    )
    provider: _LedgerWord | None = Field(
        None, description="'typesafe' is Jev; 'generative' is a language model"
    )
    judgments: list[_LedgerWord] = Field(
        default_factory=list, max_length=16, description="Judgments that held"
    )
    messages: int = Field(0, ge=0, description="Messages judged in the batch")


class ProactiveWakeDetails(BaseAPIModel):
    """What triggered a proactive wake and what it did, ids and counts only.

    Both rows of a wake send one: the watcher's carries ``decision`` and the
    id of the notification it produced; the agent's carries the triggers and
    the activity. ``wake_id`` is the notification id the agent's wake is
    named by, and ``notification_ids`` hold every notification of the wake,
    so a watcher row meets the agent row it woke on either.
    """

    wake_id: _LedgerId | None = None
    outcome: Literal["completed", "failed"] | None = None
    triggers: list[_LedgerWord] = Field(default_factory=list, max_length=32)
    channel_ids: list[_LedgerId] = Field(default_factory=list, max_length=100)
    notification_ids: list[_LedgerId] = Field(default_factory=list, max_length=100)
    tool_calls: dict[_LedgerWord, int] = Field(default_factory=dict, max_length=64)
    reactions: int | None = Field(None, ge=0)
    memory_edits: int | None = Field(None, ge=0)
    decision: ProactiveJevDecision | None = None

    @field_validator("tool_calls")
    @classmethod
    def _counts_not_negative(cls, value: dict[str, int]) -> dict[str, int]:
        if any(count < 0 for count in value.values()):
            raise ValueError("tool call counts cannot be negative")
        return value

    def ledger_details(self) -> dict:
        """The keys it adds to a ledger row's ``details``: the ones sent."""
        return self.model_dump(include=self.model_fields_set, exclude_none=True)


class ProactiveWakeUsageWrite(BaseAPIModel):
    """Request body recording one proactive wake's spend in the usage ledger."""

    wake_id: str = Field(
        min_length=1,
        max_length=64,
        description="Bot-generated unique id for the wake; replays are no-ops",
    )
    metered_at: datetime = Field(description="When the wake ran")
    passive: bool = Field(description="Whether this was a passive sweep")
    responses: int = Field(ge=0, description="Channel messages the wake sent")
    entries: list[ProactiveUsageEntry] = Field(
        max_length=16, description="Per-model token usage for the wake"
    )
    # Optional: a bot or worker from before #528 never sends it, and a server
    # from before it ignores it.
    # Held as sent and checked against ProactiveWakeDetails by the endpoint,
    # so a malformed one costs the row its details, never the spend report.
    wake: Any = Field(
        None, description="What triggered the wake and what it did (an object)"
    )


class ProactiveWakeUsageRead(BaseAPIModel):
    """How many ledger rows a proactive usage report created."""

    recorded: int = Field(description="Rows written; 0 for a replayed wake")


class ProactiveAgentHistoryWrite(BaseAPIModel):
    """A versioned durable snapshot of one guild agent's model history."""

    schema_version: int = Field(1, ge=1, le=1)
    revision: int = Field(ge=1)
    checksum: str = Field(
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
        description="Lowercase SHA-256 of the canonical serialized history",
    )
    history: list[dict] = Field(
        description="Pydantic-AI model messages serialized as JSON objects"
    )


class ProactiveAgentHistoryRead(ProactiveAgentHistoryWrite):
    """Stored proactive-agent history plus its server update time."""

    guild_id: str = Field(description="Discord guild ID")
    updated_at: datetime = Field(description="When this revision was persisted")
