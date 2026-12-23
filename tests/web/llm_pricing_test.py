"""Tests for LLM cost calculation, especially DigitalOcean-served models.

genai-prices has no DigitalOcean provider, so DO models are priced from a
local rate table (DO serverless-inference rates, July 2026). These tests pin
the exact Decimal math so a silent pricing regression cannot reappear.
"""

from __future__ import annotations

import datetime
import logging
from decimal import Decimal

import pytest
from genai_prices.data_snapshot import find_provider_by_id

from smarter_dev.shared.model_catalog import MODEL_CATALOG
from smarter_dev.shared.model_catalog import get_model
from smarter_dev.web import llm_pricing
from smarter_dev.web.chat.runtime import request_estimate_usd
from smarter_dev.web.chat.usage import usage_cost
from smarter_dev.web.llm_pricing import calc_cost
from smarter_dev.web.llm_pricing import calc_session_cost
from smarter_dev.web.llm_pricing import long_context_tier
from smarter_dev.web.llm_pricing import price_rates_for_model


class TestDigitalOceanPricing:
    def test_kimi_k26_input_and_output_rates(self):
        # 1M input @ $0.76 + 1M output @ $3.20
        assert calc_cost(1_000_000, 1_000_000, "kimi-k2.6") == Decimal("3.96")

    def test_deepseek_4_flash_rates(self):
        assert calc_cost(1_000_000, 1_000_000, "deepseek-4-flash") == Decimal("0.336")

    def test_gemma_4_rates(self):
        assert calc_cost(1_000_000, 1_000_000, "gemma-4-31B-it") == Decimal("0.68")

    def test_gemini_flash_promotional_rates(self):
        # 3.6, 3.7 and 3.8 Flash share $0.75/$3.75 through 2026-12-31, reverting
        # to $1.50/$7.50 on 2027-01-01. The $1.50/$7.50 recorded before that
        # cut was Google's actual rate until they announced the 50% cut on
        # 2026-08-13; 3.8 Flash shipped into the same promotional tier.
        assert calc_cost(1_000_000, 1_000_000, "gemini-3.6-flash") == Decimal("4.50")
        assert calc_cost(1_000_000, 1_000_000, "gemini-3.7-flash") == Decimal("4.50")
        assert calc_cost(1_000_000, 1_000_000, "gemini-3.8-flash") == Decimal("4.50")

    def test_gemini_3_8_flash_cache_reads_price_at_the_flash_rate(self):
        # The proactive agent runs a long, heavily cached context, so the
        # cache-read leg is the one that dominates its bill. Cache-read tokens
        # are a subset of the input total, so a fully cached 1M-token prompt
        # bills the $0.075 cached rate and nothing at the $0.75 input rate.
        assert calc_cost(1_000_000, 0, "gemini-3.8-flash", 1_000_000) == Decimal(
            "0.075"
        )

    def test_gemini_3_flash_preview_still_prices_after_leaving_the_catalog(self):
        # The resources agent and blogging scout/research agents still pin this
        # wire id directly, so it must keep costing — it is live, not historical.
        #
        # $3.50 rather than the $0.15/$0.60 this module patches in: genai-prices
        # already ships a matching entry, and _patch_provider APPENDS, so the
        # snapshot's own $0.50/$3.00 is found first and our patch never applies.
        # Asserted as-is to pin the real behaviour rather than the intended one.
        assert calc_cost(1_000_000, 1_000_000, "gemini-3-flash-preview") == Decimal(
            "3.50"
        )

    def test_qwen_35_rates(self):
        # DO cut this from $0.385/$2.45 after the table was first written;
        # re-read from their pricing page on 2026-08-13.
        assert calc_cost(1_000_000, 1_000_000, "qwen3.5-397b-a17b") == Decimal("2.227")

    def test_small_token_counts_stay_exact_decimal(self):
        # 110 input + 45 output on kimi-k2.6:
        # (110 * 0.76 + 45 * 3.20) / 1_000_000
        cost = calc_cost(110, 45, "kimi-k2.6")
        assert cost == Decimal("110") * Decimal("0.76") / Decimal("1000000") + Decimal(
            "45"
        ) * Decimal("3.20") / Decimal("1000000")
        assert isinstance(cost, Decimal)

    def test_digitalocean_prefixed_name_also_resolves(self):
        assert calc_cost(1_000_000, 0, "digitalocean:kimi-k2.6") == Decimal("0.76")

    def test_cached_reads_bill_at_caching_rate_not_input_rate(self):
        # Providers report cache tokens as a SUBSET of input_tokens. 1M input
        # of which 600k were cached reads on kimi-k2.6:
        # 400k @ $0.76 + 600k @ $0.19 per Mtok.
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=600_000,
            cache_write_tokens=0,
            model_name="kimi-k2.6",
        )
        assert cost == Decimal("0.418")

    def test_cache_tokens_without_caching_rate_bill_as_input(self):
        # gemma-4 has no prompt-caching tier on DO; the cached portion bills
        # at the plain input rate, so the split changes nothing.
        cost = calc_session_cost(
            input_tokens=2_000_000,
            output_tokens=0,
            cache_read_tokens=1_000_000,
            cache_write_tokens=1_000_000,
            model_name="gemma-4-31B-it",
        )
        assert cost == Decimal("0.36")

    def test_cache_tokens_exceeding_input_clamp_uncached_to_zero(self):
        # Defensive: a provider reporting cache reads without folding them
        # into input_tokens must not produce a negative uncached share.
        cost = calc_session_cost(
            input_tokens=0,
            output_tokens=0,
            cache_read_tokens=1_000_000,
            cache_write_tokens=0,
            model_name="kimi-k2.6",
        )
        assert cost == Decimal("0.19")

    def test_calc_cost_accepts_cache_token_split(self):
        cost = calc_cost(
            1_000_000,
            0,
            "kimi-k2.6",
            cache_read_tokens=600_000,
        )
        assert cost == Decimal("0.418")


class TestOpenRouterPricing:
    def test_laguna_s_rates(self):
        assert calc_cost(1_000_000, 1_000_000, "poolside/laguna-s-2.1") == Decimal(
            "0.30"
        )

    def test_laguna_xs_rates(self):
        assert calc_cost(1_000_000, 1_000_000, "poolside/laguna-xs-2.1") == Decimal(
            "0.18"
        )

    def test_laguna_cache_rate(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=600_000,
            cache_write_tokens=0,
            model_name="openrouter:poolside/laguna-xs-2.1",
        )
        assert cost == Decimal("0.042")

    def test_luna_openrouter_rates(self):
        # Luna moved to OpenRouter 2026-08-06: $0.10/M in + $0.60/M out,
        # half the direct-OpenAI rate.
        assert calc_cost(1_000_000, 1_000_000, "openai/gpt-5.6-luna") == Decimal(
            "0.70"
        )

    def test_luna_openrouter_cache_read_and_write_rates(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=800_000,
            cache_write_tokens=100_000,
            model_name="openrouter:openai/gpt-5.6-luna",
        )
        # 100k fresh @ $0.10 + 800k read @ $0.01 + 100k write @ $0.125.
        assert cost == Decimal("0.0305")

    def test_grok_4_5_rates(self):
        # Retired 2026-08-13; rows written while it was selectable still price.
        assert calc_cost(1_000_000, 1_000_000, "x-ai/grok-4.5") == Decimal("8.00")

    def test_grok_4_5_cache_rate(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=600_000,
            cache_write_tokens=0,
            model_name="openrouter:x-ai/grok-4.5",
        )
        # 400K uncached at $2/M + 600K cached reads at $0.30/M.
        assert cost == Decimal("0.98")

    def test_grok_4_6_rates(self):
        # Retired for 4.7 on 2026-09-24; rows written while it served still price.
        assert calc_cost(1_000_000, 1_000_000, "x-ai/grok-4.6") == Decimal("8.00")

    def test_grok_4_6_cache_rate(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=600_000,
            cache_write_tokens=0,
            model_name="openrouter:x-ai/grok-4.6",
        )
        # 400K uncached at $2/M + 600K cached reads at $0.50/M — 4.6 reads
        # cost more than 4.5's $0.30.
        assert cost == Decimal("1.10")

    def test_grok_4_7_rates(self):
        # 4.7 replaced 4.6 on 2026-09-24 at $1.60/$4.80 per M.
        assert calc_cost(1_000_000, 1_000_000, "x-ai/grok-4.7") == Decimal("6.40")

    def test_grok_4_7_cache_rate(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=600_000,
            cache_write_tokens=0,
            model_name="openrouter:x-ai/grok-4.7",
        )
        # 400K uncached at $1.60/M + 600K cached reads at $0.40/M.
        assert cost == Decimal("0.88")

    def test_claude_sonnet_5_5_rates(self):
        # OpenRouter quotes $2/$10 per M on every endpoint (2026-09-28).
        assert calc_cost(
            1_000_000, 1_000_000, "openrouter:anthropic/claude-sonnet-5.5"
        ) == Decimal("12.00")

    def test_claude_sonnet_5_5_cache_rates(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=500_000,
            cache_write_tokens=200_000,
            model_name="openrouter:anthropic/claude-sonnet-5.5",
        )
        # 300K uncached at $2/M + 500K reads at $0.20/M + 200K five-minute
        # writes at $2.50/M.
        assert cost == Decimal("1.20")

    def test_claude_sonnet_5_5_has_no_long_context_tier(self, caplog):
        # Full 1M context at standard pricing: a 900K request is base rate.
        with caplog.at_level(logging.WARNING, logger="smarter_dev.web.llm_pricing"):
            cost = calc_cost(
                900_000,
                0,
                "openrouter:anthropic/claude-sonnet-5.5",
                per_request=True,
            )
        assert cost == Decimal("1.80")
        assert "priced at the base rate" not in caplog.text

    def test_claude_haiku_5_5_rates(self):
        # Anthropic's base tier (2026-10-07): $0.10/$0.50 per M.
        assert calc_cost(
            1_000_000, 1_000_000, "openrouter:anthropic/claude-haiku-5.5"
        ) == Decimal("0.60")

    def test_claude_haiku_5_5_cache_rates(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=500_000,
            cache_write_tokens=200_000,
            model_name="openrouter:anthropic/claude-haiku-5.5",
        )
        # 300K uncached at $0.10/M + 500K reads at $0.01/M + 200K five-minute
        # writes at $0.125/M.
        assert cost == Decimal("0.06")

    def test_claude_haiku_5_5_prices_its_catalog_entry(self):
        rates = price_rates_for_model(get_model("claude-haiku-5-5"))
        assert rates.input_mtok == Decimal("0.10")
        assert rates.output_mtok == Decimal("0.50")

    def test_mistral_large_4_rates(self):
        # OpenRouter bills $0.70/$2.10 per M (2026-12-23).
        assert calc_cost(
            1_000_000, 1_000_000, "openrouter:mistralai/mistral-large-4-0"
        ) == Decimal("2.80")

    def test_mistral_large_4_cache_rate(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=500_000,
            cache_write_tokens=0,
            model_name="openrouter:mistralai/mistral-large-4-0",
        )
        # 500K uncached at $0.70/M + 500K cached reads at $0.07/M.
        assert cost == Decimal("0.385")

    def test_deepseek_v4_pro_rates(self):
        # The routing ceiling, $0.90/$1.70 per M (2026-12-23).
        assert calc_cost(
            1_000_000, 1_000_000, "openrouter:deepseek/deepseek-v4-pro"
        ) == Decimal("2.60")

    def test_mistral_large_4_has_no_long_context_tier(self, caplog):
        with caplog.at_level(logging.WARNING, logger="smarter_dev.web.llm_pricing"):
            cost = calc_cost(
                500_000,
                0,
                "openrouter:mistralai/mistral-large-4-0",
                per_request=True,
            )
        assert cost == Decimal("0.35")
        assert "priced at the base rate" not in caplog.text

    def test_author_precision_routes_priced_at_their_measured_endpoint(self):
        # Moved off Zen/DO on 2026-08-13. Rates are measured from what actually
        # served a sample, not quoted from the endpoint we would prefer —
        # OpenRouter load-balances across the whole eligible pool.
        assert calc_cost(1_000_000, 1_000_000, "google/gemma-4-31b-it") == Decimal(
            "0.48"
        )
        assert calc_cost(1_000_000, 1_000_000, "qwen/qwen3.6-plus") == Decimal("2.275")
        assert calc_cost(1_000_000, 1_000_000, "z-ai/glm-5.2") == Decimal("3.074")
        assert calc_cost(
            1_000_000, 1_000_000, "deepseek/deepseek-v4-flash"
        ) == Decimal("0.26")

    def test_deepseek_move_beats_zen_on_every_axis(self):
        # The move is a win even though routing never reaches the authors' own
        # endpoint: streamlake/fp8 is cheaper than Zen on input, output AND
        # cache — the axis a summarizer actually spends on.
        moved = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=1_000_000,
            cache_write_tokens=0,
            model_name="openrouter:deepseek/deepseek-v4-flash",
        )
        zen = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=1_000_000,
            cache_write_tokens=0,
            model_name="opencode_zen:deepseek-v4-flash",
        )
        assert moved == Decimal("0.0173")
        assert zen == Decimal("0.028")
        assert moved < zen

    def test_retired_zen_and_do_ids_still_price_for_historical_rows(self):
        # The models moved; rows written before the move carry the old wire ids
        # and must keep costing at the rate they actually ran under.
        assert calc_cost(1_000_000, 1_000_000, "deepseek-v4-flash") == Decimal("0.42")
        assert calc_cost(1_000_000, 1_000_000, "qwen3.6-plus") == Decimal("3.50")
        assert calc_cost(1_000_000, 1_000_000, "gemma-4-31B-it") == Decimal("0.68")

    def test_qwen3_8_rates(self):
        assert calc_cost(1_000_000, 1_000_000, "qwen/qwen3.8-2.4t-a95b") == Decimal(
            "8.00"
        )

    def test_qwen3_8_cache_rate(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=600_000,
            cache_write_tokens=0,
            model_name="openrouter:qwen/qwen3.8-2.4t-a95b",
        )
        # 400K uncached at $2/M + 600K cached reads at $0.20/M.
        assert cost == Decimal("0.92")


class TestKimiAndMiniMaxOnOpenRouter:
    """Authors-first routing at the authors' rate, so these match the old Zen rows."""

    def test_kimi_k3_rates(self):
        assert calc_cost(1_000_000, 1_000_000, "moonshotai/kimi-k3") == Decimal(
            "18.00"
        )

    def test_minimax_m3_rates(self):
        assert calc_cost(1_000_000, 1_000_000, "minimax/minimax-m3") == Decimal(
            "1.50"
        )

    def test_minimax_cache_read_rate(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=600_000,
            cache_write_tokens=0,
            model_name="openrouter:minimax/minimax-m3",
        )
        # 400k fresh @ $0.30 + 600k cached @ $0.06, the same as Zen charged.
        assert cost == Decimal("0.156")


class TestOpenCodeZenPricing:
    """Historical Zen rates, and the one wire id that collides with DO's table."""

    def test_kimi_k3_rates(self):
        assert calc_cost(1_000_000, 1_000_000, "kimi-k3") == Decimal("18.00")

    def test_minimax_m3_rates(self):
        assert calc_cost(1_000_000, 1_000_000, "minimax-m3") == Decimal("1.50")

    def test_qwen36_plus_rates(self):
        assert calc_cost(1_000_000, 1_000_000, "qwen3.6-plus") == Decimal("3.50")

    def test_deepseek_v4_flash_rates(self):
        # Zen's id, distinct from DO's "deepseek-4-flash" at $0.336/M pair.
        assert calc_cost(1_000_000, 1_000_000, "deepseek-v4-flash") == Decimal("0.42")

    def test_laguna_s_free_tier_costs_nothing(self):
        assert calc_cost(1_000_000, 1_000_000, "laguna-s-2.1-free") == Decimal("0")

    def test_glm_52_prices_at_zen_rates_not_digital_ocean(self):
        # "glm-5.2" is the SAME wire id on both providers at different rates,
        # and stored names are flat, so the lookup order decides. GLM runs only
        # on Zen now, so Zen wins: $1.40 in / $4.40 out, not DO's $1.05 in.
        # Pre-move GLM rows re-price at this rate too — the accepted cost of
        # pricing live traffic correctly.
        assert calc_cost(1_000_000, 0, "glm-5.2") == Decimal("1.40")
        assert calc_cost(0, 1_000_000, "glm-5.2") == Decimal("4.40")

    def test_zen_cache_read_rate(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=600_000,
            cache_write_tokens=0,
            model_name="opencode_zen:minimax-m3",
        )
        # Cache reads are a SUBSET of input: 400k fresh @ $0.30 + 600k cached
        # @ $0.06 = 0.12 + 0.036.
        assert cost == Decimal("0.156")


class TestTypeSafePricing:
    """Jev bills $0.042/M input and nothing for output (#101)."""

    def test_jev_rates(self):
        assert calc_cost(1_000_000, 1_000_000, "jev-1.13.0") == Decimal("0.042")

    def test_prefixed_and_bare_ids_price_the_same(self):
        # The watcher reports the prefixed id; its ledger rows keep the bare one.
        assert calc_cost(924_157, 20_244, "typesafe:jev-1.13.0") == Decimal(
            "0.038814594"
        )
        assert calc_cost(924_157, 20_244, "jev-1.13.0") == Decimal("0.038814594")

    def test_jev_has_no_cache_discount(self):
        assert calc_cost(1_000_000, 0, "jev-1.13.0", 600_000) == Decimal("0.042")

    def test_jev_is_not_a_zero_cost_fallback(self, caplog):
        with caplog.at_level(logging.WARNING, logger="smarter_dev.web.llm_pricing"):
            calc_cost(1_000, 0, "typesafe:jev-1.13.0")
        assert "No pricing found" not in caplog.text

    def test_current_jev_is_1_16_0(self):
        assert llm_pricing.JEV_MODEL_ID == "jev-1.16.0"

    def test_jev_1_16_bills_the_standard_rate_not_the_2026_offer(self):
        # TypeSafe's 50% introductory offer ($0.021/M) ends 2026-12-31; the
        # ledger records list price, as for every other provider.
        assert calc_cost(1_000_000, 1_000_000, "jev-1.16.0") == Decimal("0.042")
        assert calc_cost(924_157, 20_244, "typesafe:jev-1.16.0") == Decimal(
            "0.038814594"
        )

    def test_jev_1_13_rows_keep_their_price_after_the_upgrade(self):
        assert calc_cost(924_157, 20_244, "jev-1.13.0") == Decimal("0.038814594")

    def test_search_modules_read_the_rate_from_here(self):
        from smarter_dev.web.web_search import address
        from smarter_dev.web.web_search import ranking

        rate = float(llm_pricing.JEV_INPUT_PRICE_PER_MILLION_USD)
        assert ranking.INPUT_PRICE_PER_MILLION_USD == rate == 0.042
        assert address.INPUT_PRICE_PER_MILLION_USD == rate

    def test_table_agrees_with_the_library(self):
        # genai-prices has priced Jev itself since 0.1.13. The local table
        # stays because the search modules read the rate from it; this keeps
        # the two from drifting apart.
        # The pinned genai-prices predates jev-1.16.0, so only the local table
        # prices it; every id the library does know must still agree.
        library = find_provider_by_id(llm_pricing._snapshot.providers, "typesafe")
        known_to_library = {
            model_id: price
            for model_id, price in llm_pricing._TYPESAFE_PRICES.items()
            if library.find_model(model_id) is not None
        }
        assert "jev-1.13.0" in known_to_library
        assert set(llm_pricing._TYPESAFE_PRICES) - set(known_to_library) <= {
            llm_pricing.JEV_MODEL_ID
        }
        for model_id, price in known_to_library.items():
            entry = library.find_model(model_id)
            assert entry.prices.input_mtok == price.input_mtok, model_id
            assert not entry.prices.output_mtok, model_id


class TestAnthropicDirectPricing:
    """Direct Claude pricing, including historical Opus usage.

    Rates from https://platform.claude.com/docs/en/about-claude/pricing.
    Cache tokens are a subset of input_tokens, and every write is priced at
    the 1-hour rate because every breakpoint model_router sends is 1-hour.
    """

    @pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-opus-5-6"])
    def test_opus_rates(self, model):
        assert calc_cost(1_000_000, 0, model) == Decimal("4.00")
        assert calc_cost(0, 1_000_000, f"anthropic:{model}") == Decimal("20.00")
        assert long_context_tier(model, 900_000) is None
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=500_000,
            cache_write_tokens=200_000,
            model_name=model,
        )
        # 300K uncached at $4 + 500K reads at $0.20 + 200K 1-hour writes at $8.
        assert cost == Decimal("2.90")

    def test_sonnet_5_5_cache_rates(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=500_000,
            cache_write_tokens=200_000,
            model_name="anthropic:claude-sonnet-5-5",
        )
        # 300K at $2 + 500K reads at $0.10 + 200K writes at $4 + 1M out at $10.
        assert cost == Decimal("11.45")

    def test_haiku_5_5_cache_rates(self):
        cost = calc_session_cost(
            input_tokens=90_000,
            output_tokens=10_000,
            cache_read_tokens=50_000,
            cache_write_tokens=20_000,
            model_name="anthropic:claude-haiku-5-5",
        )
        # 20K at $0.10 + 50K reads at $0.01 + 20K writes at $0.20 + 10K out
        # at $0.50.
        assert cost == Decimal("0.0115")

    def test_haiku_5_5_prompt_over_100k_is_5x_everything(self):
        cost = calc_session_cost(
            input_tokens=300_000,
            output_tokens=1_000,
            cache_read_tokens=100_000,
            cache_write_tokens=100_000,
            model_name="anthropic:claude-haiku-5-5",
            per_request=True,
        )
        # 100K @ $0.50 + 100K reads @ $0.05 + 100K writes @ $1 + 1K out @ $2.50.
        assert cost == Decimal("0.1575")

    def test_haiku_5_5_tier_starts_over_100000_tokens(self):
        # "over 100,000 tokens", where OpenRouter's override began at 100000.
        assert long_context_tier("claude-haiku-5-5", 100_000) is None
        assert long_context_tier("anthropic:claude-haiku-5-5", 100_001) is not None
        assert long_context_tier("claude-sonnet-5-5", 900_000) is None

    def test_catalog_entries_price_direct(self):
        sonnet = price_rates_for_model(get_model("claude-sonnet-5-5"))
        assert (sonnet.input_mtok, sonnet.cache_read_mtok, sonnet.cache_write_mtok) == (
            Decimal("2.00"),
            Decimal("0.10"),
            Decimal("4.00"),
        )
        haiku = price_rates_for_model(get_model("claude-haiku-5-5"))
        assert haiku.cache_write_mtok == Decimal("0.20")

    def test_rows_from_before_the_move_keep_openrouter_rates(self):
        assert calc_cost(
            0, 0, "anthropic/claude-sonnet-5.5", cache_read_tokens=0
        ) == Decimal("0")
        assert calc_session_cost(
            1_000_000, 0, 1_000_000, 0, "anthropic/claude-sonnet-5.5"
        ) == Decimal("0.20")

    def test_cache_write_rate_matches_the_router_ttl(self):
        from smarter_dev.shared.model_router import ANTHROPIC_CACHE_SETTINGS

        assert set(ANTHROPIC_CACHE_SETTINGS.values()) == {"1h"}
        for model_id, price in llm_pricing._ANTHROPIC_PRICES.items():
            assert price.cache_write_mtok == 2 * price.input_mtok, model_id


class TestGpt6StaysAheadOfTheLibrary:
    """genai-prices prices GPT-6 Luna/Sol itself, tier built in, since 0.1.9."""

    def test_turn_totals_stay_at_the_base_rate(self):
        # A turn's total over 272K is not one request over 272K.
        assert calc_cost(300_000, 0, "openai:gpt-6-luna") == Decimal("0.030")
        assert calc_cost(300_000, 0, "gpt-6.1-sol") == Decimal("0.600")

    def test_one_long_request_takes_the_tier_once(self):
        assert calc_cost(
            300_000, 0, "openai:gpt-6-luna", per_request=True
        ) == Decimal("0.0600")


class TestGooglePricing:
    def test_gemini_31_pro_base_rates(self):
        assert calc_cost(1_000_000, 1_000_000, "gemini-3.1-pro") == Decimal(
            "14.00"
        )

    def test_gemini_4_argon_promotional_rates(self):
        # $2/M in + $10/M out through 2026-11-30.
        assert calc_cost(1_000_000, 1_000_000, "gemini-4-argon") == Decimal("12.00")

    def test_gemini_4_argon_cache_rate(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=500_000,
            cache_write_tokens=0,
            model_name="gemini-4-argon",
        )
        # 500K uncached at $2/M + 500K cached reads at $0.10/M.
        assert cost == Decimal("1.05")

    def test_gemini_4_argon_has_no_long_context_tier(self, caplog):
        with caplog.at_level(logging.WARNING, logger="smarter_dev.web.llm_pricing"):
            cost = calc_cost(500_000, 0, "gemini-4-argon", per_request=True)
        assert cost == Decimal("1.00")
        assert "priced at the base rate" not in caplog.text

    def test_gemini_4_argon_still_prices_after_leaving_the_catalog(self):
        # Retired 2026-11-21 (#489); rows written under it keep pricing.
        assert get_model("gemini-4-argon") is None
        assert calc_cost(1_000_000, 1_000_000, "gemini-4-argon") == Decimal("12.00")

    def test_gemini_4_hydrogen_and_neon_prices_their_catalog_entries(self):
        # https://aistudio.google.com/docs/pricing, read 2026-11-21.
        hydrogen = price_rates_for_model(get_model("gemini-4-hydrogen"))
        assert (hydrogen.input_mtok, hydrogen.output_mtok) == (
            Decimal("1.50"),
            Decimal("7.50"),
        )
        neon = price_rates_for_model(get_model("gemini-4-neon"))
        assert (neon.input_mtok, neon.output_mtok) == (Decimal("3.00"), Decimal("15.00"))
        assert calc_cost(1_000_000, 1_000_000, "gemini-4-hydrogen") == Decimal("9.00")
        assert calc_cost(1_000_000, 1_000_000, "gemini-4-neon") == Decimal("18.00")

    def test_gemini_4_cache_reads(self):
        assert calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=500_000,
            cache_write_tokens=0,
            model_name="gemini-4-hydrogen",
        ) == Decimal("0.7875")  # 500K at $1.50 + 500K cached at $0.075

    def test_gemini_4_carbon_launch_rate_and_the_dated_doubling(self):
        from genai_prices import Usage
        from genai_prices import calc_price

        usage = Usage(input_tokens=1_000_000, output_tokens=1_000_000)

        def total(day: datetime.date) -> Decimal:
            stamp = datetime.datetime.combine(
                day, datetime.time(12), tzinfo=datetime.timezone.utc
            )
            return calc_price(
                usage,
                "gemini-4-carbon",
                provider_id="google",
                genai_request_timestamp=stamp,
            ).total_price

        assert total(datetime.date(2026, 11, 30)) == Decimal("12.00")
        assert total(datetime.date(2026, 12, 1)) == Decimal("24.00")
        assert calc_cost(1_000_000, 1_000_000, "gemini-4-carbon") in (
            Decimal("12.00"),
            Decimal("24.00"),
        )
        rates = price_rates_for_model(get_model("gemini-4-carbon"))
        assert rates is not None


class TestGeminiTTSPricing:
    """Discord voice messages move from gemini-2.5-flash-preview-tts (shut down
    2026-12-18) to gemini-3.8-flash-tts. Rows written under the old id must keep
    pricing, and the new id must not fall through to the chat model's rates."""

    @staticmethod
    def _total(model: str, day: datetime.date, tokens_in: int, tokens_out: int):
        from genai_prices import Usage
        from genai_prices import calc_price

        stamp = datetime.datetime.combine(
            day, datetime.time(12), tzinfo=datetime.UTC
        )
        return calc_price(
            Usage(input_tokens=tokens_in, output_tokens=tokens_out),
            model,
            provider_id="google",
            genai_request_timestamp=stamp,
        ).total_price

    def test_new_model_rates_and_the_dated_doubling(self):
        before = datetime.date(2026, 12, 31)
        after = datetime.date(2027, 1, 1)
        assert self._total("gemini-3.8-flash-tts", before, 1_000_000, 1_000_000) == (
            Decimal("9.50")
        )
        assert self._total("gemini-3.8-flash-tts", after, 1_000_000, 1_000_000) == (
            Decimal("19.00")
        )

    def test_new_model_is_not_priced_as_the_chat_model(self):
        # "gemini-3.8-flash" prices 1M/1M at $4.50; the TTS id must not match it.
        assert calc_cost(1_000_000, 1_000_000, "gemini-3.8-flash-tts") in (
            Decimal("9.50"),
            Decimal("19.00"),
        )

    def test_voice_turn_is_priced_not_zero(self):
        # ~10 s of speech: 250 audio tokens out, ~60 text tokens in.
        assert calc_cost(60, 250, "gemini-3.8-flash-tts") > Decimal("0")

    def test_retired_model_still_prices_past_rows(self):
        assert calc_cost(1_000_000, 1_000_000, "gemini-2.5-flash-preview-tts") == (
            Decimal("10.50")
        )


class TestGptImagePricing:
    """The proactive agent's pictures are billed from the usage OpenAI returns."""

    def test_rates(self):
        assert calc_cost(1_000_000, 1_000_000, "gpt-image-2.6-sunburst") == (
            Decimal("35.00")
        )

    def test_one_picture_is_priced_not_zero(self):
        # ~458 text tokens in, ~1,132 image tokens out: about $0.036.
        cost = calc_cost(458, 1132, "gpt-image-2.6-sunburst")
        assert Decimal("0.035") < cost < Decimal("0.037")

    def test_provider_prefixed_id_prices_the_same(self):
        assert calc_cost(458, 1132, "openai:gpt-image-2.6-sunburst") == calc_cost(
            458, 1132, "gpt-image-2.6-sunburst"
        )


class TestOpenAIPricing:
    """Retired GPT-5.x ids are priced by genai-prices' own entries (#5).

    Our patches for these ids are appended after the library's entries, so the
    library prices each id itself: at the documented base rate below 272K
    input tokens, and at its long-context tier (2x input, 1.5x output) on a
    total at or above it. These pin what the code charges for rows that carry
    these ids; all were retired on 2026-09-24 and settled rows keep the cost
    persisted at ingest.
    """

    def test_gpt_55_rates(self):
        # $5/M input + $30/M output below the tier.
        assert calc_cost(100_000, 100_000, "gpt-5.5") == Decimal("3.50")
        # 1M input reaches the library's tier: $10 + $45.
        assert calc_cost(1_000_000, 1_000_000, "gpt-5.5") == Decimal("55.00")

    def test_sol_cache_read_and_write_rates(self):
        # The library carries OpenAI's 2026-08-21 cut to $4/$20; our $5/$30
        # patch never applied to this id.
        # 10k fresh @ $4 + 80k read @ $0.40 + 10k write @ $5.
        assert calc_session_cost(
            input_tokens=100_000,
            output_tokens=0,
            cache_read_tokens=80_000,
            cache_write_tokens=10_000,
            model_name="openai:gpt-5.6-sol",
        ) == Decimal("0.122")
        # The same mix at 1M input bills at the tier, twice the rate.
        assert calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=800_000,
            cache_write_tokens=100_000,
            model_name="openai:gpt-5.6-sol",
        ) == Decimal("2.44")

    def test_luna_direct_openai_rates_for_historical_rows(self):
        # Luna moved to OpenRouter 2026-08-06; rows written before the move
        # carry the flat direct-OpenAI id and price at OpenAI's $0.20/$1.20
        # rate (effective 2026-07-30) below the tier.
        assert calc_cost(100_000, 100_000, "gpt-5.6-luna") == Decimal("0.14")
        assert calc_cost(1_000_000, 1_000_000, "gpt-5.6-luna") == Decimal("2.20")

    def test_luna_cache_read_and_write_rates(self):
        # 10k fresh @ $0.20 + 80k read @ $0.02 + 10k write @ $0.25.
        assert calc_session_cost(
            input_tokens=100_000,
            output_tokens=0,
            cache_read_tokens=80_000,
            cache_write_tokens=10_000,
            model_name="openai:gpt-5.6-luna",
        ) == Decimal("0.0061")
        assert calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=800_000,
            cache_write_tokens=100_000,
            model_name="openai:gpt-5.6-luna",
        ) == Decimal("0.122")

    def test_terra_reduced_rates(self):
        # Effective 2026-07-30: $2/M input + $12/M output below the tier.
        assert calc_cost(100_000, 100_000, "gpt-5.6-terra") == Decimal("1.40")
        assert calc_cost(1_000_000, 1_000_000, "gpt-5.6-terra") == Decimal("22.00")

    def test_terra_cache_read_and_write_rates(self):
        # 10k fresh @ $2 + 80k read @ $0.20 + 10k write @ $2.50.
        assert calc_session_cost(
            input_tokens=100_000,
            output_tokens=0,
            cache_read_tokens=80_000,
            cache_write_tokens=10_000,
            model_name="openai:gpt-5.6-terra",
        ) == Decimal("0.061")
        assert calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=800_000,
            cache_write_tokens=100_000,
            model_name="openai:gpt-5.6-terra",
        ) == Decimal("1.22")

    def test_dated_variants_still_price_at_our_patched_rate(self):
        # Ids the library's exact-id clauses miss fall through to our patch,
        # so it is still live for them and stays.
        assert calc_cost(100_000, 100_000, "gpt-5.6-sol-latest") == Decimal("3.50")
        assert calc_cost(1_000_000, 1_000_000, "gpt-5.5-2026-05-01") == Decimal(
            "35.00"
        )

    def test_gpt_6_over_272k_prices_base_rate_and_says_so(self, caplog):
        # Totals span a turn's requests, so no tier applies; a total over the
        # long-context threshold is logged instead of passing silently.
        with caplog.at_level(logging.WARNING, logger="smarter_dev.web.llm_pricing"):
            assert calc_cost(300_000, 0, "gpt-6-luna") == Decimal("0.03")
        assert "priced at the base rate" in caplog.text

    def test_gpt_6_under_272k_logs_nothing(self, caplog):
        with caplog.at_level(logging.WARNING, logger="smarter_dev.web.llm_pricing"):
            calc_cost(200_000, 1_000, "gpt-6-sol")
        assert "priced at the base rate" not in caplog.text

    def test_gpt_6_luna_rates(self):
        # $0.10/M input + $0.50/M output.
        assert calc_cost(1_000_000, 1_000_000, "gpt-6-luna") == Decimal("0.60")

    def test_gpt_6_luna_cache_read_and_write_rates(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=800_000,
            cache_write_tokens=100_000,
            model_name="openai:gpt-6-luna",
        )
        # 100k fresh @ $0.10 + 800k read @ $0.01 + 100k write @ $0.125.
        assert cost == Decimal("0.0305")

    def test_gpt_6_sol_rates(self):
        # $2/M input + $10/M output.
        assert calc_cost(1_000_000, 1_000_000, "gpt-6-sol") == Decimal("12.00")

    def test_gpt_6_sol_cache_read_and_write_rates(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=800_000,
            cache_write_tokens=100_000,
            model_name="openai:gpt-6-sol",
        )
        # 100k fresh @ $2 + 800k read @ $0.20 + 100k write @ $2.50.
        assert cost == Decimal("0.61")

    def test_gpt_6_1_sol_rates(self):
        # $2/M input + $10/M output, as 6 Sol.
        assert calc_cost(1_000_000, 1_000_000, "gpt-6.1-sol") == Decimal("12.00")

    def test_gpt_6_1_sol_cache_read_is_half_6_sol(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=800_000,
            cache_write_tokens=100_000,
            model_name="openai:gpt-6.1-sol",
        )
        # 100k fresh @ $2 + 800k read @ $0.10 + 100k write @ $2.50.
        assert cost == Decimal("0.53")

    def test_gpt_6_1_sol_long_context_tier_per_request(self):
        # >272K prompt: 2x input, 1.5x output for the whole request.
        cost = calc_cost(300_000, 10_000, "openai:gpt-6.1-sol", per_request=True)
        assert cost == Decimal("1.35")
        assert calc_cost(272_000, 0, "openai:gpt-6.1-sol", per_request=True) == (
            Decimal("0.544")
        )

    def test_gpt_6_2_and_terra_rates(self):
        # 6.2 Sol $2/$10, 6.2 Astra $8/$40, 6.1 Terra $1/$5 (#494).
        assert calc_cost(1_000_000, 1_000_000, "gpt-6.2-sol") == Decimal("12.00")
        assert calc_cost(1_000_000, 1_000_000, "gpt-6.2-astra") == Decimal("48.00")
        assert calc_cost(1_000_000, 1_000_000, "gpt-6.1-terra") == Decimal("6.00")

    def test_gpt_6_2_astra_cached_input_and_cache_write(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=800_000,
            cache_write_tokens=100_000,
            model_name="openai:gpt-6.2-astra",
        )
        # 100k fresh @ $8 + 800k read @ $0.40 + 100k write @ $10.
        assert cost == Decimal("2.12")

    def test_gpt_6_2_long_context_tier_per_request(self):
        # >272K prompt: 2x input, 1.5x output for the whole request.
        assert calc_cost(300_000, 10_000, "openai:gpt-6.2-sol", per_request=True) == (
            Decimal("1.35")
        )
        assert calc_cost(300_000, 10_000, "openai:gpt-6.2-astra", per_request=True) == (
            Decimal("5.40")
        )
        assert calc_cost(300_000, 10_000, "openai:gpt-6.1-terra", per_request=True) == (
            Decimal("0.675")
        )
        assert calc_cost(272_000, 0, "openai:gpt-6.2-astra", per_request=True) == (
            Decimal("2.176")
        )


class TestAnthropicPricing:
    def test_opus_5_rates(self):
        assert calc_cost(1_000_000, 1_000_000, "claude-opus-5") == Decimal(
            "30.00"
        )

    def test_sonnet_5_introductory_rates_and_cache(self):
        cost = calc_session_cost(
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=800_000,
            cache_write_tokens=100_000,
            model_name="anthropic:claude-sonnet-5",
        )
        # 100k fresh @ $2 + 800k read @ $0.20 + 100k write @ $2.50 + $10 output.
        assert cost == Decimal("10.61")


class TestPatchShadowing:
    """A patch appended behind a library entry for the same id never applies.

    genai-prices can add a model we patched in any release. Its entry then
    matches first, and our patch (or a later rate edit to it) silently stops
    applying. These fail when that happens, so the patch is either removed or
    its id listed, knowingly, in _LIBRARY_PRICES_OWN_ID (#5).
    """

    @staticmethod
    def _resolve(provider_id, model_ref):
        return find_provider_by_id(llm_pricing._snapshot.providers, provider_id).find_model(
            model_ref
        )

    def test_each_patch_prices_its_own_id_unless_listed(self):
        shadowed = sorted(
            model.id
            for provider_id, model in llm_pricing._PATCHES
            if model.id not in llm_pricing._LIBRARY_PRICES_OWN_ID
            and self._resolve(provider_id, model.id) is not model
        )
        assert shadowed == []

    def test_listed_ids_are_still_priced_by_the_library(self):
        patched = {model.id for _, model in llm_pricing._PATCHES}
        assert llm_pricing._LIBRARY_PRICES_OWN_ID <= patched
        own = sorted(
            model.id
            for provider_id, model in llm_pricing._PATCHES
            if model.id in llm_pricing._LIBRARY_PRICES_OWN_ID
            and self._resolve(provider_id, model.id) is model
        )
        assert own == []

    def test_every_listed_patch_still_prices_some_id(self):
        # A listed patch must still catch ids under its prefix; one the
        # library covers outright is dead and should be deleted.
        dead = sorted(
            model.id
            for provider_id, model in llm_pricing._PATCHES
            if model.id in llm_pricing._LIBRARY_PRICES_OWN_ID
            and self._resolve(provider_id, f"{model.match.starts_with}-variant")
            is not model
        )
        assert dead == []


class TestLongContextTier:
    """One request whose prompt reaches the tier bills whole at the tier rate.

    Only a single request's counts can say whether it did, so the tier is
    priced with ``per_request=True`` and totals stay at the base rate.
    """

    def test_grok_4_7_request_at_200k_doubles_input_and_output(self):
        # 200k @ $3.20 + 1k @ $9.60: xAI's override starts at 200000 exactly.
        cost = calc_cost(200_000, 1_000, "openrouter:x-ai/grok-4.7", per_request=True)
        assert cost == Decimal("0.6496")

    def test_grok_4_7_request_under_200k_is_base_rate(self):
        cost = calc_cost(199_999, 1_000, "openrouter:x-ai/grok-4.7", per_request=True)
        assert cost == Decimal("0.3247984")

    def test_grok_4_7_tier_doubles_cache_reads(self):
        cost = calc_session_cost(
            input_tokens=300_000,
            output_tokens=0,
            cache_read_tokens=100_000,
            cache_write_tokens=0,
            model_name="openrouter:x-ai/grok-4.7",
            per_request=True,
        )
        # 200k fresh @ $3.20 + 100k read @ $0.80.
        assert cost == Decimal("0.72")

    def test_gpt_6_request_above_272k_is_2x_input_and_1_5x_output(self):
        # 300k @ $0.20 + 10k @ $0.75.
        cost = calc_cost(300_000, 10_000, "openai:gpt-6-luna", per_request=True)
        assert cost == Decimal("0.0675")

    def test_gpt_6_request_at_exactly_272k_is_base_rate(self):
        cost = calc_cost(272_000, 0, "openai:gpt-6-luna", per_request=True)
        assert cost == Decimal("0.0272")

    def test_per_request_pricing_does_not_warn(self, caplog):
        with caplog.at_level(logging.WARNING, logger="smarter_dev.web.llm_pricing"):
            calc_cost(300_000, 0, "openrouter:x-ai/grok-4.7", per_request=True)
        assert "priced at the base rate" not in caplog.text

    def test_grok_4_7_total_over_200k_prices_base_rate_and_says_so(self, caplog):
        # OpenRouter prices return before genai-prices, and the warning used to
        # sit after them, so a Grok total never logged.
        with caplog.at_level(logging.WARNING, logger="smarter_dev.web.llm_pricing"):
            cost = calc_cost(300_000, 0, "x-ai/grok-4.7")
        assert cost == Decimal("0.48")
        assert "priced at the base rate" in caplog.text

    def test_claude_haiku_5_5_request_at_100k_is_5x_everything(self):
        # 100k @ $0.50 + 1k @ $2.50: OpenRouter's override starts at 100000.
        cost = calc_cost(
            100_000, 1_000, "openrouter:anthropic/claude-haiku-5.5", per_request=True
        )
        assert cost == Decimal("0.0525")

    def test_claude_haiku_5_5_request_under_100k_is_base_rate(self):
        cost = calc_cost(
            99_999, 1_000, "openrouter:anthropic/claude-haiku-5.5", per_request=True
        )
        assert cost == Decimal("0.0104999")

    def test_claude_haiku_5_5_tier_applies_to_cache_rates(self):
        cost = calc_session_cost(
            input_tokens=300_000,
            output_tokens=0,
            cache_read_tokens=100_000,
            cache_write_tokens=100_000,
            model_name="openrouter:anthropic/claude-haiku-5.5",
            per_request=True,
        )
        # 100k fresh @ $0.50 + 100k reads @ $0.05 + 100k writes @ $0.625.
        assert cost == Decimal("0.1175")

    def test_claude_haiku_5_5_settlement_and_preflight_price_the_tier(self):
        model = get_model("claude-haiku-5-5")
        # 200k @ $0.50 + 1k @ $2.50, against 200k @ $0.10 + 1k @ $0.50.
        assert usage_cost(model, 200_000, 1_000, per_request=True) == Decimal("0.1025")
        assert usage_cost(model, 200_000, 1_000) == Decimal("0.0205")
        rates = price_rates_for_model(model)
        assert request_estimate_usd(model, rates, 200_000, 1_000) == Decimal("0.1025")

    def test_claude_sonnet_5_5_is_not_caught_by_the_haiku_tier(self):
        assert long_context_tier("anthropic/claude-sonnet-5.5", 900_000) is None

    def test_tier_matches_flat_and_prefixed_refs(self):
        assert long_context_tier("x-ai/grok-4.7", 200_000) is not None
        assert long_context_tier("openrouter:x-ai/grok-4.7", 200_000) is not None
        assert long_context_tier("x-ai/grok-4.6", 400_000) is None

    def test_web_chat_settlement_prices_the_tier(self):
        model = get_model("grok-4-7")
        assert usage_cost(model, 200_000, 1_000, per_request=True) == Decimal("0.6496")
        assert usage_cost(model, 200_000, 1_000) == Decimal("0.3248")

    def test_base_rate_lookup_does_not_warn(self, caplog):
        with caplog.at_level(logging.WARNING, logger="smarter_dev.web.llm_pricing"):
            rates = price_rates_for_model(get_model("grok-4-7"))
        assert rates.input_mtok == Decimal("1.60")
        assert "priced at the base rate" not in caplog.text

    def test_preflight_estimate_prices_the_tier(self):
        model = get_model("grok-4-7")
        rates = price_rates_for_model(model)
        # 250k @ $3.20 + 10k @ $9.60.
        assert request_estimate_usd(model, rates, 250_000, 10_000) == Decimal("0.896")
        # 100k @ $1.60 + 10k @ $4.80.
        assert request_estimate_usd(model, rates, 100_000, 10_000) == Decimal("0.208")

    def test_preflight_estimate_clamps_to_the_context_window(self):
        model = get_model("grok-4-7")
        rates = price_rates_for_model(model)
        # 500k (the window) @ $3.20.
        assert request_estimate_usd(model, rates, 600_000, 0) == Decimal("1.6")


class TestCatalogPricingCompleteness:
    def test_every_selectable_model_has_provider_pricing(self):
        missing = [
            model.key for model in MODEL_CATALOG if price_rates_for_model(model) is None
        ]
        assert missing == []


class TestUnknownModelFallback:
    def test_unknown_model_returns_zero_and_logs_warning(self, caplog):
        with caplog.at_level(logging.WARNING, logger="smarter_dev.web.llm_pricing"):
            cost = calc_cost(1000, 500, "totally-unknown-model-xyz")

        assert cost == Decimal("0")
        assert any(
            "totally-unknown-model-xyz" in record.message for record in caplog.records
        )

    def test_known_genai_prices_model_still_priced(self):
        # The patched google model must keep flowing through genai-prices.
        cost = calc_cost(1_000_000, 0, "google-gla:gemini-3.1-flash-lite")
        assert cost == Decimal("0.25")
