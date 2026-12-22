"""Alembic env for the main app DB (smarter-dev).

Owns the new-app tables (post-Skrift migration) that live in the `skrift`
schema alongside Skrift's own tables. Skrift's own migrations are managed
separately by the Skrift package and run via `scripts/migrate.py`.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

import smarter_dev.web.models  # noqa: F401  -- registers all models with Base.metadata
from alembic import context
from smarter_dev.shared.config import get_settings
from smarter_dev.shared.database import Base

# Tables this alembic config owns; enforced via `include_object` so each
# migration only touches its own tables.
#
# This tree owns every model in smarter_dev/web/models.py. The `api_keys`
# table NAME belongs to Skrift's own `skrift.api_keys` (created by Skrift core
# migrations) and must never appear here; the legacy model of that name was
# deleted in the decommission phase. Ownership is guarded by
# tests/test_migration_ownership.py.
MAIN_TABLES: frozenset[str] = frozenset({
    "account_deletion_requests",
    "site_identity_fences",
    "site_identity_key",
    "site_identity_states",
    "admin_handlers",
    "advent_of_code_configs",
    "advent_of_code_threads",
    "agent_conversations",
    "agent_messages",
    "audit_log_configs",
    "authoring_pipeline_runs",
    "author_profiles",
    "blog_post_meta",
    "blog_post_tags",
    "bytes_balances",
    "bytes_configs",
    "bytes_transactions",
    "campaign_signups",
    "campaigns",
    "challenge_inputs",
    "challenge_submissions",
    "challenges",
    "channel_handlers",
    "channel_model_overrides",
    "chat_agent_compaction_events",
    "chat_agent_engagements",
    "chat_agent_errors",
    "chat_agent_guild_memory",
    "chat_agent_memory_notes",
    "chat_agent_memory_revisions",
    "chat_agent_turns",
    "chat_bot_blocked_users",
    "chat_bot_blocked_users_revision",
    "chat_bot_opt_ins",
    "chat_bot_purge_requests",
    "chat_catalog_models",
    "chat_settings",
    "chat_spend_limits",
    "chat_spend_reservations",
    "chat_spend_windows",
    "daily_quests",
    "extension_installs",
    "feature_flags",
    "forum_agent_responses",
    "forum_agents",
    "forum_notification_topics",
    "forum_user_subscriptions",
    "guild_handler_memory",
    "guild_rules_configs",
    "handler_runs",
    "help_conversations",
    "member_activity",
    "moderation_actions",
    "moderation_filter_configs",
    "moderation_incident_entries",
    "moderation_incident_links",
    "moderation_incidents",
    "moderation_member_locks",
    "moderation_operations",
    "moderation_outbox",
    "moderation_ownership",
    "moderation_policies",
    "moderation_policy_loads",
    "moderation_policy_revisions",
    "moderation_shadow_decisions",
    "proactive_recipe_settings",
    "proactive_recipes",
    "proactive_scheduled_wakes",
    "proactive_files",
    "quest_inputs",
    "quest_progress",
    "quest_submissions",
    "quests",
    "jam_discord_setups",
    "jam_messages",
    "jam_submissions",
    "jam_team_members",
    "jam_teams",
    "jams",
    "repeating_messages",
    "research_sessions",
    "resource_agent_runs",
    "resource_categories",
    "resource_creators",
    "resource_directories",
    "resource_directory_spine",
    "resource_faqs",
    "resource_sources",
    "resource_tool_sources",
    "resource_tools",
    "scan_service_usage",
    "scan_user_profiles",
    "scheduled_messages",
    "search_result_previews",
    "spam_ring_incidents",
    "squad_memberships",
    "squad_sale_events",
    "squads",
    "sudo_membership_reminders",
    "sudo_memberships",
    "tags",
    "tracked_link_counters",
    "usage_cost_rows",
    "user_profiles",
    "web_chat_attachments",
    "web_chat_compactions",
    "web_chat_conversations",
    "web_chat_documents",
    "web_chat_messages",
    "web_chat_model_changes",
    "web_chat_runtime_events",
    "web_chat_subagents",
    "web_chat_threads",
    "web_chat_turns",
    "web_search_forgotten_keys",
    "web_search_runs",
    "webhook_events_processed",
    "work_dispatches",
})

SCHEMA = "skrift"
# Distinct from Skrift's `alembic_version` so the two migration sets don't trample each other.
VERSION_TABLE = "alembic_version_app"

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

settings = get_settings()
config.set_main_option("sqlalchemy.url", settings.effective_database_url)

target_metadata = Base.metadata


def include_object(obj, name, type_, reflected, compare_to):
    if type_ == "table":
        return name in MAIN_TABLES
    if type_ in ("index", "unique_constraint", "foreign_key_constraint", "column", "check_constraint"):
        parent_table = getattr(obj, "table", None)
        if parent_table is not None and parent_table.name not in MAIN_TABLES:
            return False
    return True


def do_run_migrations(connection: Connection) -> None:
    # SET search_path takes an identifier, not a bind parameter, so it has to be
    # interpolated. SCHEMA is the module constant "skrift" a few lines above and
    # never comes from a request, an environment variable or the database.
    connection.execute(
        text(f"SET search_path TO {SCHEMA}, public")  # nosemgrep: avoid-sqlalchemy-text
    )
    # SET is session-level, so it outlives this commit; committing hands the
    # transaction to alembic, which an autocommit_block (a CONCURRENTLY index
    # build) needs to be able to commit and reopen.
    connection.commit()
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_object=include_object,
        include_schemas=False,
        version_table=VERSION_TABLE,
        version_table_schema=SCHEMA,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    cfg = config.get_section(config.config_ini_section, {})
    cfg["sqlalchemy.url"] = settings.effective_database_url
    connectable = async_engine_from_config(cfg, prefix="sqlalchemy.", poolclass=pool.NullPool)
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        include_object=include_object,
        version_table=VERSION_TABLE,
        version_table_schema=SCHEMA,
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
