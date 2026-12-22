"""Configuration management using Pydantic Settings."""

from __future__ import annotations

from typing import Any

from dotenv import load_dotenv
from pydantic import AwareDatetime
from pydantic import Field
from pydantic import field_validator
from pydantic import model_validator
from pydantic_settings import BaseSettings
from pydantic_settings import SettingsConfigDict

from smarter_dev.shared.billing_urls import billing_url_origin
from smarter_dev.shared.credentials import get_credential
from smarter_dev.shared.credentials import plain_names_allowed

# ``Settings`` reads ``.env`` into *itself*, but plenty of code reads provider
# credentials straight off the environment instead — ``model_router.build_model_for``
# takes every API key from ``os.getenv``. In a container those come from the
# deployment's secrets and this is a no-op; running from a checkout they only
# ever arrived because importing ``dspy`` pulled in litellm, which calls
# ``load_dotenv()`` at import time. That made local credentials depend on an
# unrelated library being imported first, and it broke the moment the DSPy agents
# stopped being imported eagerly. Load the file here instead, at the seam every
# consumer already goes through, so the dependency is stated rather than lucky.
#
# ``override=False`` (the default) keeps real environment variables authoritative,
# so a deployed process is never shadowed by a stray ``.env``.
load_dotenv()


# Settings field -> credential registry name. get_credential() is the only
# source: in development and tests it also accepts the plain names, so a
# local ``.env`` keeps working; anywhere else a plain env value that
# pydantic-settings read into the field is dropped for the field default.
CREDENTIAL_FIELDS = {
    "discord_bot_token": "discord_bot_token",
    "qubit_bot_token": "qubit_bot_token",
    "api_secret_key": "api_secret_key",
    "bot_api_key": "bot_api_key",
    "media_api_key": "media_api_key",
    "web_session_secret": "web_session_secret",
    "discord_client_secret": "discord_client_secret",
    "resend_api_key": "resend",
    "site_identity_fence_key": "site_identity_fence_key",
    "polar_access_token": "polar_access_token",
    "polar_webhook_secret": "polar_webhook_secret",
}

# Their defaults are public placeholder strings. Outside dev a missing value
# becomes "" (not the default) and the code that signs with it refuses to run
# (``require_nonblank``). Raising while building Settings would crash the
# workloads that never mount these secrets (bot, cron jobs).
REQUIRED_OUTSIDE_DEV = frozenset({"api_secret_key", "web_session_secret"})


class Settings(BaseSettings):
    """Application settings with environment-based configuration."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Environment
    environment: str = Field(default="development", description="Environment name")
    debug: bool = Field(default=False, description="Enable debug mode")
    log_level: str = Field(default="INFO", description="Logging level")
    reload: bool = Field(default=False, description="Enable auto-reload")

    # Database
    database_url: str = Field(
        default="postgresql+asyncpg://smarter_dev:smarter_dev_password@localhost:5432/smarter_dev",
        description="Database connection URL",
    )
    # Redis
    redis_url: str = Field(
        default="redis://:smarter_dev_redis_password@localhost:6379/0",
        description="Redis connection URL",
    )

    # Discord Bot
    discord_bot_token: str = Field(
        default="",
        description="Discord bot token",
    )
    discord_application_id: str = Field(
        default="",
        description="Discord application ID",
    )

    # Qubit, the chat bot's second identity (bot/bot_identities.py). Both
    # empty: one bot, as before. A bad value stops startup, so a rollout keeps
    # the old pods rather than running with half an identity.
    qubit_user_id: str = Field(
        default="",
        pattern=r"^([1-9][0-9]{16,19})?$",
        description="Qubit's Discord user ID; recognised as soon as it is set",
    )
    qubit_switched_at: AwareDatetime | None = Field(
        default=None,
        description=(
            "When chat moved to Qubit, ISO 8601 with a timezone. The existing "
            "bot is addressed only by what predates it"
        ),
    )
    qubit_test_channel_ids: str = Field(
        default="",
        pattern=r"^\s*([1-9][0-9]{16,19}(\s*,\s*[1-9][0-9]{16,19})*)?\s*$",
        description=(
            "Comma-separated channels where chat posts as Qubit before the "
            "cutoff; a thread is listed by its own ID"
        ),
    )
    qubit_bot_token: str = Field(
        default="",
        description="Qubit's Discord bot token; used only to send and for its buttons",
    )

    # Discord Voice Messages
    voice_tts_model: str = Field(
        default="gemini-3.8-flash-tts",
        description="Gemini TTS model for Discord voice messages",
    )
    voice_tts_voice: str = Field(
        default="Kore",
        description="Gemini prebuilt voice name for Discord voice messages",
    )
    voice_tts_sample_rate: int = Field(
        default=24000,
        description="PCM sample rate returned by the configured TTS model",
    )
    voice_tts_channels: int = Field(
        default=1,
        description="PCM channel count returned by the configured TTS model",
    )
    voice_tts_sample_width: int = Field(
        default=2,
        description="PCM sample width in bytes returned by the configured TTS model",
    )
    voice_max_input_chars: int = Field(
        default=800,
        description="Maximum response characters sent to TTS for one voice message",
    )
    voice_words_per_minute: int = Field(
        default=150,
        description="Estimated spoken words per minute for voice response budgeting",
    )
    voice_max_duration_seconds: int = Field(
        default=30,
        description="Target maximum spoken duration for one voice response",
    )
    voice_opus_bitrate: str = Field(
        default="48k",
        description="Opus bitrate used when encoding Discord voice messages",
    )

    # Bot health-check HTTP server port (override locally to avoid conflicts)
    bot_health_port: int = Field(
        default=8080,
        description="Port for the bot's health-check HTTP server",
    )

    # Agentic handler system
    handlers_enabled: bool = Field(
        default=True,
        description="Master kill switch for the agentic handler system",
    )
    handler_author_model: str = Field(
        default="claude-haiku-5-5",
        description="Model that writes handler scripts from a description "
        "(Claude Haiku 5.5)",
    )
    handler_judge_model: str = Field(
        default="claude-haiku-5-5",
        description="Model that reviews candidate handler scripts (Claude Haiku 5.5)",
    )
    handler_admin_author_model: str = Field(
        default="claude-opus-5-6",
        description="Model that writes ADMIN handler scripts, first draft and fix "
        "round (Claude Opus 5.6 at high reasoning effort). Admin scripts carry "
        "moderation powers, so they get a stronger author than the member tier.",
    )
    handler_admin_judge_model: str = Field(
        default="claude-opus-5-6",
        description="Primary judge for ADMIN handler scripts (Claude Opus 5.6)",
    )
    handler_admin_second_judge_model: str = Field(
        default="claude-opus-5-6",
        description="Second judge for ADMIN handlers. Both judges review in "
        "parallel and either rejection blocks install; a second judge naming the "
        "same model as the primary is dropped, so the default panel is Claude Opus 5.6 "
        "alone. Empty string disables the second judge.",
    )

    # API
    api_secret_key: str = Field(
        default="dev-secret-key-change-in-production",
        description="API secret key for authentication",
    )
    api_base_url: str = Field(
        default="http://localhost:8000/api",
        description="Base URL for API endpoints",
    )

    # Bot API Authentication
    bot_api_key: str = Field(
        default="",
        description=(
            "Secure API key for the bot to authenticate with the web API "
            "(a Skrift-native 'sk_' key; see "
            "docs/v2/legacy-sunset/runbooks/01-rotate-bot-key.md)."
        ),
    )

    # Internal media service (LaTeX rendering, audio transcode, image cards)
    media_service_url: str = Field(
        default="",
        description="Base URL of the internal media service, no trailing slash",
    )
    media_api_key: str = Field(
        default="",
        description="Shared bearer token for the internal media service",
    )
    media_request_timeout_seconds: float = Field(
        default=15.0,
        description="Total timeout for one media-service call, in seconds",
    )

    # Web Application
    web_session_secret: str = Field(
        default="dev-session-secret-change-in-production",
        description="Web session secret key",
    )
    web_host: str = Field(
        default="0.0.0.0",
        description="Web server host",
    )
    web_port: int = Field(
        default=8000,
        description="Web server port",
    )

    # Testing
    test_database_url: str | None = Field(
        default=None,
        description="Test database connection URL",
    )
    test_redis_url: str | None = Field(
        default=None,
        description="Test Redis connection URL",
    )

    # Admin Interface (Discord OAuth only)

    # Discord OAuth (for admin interface)
    discord_client_id: str | None = Field(
        default=None,
        alias="discord_application_id",
        description="Discord OAuth client ID (same as application ID)",
    )
    discord_client_secret: str | None = Field(
        default=None,
        alias="discord_application_secret",
        description="Discord OAuth client secret",
    )

    # Monitoring and Logging
    sentry_dsn: str | None = Field(
        default=None,
        description="Sentry DSN for error tracking",
    )
    log_file: str | None = Field(
        default=None,
        description="Log file path",
    )

    # Email (Resend)
    resend_api_key: str | None = Field(
        default=None,
        description="Resend API key for transactional email",
    )
    site_base_url: str = Field(
        default="http://localhost:8000",
        description="Public base URL for canonical, OG and policy links",
    )
    site_identity_fence_key: str | None = Field(
        default=None,
        min_length=32,
        description="Stable secret key for irreversible account deletion UUID fences",
    )
    site_billing_allowed_origins: list[str] | None = Field(
        default=None,
        description=(
            "Exact HTTP(S) origins accepted by the site billing API for return URLs. "
            "Unset uses SITE_BASE_URL's origin; an explicit empty list denies all returns."
        ),
    )

    @field_validator("site_billing_allowed_origins")
    @classmethod
    def validate_site_billing_allowed_origins(
        cls, values: list[str] | None
    ) -> list[str] | None:
        if values is not None:
            for value in values:
                billing_url_origin(value, origin_only=True)
        return values

    admin_base_url: str = Field(
        default="http://localhost:8000",
        description="Base URL for Python-owned auth, account and admin routes",
    )

    # Analytics
    google_analytics_id: str | None = Field(
        default=None,
        description="Google Analytics Measurement ID (G-XXXXXXXXXX)",
    )

    # Polar / sudo membership billing
    # The offering catalog (products, prices, perks) lives in Polar — see
    # smarter_dev.web.billing.catalog. Only the access token, webhook signing
    # secret, and environment are configured here; product IDs are discovered
    # from the API.
    polar_access_token: str | None = Field(
        default=None,
        description="Polar organization access token (polar_oat_xxx)",
    )
    polar_webhook_secret: str | None = Field(
        default=None,
        description="Polar webhook signing secret (standard-webhooks base64 secret)",
    )
    polar_server: str = Field(
        default="production",
        description="Polar API environment: 'production' or 'sandbox'",
    )
    polar_organization_id: str | None = Field(
        default=None,
        description=(
            "Polar organization id. Optional — an organization access token is "
            "already org-scoped; only needed when seeding with a token that can "
            "see multiple organizations."
        ),
    )

    # NOTE: Sudo Discord projection IDs (guild + base + offering roles) live
    # on the Polar Product metadata, not in settings. Seed via
    # ``scripts/seed_polar_catalog.py`` and consume via
    # ``smarter_dev.web.billing.catalog.get_discord_config``.

    # Quests
    quest_timezone: str = Field(
        default="UTC",
        description="Timezone for quest date calculations (e.g., America/Chicago)",
    )

    # Rate Limiting
    rate_limit_enabled: bool = Field(
        default=True,
        description="Enable rate limiting",
    )
    rate_limit_requests: int = Field(
        default=100,
        description="Rate limit requests per window",
    )
    rate_limit_window: int = Field(
        default=60,
        description="Rate limit window in seconds",
    )

    # Security Settings
    api_docs_enabled: bool = Field(
        default=True,
        description="Enable API documentation endpoints (disable in production)",
    )
    api_docs_require_auth: bool = Field(
        default=True,
        description="Require authentication for API documentation access",
    )
    security_headers_enabled: bool = Field(
        default=True,
        description="Enable security headers middleware",
    )
    verbose_errors_enabled: bool = Field(
        default=True,
        description="Enable verbose error messages (disable in production)",
    )

    @model_validator(mode="after")
    def _apply_credentials(self) -> Settings:
        for field, logical in CREDENTIAL_FIELDS.items():
            value = get_credential(logical)
            if value is not None:
                setattr(self, field, value)
            elif not plain_names_allowed():
                default = type(self).model_fields[field].get_default()
                # These two defaults are public placeholder strings; outside dev
                # they must not stand in for a missing secret.
                setattr(self, field, "" if field in REQUIRED_OUTSIDE_DEV else default)
        return self

    @field_validator("qubit_switched_at", mode="before")
    @classmethod
    def blank_cutoff_is_unset(cls, value: Any) -> Any:
        return None if value == "" else value

    @model_validator(mode="after")
    def cutoff_needs_qubit(self) -> Settings:
        if self.qubit_switched_at is not None and not self.qubit_user_id:
            raise ValueError("QUBIT_SWITCHED_AT needs QUBIT_USER_ID")
        if self.qubit_test_channels and not self.qubit_user_id:
            raise ValueError("QUBIT_TEST_CHANNEL_IDS needs QUBIT_USER_ID")
        return self

    @property
    def qubit_test_channels(self) -> frozenset[str]:
        return frozenset(self.qubit_test_channel_ids.replace(",", " ").split())

    @field_validator("environment")
    @classmethod
    def validate_environment(cls, v: str) -> str:
        """Validate environment value."""
        valid_environments = {"development", "testing", "production"}
        if v not in valid_environments:
            raise ValueError(f"Environment must be one of: {valid_environments}")
        return v

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        """Validate log level."""
        valid_levels = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        v = v.upper()
        if v not in valid_levels:
            raise ValueError(f"Log level must be one of: {valid_levels}")
        return v

    @field_validator("discord_bot_token")
    @classmethod
    def validate_discord_bot_token(cls, v: str) -> str:
        """Validate Discord bot token."""
        # In Pydantic V2, cross-field validation is more complex
        # For now, just validate non-empty for production use
        # The environment-specific validation can be done at runtime
        return v

    @field_validator("discord_application_id")
    @classmethod
    def validate_discord_application_id(cls, v: str) -> str:
        """Validate Discord application ID."""
        # In Pydantic V2, cross-field validation is more complex
        # For now, just validate format if needed
        # The environment-specific validation can be done at runtime
        return v

    @property
    def is_development(self) -> bool:
        """Check if running in development environment."""
        return self.environment == "development"

    @property
    def is_testing(self) -> bool:
        """Check if running in testing environment."""
        return self.environment == "testing"

    @property
    def is_production(self) -> bool:
        """Check if running in production environment."""
        return self.environment == "production"

    @property
    def effective_database_url(self) -> str:
        """Get the effective database URL based on environment."""
        if self.is_testing and self.test_database_url:
            return self.test_database_url
        return self.database_url

    @property
    def effective_redis_url(self) -> str:
        """Get the effective Redis URL based on environment."""
        if self.is_testing and self.test_redis_url:
            return self.test_redis_url
        return self.redis_url


# Global settings instance
settings = Settings()


def get_settings() -> Settings:
    """Get the global settings instance."""
    return settings


def override_settings(**kwargs) -> Settings:
    """Create a settings instance with overrides (useful for testing)."""
    return Settings(**kwargs)

