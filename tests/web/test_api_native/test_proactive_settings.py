"""Wire-contract tests for the proactive-settings bot API."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

from litestar.testing import TestClient

_GUILD = "123456789012345678"
_CHANNEL = "555000111222333444"


def _url(guild_id: str = _GUILD, channel_id: str = _CHANNEL) -> str:
    return f"/api/guilds/{guild_id}/channels/{channel_id}/proactive-settings"


def _list_url(guild_id: str = _GUILD) -> str:
    return f"/api/guilds/{guild_id}/proactive-settings"


def _history_url(guild_id: str = _GUILD) -> str:
    return f"/api/guilds/{guild_id}/proactive-agent/history"


def _record(**overrides) -> SimpleNamespace:
    fields = {
        "guild_id": _GUILD,
        "channel_id": _CHANNEL,
        "enabled": True,
        "watch_addendum": "wake me when alice posts benchmarks",
        "is_forum": False,
        "created_at": datetime(2026, 8, 17, 12, 0, tzinfo=timezone.utc),
        "updated_at": datetime(2026, 8, 17, 13, 0, tzinfo=timezone.utc),
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


class TestGetProactiveSettings:
    def test_returns_settings(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        proactive_settings_crud_mock.get.return_value = _record()

        response = proactive_settings_client.get(_url())

        assert response.status_code == 200
        body = response.json()
        assert body["enabled"] is True
        assert body["watch_addendum"] == "wake me when alice posts benchmarks"
        assert body["guild_id"] == _GUILD
        assert body["new_posts_to_agent"] is False

    def test_returns_new_posts_to_agent(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        proactive_settings_crud_mock.get.return_value = _record(
            is_forum=True, new_posts_to_agent=True
        )

        body = proactive_settings_client.get(_url()).json()

        assert body["new_posts_to_agent"] is True

    def test_unconfigured_channel_is_404(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        proactive_settings_crud_mock.get.return_value = None

        response = proactive_settings_client.get(_url())

        assert response.status_code == 404
        assert response.json()["detail"]["detail"].startswith(
            "Proactive settings"
        )


class TestListEnabledProactiveSettings:
    def test_returns_enabled_channel_summaries(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        proactive_settings_crud_mock.list_enabled.return_value = [
            _record(),
            _record(
                channel_id="666000111222333444",
                watch_addendum="wake me for deployment failures",
            ),
        ]

        response = proactive_settings_client.get(_list_url())

        assert response.status_code == 200
        assert response.json() == [
            {
                "channel_id": _CHANNEL,
                "watch_addendum": "wake me when alice posts benchmarks",
                "is_forum": False,
            },
            {
                "channel_id": "666000111222333444",
                "watch_addendum": "wake me for deployment failures",
                "is_forum": False,
            },
        ]
        proactive_settings_crud_mock.list_enabled.assert_awaited_once()
        args = proactive_settings_crud_mock.list_enabled.await_args.args
        assert args[1] == _GUILD

    def test_leaves_forum_rows_out_for_a_consumer_that_does_not_ask(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        # A proactive-agent worker from before forums (#248) never asks.
        proactive_settings_crud_mock.list_enabled.return_value = []

        proactive_settings_client.get(_list_url())

        kwargs = proactive_settings_crud_mock.list_enabled.await_args.kwargs
        assert kwargs["include_forums"] is False

    def test_lists_and_marks_forum_rows_for_a_consumer_that_asks(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        proactive_settings_crud_mock.list_enabled.return_value = [
            _record(is_forum=True, watch_addendum="")
        ]

        response = proactive_settings_client.get(_list_url() + "?forums=true")

        kwargs = proactive_settings_crud_mock.list_enabled.await_args.kwargs
        assert kwargs["include_forums"] is True
        assert response.json() == [
            {"channel_id": _CHANNEL, "watch_addendum": "", "is_forum": True}
        ]

    def test_returns_empty_list_when_no_channels_are_enabled(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        proactive_settings_crud_mock.list_enabled.return_value = []

        response = proactive_settings_client.get(_list_url())

        assert response.status_code == 200
        assert response.json() == []


class TestPutProactiveSettings:
    def test_upserts_and_returns_row(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        proactive_settings_crud_mock.upsert.return_value = _record(enabled=False)

        response = proactive_settings_client.put(
            _url(), json={"enabled": False, "watch_addendum": ""}
        )

        assert response.status_code == 200
        assert response.json()["enabled"] is False
        kwargs = proactive_settings_crud_mock.upsert.await_args.kwargs
        assert kwargs["enabled"] is False
        assert kwargs["watch_addendum"] == ""
        assert kwargs["guild_id"] == _GUILD
        assert kwargs["channel_id"] == _CHANNEL
        # Omitted: the stored forum mark is kept (the worker's addendum PUT).
        assert kwargs["is_forum"] is None

    def test_marks_a_whole_forums_row(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        proactive_settings_crud_mock.upsert.return_value = _record(is_forum=True)

        response = proactive_settings_client.put(
            _url(), json={"enabled": True, "watch_addendum": "", "is_forum": True}
        )

        assert response.json()["is_forum"] is True
        assert proactive_settings_crud_mock.upsert.await_args.kwargs["is_forum"] is True

    def test_sends_a_forums_new_posts_straight_to_the_agent(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        proactive_settings_crud_mock.upsert.return_value = _record(
            is_forum=True, new_posts_to_agent=True
        )

        response = proactive_settings_client.put(
            _url(),
            json={"enabled": True, "watch_addendum": "", "new_posts_to_agent": True},
        )

        assert response.json()["new_posts_to_agent"] is True
        kwargs = proactive_settings_crud_mock.upsert.await_args.kwargs
        assert kwargs["new_posts_to_agent"] is True

    def test_omitting_new_posts_to_agent_keeps_it(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        # The worker's watch-addendum PUT (#297) never sends it.
        proactive_settings_crud_mock.upsert.return_value = _record()

        proactive_settings_client.put(
            _url(), json={"enabled": True, "watch_addendum": "x"}
        )

        kwargs = proactive_settings_crud_mock.upsert.await_args.kwargs
        assert kwargs["new_posts_to_agent"] is None

    def test_missing_enabled_is_422(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        response = proactive_settings_client.put(
            _url(), json={"watch_addendum": "x"}
        )
        assert response.status_code == 400 or response.status_code == 422

    def test_oversized_addendum_is_rejected(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        response = proactive_settings_client.put(
            _url(), json={"enabled": True, "watch_addendum": "x" * 4001}
        )
        assert response.status_code in (400, 422)


def _usage_payload(**overrides) -> dict:
    payload = {
        "wake_id": "abc123",
        "metered_at": "2026-08-26T01:00:00Z",
        "passive": False,
        "responses": 1,
        "entries": [
            {
                "model_id": "deepseek/deepseek-v4-flash",
                "operation": "watcher",
                "input_tokens": 1_000_000,
                "output_tokens": 0,
                "cache_read_tokens": 0,
            },
            {
                "model_id": "gemini-4-hydrogen",
                "operation": "agent",
                "input_tokens": 0,
                "output_tokens": 1_000_000,
                "cache_read_tokens": 0,
            },
        ],
    }
    payload.update(overrides)
    return payload


class TestPostProactiveWakeUsage:
    def test_records_priced_rows_per_model(
        self, proactive_settings_client: TestClient, session_mock: AsyncMock
    ):
        session_mock.scalar.return_value = None

        response = proactive_settings_client.post(
            _url() + "/usage", json=_usage_payload()
        )

        assert response.status_code == 200
        assert response.json()["recorded"] == 2
        rows = [call.args[0] for call in session_mock.add.call_args_list]
        by_operation = {row.operation_type: row for row in rows}

        watcher = by_operation["proactive-watcher"]
        assert watcher.operation_key == (
            "proactive:abc123:watcher:deepseek/deepseek-v4-flash"
        )
        assert watcher.product_mode == "discord"
        assert watcher.provider_key == "openrouter"
        assert watcher.catalog_model_key == "deepseek-v4"
        assert watcher.model_id == "deepseek/deepseek-v4-flash"
        assert watcher.input_tokens == 1_000_000
        # 1M input tokens at OpenRouter's DeepSeek V4 Flash rate.
        assert watcher.cost_usd == Decimal("0.0867")
        assert watcher.details == {
            "guild_id": _GUILD,
            "channel_id": _CHANNEL,
            "passive": False,
            "responses": 1,
        }
        assert watcher.metered_at == datetime(
            2026, 8, 26, 1, 0, tzinfo=timezone.utc
        )

        agent = by_operation["proactive-agent"]
        assert agent.provider_key == "google"
        assert agent.catalog_model_key == "gemini-4-hydrogen"
        assert agent.output_tokens == 1_000_000
        # 1M output tokens at Gemini 4 Hydrogen's rate.
        assert agent.cost_usd == Decimal("7.50")

        session_mock.commit.assert_awaited_once()

    def test_claude_cache_writes_are_stored_and_priced(
        self, proactive_settings_client: TestClient, session_mock: AsyncMock
    ):
        # The proactive agent on Opus 5.5 (#188): writes ride in the entry
        # and are priced at the 1-hour rate, inside input_tokens.
        session_mock.scalar.return_value = None
        payload = _usage_payload(
            entries=[
                {
                    "model_id": "claude-opus-5-5",
                    "operation": "agent",
                    "input_tokens": 1_000_000,
                    "output_tokens": 100_000,
                    "cache_read_tokens": 500_000,
                    "cache_write_tokens": 200_000,
                }
            ]
        )

        response = proactive_settings_client.post(_url() + "/usage", json=payload)

        assert response.status_code == 200
        (row,) = [call.args[0] for call in session_mock.add.call_args_list]
        assert row.provider_key == "anthropic"
        assert row.model_id == "claude-opus-5-5"
        assert row.cache_read_tokens == 500_000
        assert row.cache_write_tokens == 200_000
        # 300K at $4 + 500K reads at $0.20 + 200K writes at $8 + 100K out at $20.
        assert row.cost_usd == Decimal("4.90")

    def test_a_generated_image_is_recorded_with_its_cost(
        self, proactive_settings_client: TestClient, session_mock: AsyncMock
    ):
        # The proactive agent's pictures: OpenAI's Images API returns text
        # input tokens and image output tokens; the worker reports them under
        # the image model's id and the ledger prices them at $5 / $30 per 1M.
        session_mock.scalar.return_value = None
        request = {
            "input_tokens": 458,
            "output_tokens": 1132,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
        }
        payload = _usage_payload(
            entries=[
                {
                    "model_id": "gpt-image-2.6-sunburst",
                    "operation": "agent",
                    **request,
                    "requests": [request],
                }
            ]
        )

        response = proactive_settings_client.post(_url() + "/usage", json=payload)

        assert response.status_code == 200
        (row,) = [call.args[0] for call in session_mock.add.call_args_list]
        assert row.provider_key == "openai"
        assert row.model_id == "gpt-image-2.6-sunburst"
        assert row.input_tokens == 458
        assert row.output_tokens == 1132
        assert row.details["guild_id"] == _GUILD
        # 458 text tokens at $5/M + 1,132 image tokens at $30/M.
        assert row.cost_usd == Decimal("0.036250")

    def test_workers_without_cache_writes_still_record(
        self, proactive_settings_client: TestClient, session_mock: AsyncMock
    ):
        session_mock.scalar.return_value = None

        response = proactive_settings_client.post(
            _url() + "/usage", json=_usage_payload()
        )

        assert response.status_code == 200
        rows = [call.args[0] for call in session_mock.add.call_args_list]
        assert {row.cache_write_tokens for row in rows} == {0}

    def test_replayed_wake_records_nothing(
        self, proactive_settings_client: TestClient, session_mock: AsyncMock
    ):
        session_mock.scalar.return_value = SimpleNamespace()

        response = proactive_settings_client.post(
            _url() + "/usage", json=_usage_payload()
        )

        assert response.status_code == 200
        assert response.json()["recorded"] == 0
        session_mock.add.assert_not_called()

    def test_unknown_operation_is_rejected(
        self, proactive_settings_client: TestClient, session_mock: AsyncMock
    ):
        payload = _usage_payload()
        payload["entries"][0]["operation"] = "skim"

        response = proactive_settings_client.post(_url() + "/usage", json=payload)

        assert response.status_code in (400, 422)
        session_mock.add.assert_not_called()

    def test_negative_tokens_are_rejected(
        self, proactive_settings_client: TestClient, session_mock: AsyncMock
    ):
        payload = _usage_payload()
        payload["entries"][0]["input_tokens"] = -5

        response = proactive_settings_client.post(_url() + "/usage", json=payload)

        assert response.status_code in (400, 422)
        session_mock.add.assert_not_called()


def _history_record(**overrides) -> SimpleNamespace:
    fields = {
        "guild_id": _GUILD,
        "schema_version": 1,
        "revision": 7,
        "checksum": "a" * 64,
        "history": [{"kind": "request", "parts": []}],
        "updated_at": datetime(2026, 9, 1, 16, 0, tzinfo=timezone.utc),
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _history_payload(**overrides) -> dict:
    payload = {
        "schema_version": 1,
        "revision": 7,
        "checksum": "a" * 64,
        "history": [{"kind": "request", "parts": []}],
    }
    payload.update(overrides)
    return payload


class TestProactiveAgentHistory:
    def test_get_returns_durable_guild_history(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        proactive_settings_crud_mock.get_history.return_value = _history_record()

        response = proactive_settings_client.get(_history_url())

        assert response.status_code == 200
        assert response.json() == {
            "schema_version": 1,
            "revision": 7,
            "checksum": "a" * 64,
            "history": [{"kind": "request", "parts": []}],
            "guild_id": _GUILD,
            "updated_at": "2026-09-01T16:00:00Z",
        }

    def test_get_returns_404_when_no_durable_history_exists(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        proactive_settings_crud_mock.get_history.return_value = None

        response = proactive_settings_client.get(_history_url())

        assert response.status_code == 404
        assert "Proactive agent history" in response.json()["detail"]["detail"]

    def test_put_persists_a_versioned_snapshot(
        self,
        proactive_settings_client: TestClient,
        proactive_settings_crud_mock,
        session_mock: AsyncMock,
    ):
        proactive_settings_crud_mock.upsert_history.return_value = _history_record()

        response = proactive_settings_client.put(
            _history_url(), json=_history_payload()
        )

        assert response.status_code == 200
        kwargs = proactive_settings_crud_mock.upsert_history.await_args.kwargs
        assert kwargs == {
            "guild_id": _GUILD,
            "schema_version": 1,
            "revision": 7,
            "checksum": "a" * 64,
            "history": [{"kind": "request", "parts": []}],
        }
        session_mock.commit.assert_awaited_once()

    def test_put_rejects_invalid_checksum(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        response = proactive_settings_client.put(
            _history_url(), json=_history_payload(checksum="not-a-sha")
        )

        assert response.status_code in (400, 422)
        proactive_settings_crud_mock.upsert_history.assert_not_awaited()

    def test_put_rejects_zero_revision(
        self, proactive_settings_client: TestClient, proactive_settings_crud_mock
    ):
        response = proactive_settings_client.put(
            _history_url(), json=_history_payload(revision=0)
        )

        assert response.status_code in (400, 422)
        proactive_settings_crud_mock.upsert_history.assert_not_awaited()
