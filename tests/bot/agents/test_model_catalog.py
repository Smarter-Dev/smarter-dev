"""Unit tests for the model catalog — integrity + lookup helpers."""

from __future__ import annotations

import pytest

from smarter_dev.shared.model_catalog import ALL_REASONING_LEVELS
from smarter_dev.shared.model_catalog import MODEL_CATALOG
from smarter_dev.shared.model_catalog import MODEL_FAMILIES
from smarter_dev.shared.model_catalog import RETIRED_SUCCESSORS
from smarter_dev.shared.model_catalog import CatalogModel
from smarter_dev.shared.model_catalog import ModelProvider
from smarter_dev.shared.model_catalog import ReasoningLevel
from smarter_dev.shared.model_catalog import catalog_by_key
from smarter_dev.shared.model_catalog import catalog_model_for_id
from smarter_dev.shared.model_catalog import get_model
from smarter_dev.shared.model_catalog import is_valid_model_key
from smarter_dev.shared.model_catalog import model_vendor
from smarter_dev.shared.model_catalog import models_by_family
from smarter_dev.shared.model_catalog import parse_reasoning_level
from smarter_dev.shared.model_catalog import resolve_reasoning_level
from smarter_dev.shared.model_catalog import successor_key
from smarter_dev.web.llm_pricing import price_rates_for_model

# Open-weights families. Every open-weight catalog model is served via
# OpenRouter.
_OPEN_WEIGHTS_FAMILIES = {"Kimi", "GLM", "DeepSeek", "Qwen", "MiniMax"}
_OPEN_WEIGHTS_PROVIDERS = {ModelProvider.OPENROUTER}


def test_catalog_entries_are_well_formed():
    for model in MODEL_CATALOG:
        assert isinstance(model, CatalogModel)
        assert model.key, f"empty key on {model!r}"
        assert model.label, f"empty label on {model!r}"
        assert model.model_id, f"empty model_id on {model!r}"
        assert model.family in MODEL_FAMILIES


def test_reasoning_defaults_are_supported():
    for model in MODEL_CATALOG:
        if model.default_reasoning is not None:
            assert model.default_reasoning in model.reasoning_levels
        assert model.supports_reasoning == bool(model.reasoning_levels)


def test_reasoning_levels_are_ordered_subsets_of_the_ladder():
    ladder = list(ReasoningLevel)
    for model in MODEL_CATALOG:
        ranks = [ladder.index(level) for level in model.reasoning_levels]
        assert ranks == sorted(ranks), f"{model.key} reasoning levels out of order"


def test_all_reasoning_levels_is_the_full_ladder():
    assert ALL_REASONING_LEVELS == tuple(ReasoningLevel)


def test_parse_reasoning_level_round_trips_and_degrades():
    assert parse_reasoning_level("high") is ReasoningLevel.HIGH
    assert parse_reasoning_level(None) is None
    assert parse_reasoning_level("") is None
    assert parse_reasoning_level("bogus") is None


def test_resolve_reasoning_level_falls_back_to_default():
    glm = get_model("glm-5-3-flash")
    assert resolve_reasoning_level(glm, None) is glm.default_reasoning


def test_resolve_reasoning_level_keeps_supported_choice():
    gpt = get_model("gpt-6-1-sol")
    assert resolve_reasoning_level(gpt, ReasoningLevel.XHIGH) is ReasoningLevel.XHIGH


def test_resolve_reasoning_level_clamps_unsupported_to_nearest():
    gemini = get_model("gemini-4-carbon")  # caps at HIGH
    assert resolve_reasoning_level(gemini, ReasoningLevel.MAX) is ReasoningLevel.HIGH
    glm = get_model("glm-5-3-flash")  # LOW/MEDIUM/HIGH only
    assert resolve_reasoning_level(glm, ReasoningLevel.NONE) is ReasoningLevel.LOW


def test_resolve_reasoning_level_none_for_models_without_reasoning():
    kimi = get_model("kimi-k3")
    assert kimi.supports_reasoning is False
    assert resolve_reasoning_level(kimi, ReasoningLevel.HIGH) is None
    assert resolve_reasoning_level(kimi, None) is None


def test_gemma_is_retired_onto_deepseek_v4_flash():
    # #615 (2026-12-23): the whole family left. Only administrator settings
    # read through the successor; channel pins stop until an admin repins.
    assert get_model("gemma-4-31b") is None
    assert "Gemma" not in MODEL_FAMILIES
    assert successor_key("gemma-4-31b") == "deepseek-v4"


def test_deepseek_v4_pro_routes_to_fp8_under_its_recorded_price():
    # #615: the old $0.60/$1.20 ceiling refused every request once prices rose.
    model = get_model("deepseek-v4-pro")
    assert model.openrouter_routing.as_provider_block() == {
        "quantizations": ["fp8"],
        "max_price": {"prompt": 0.90, "completion": 1.70},
    }


@pytest.mark.parametrize("key", ["deepseek-v4-pro", "mistral-large-4"])
def test_price_ceiling_equals_the_metered_rate(key):
    model = get_model(key)
    rates = price_rates_for_model(model.model_id)
    routing = model.openrouter_routing
    assert float(rates.input_mtok) == routing.max_price_input_mtok
    assert float(rates.output_mtok) == routing.max_price_output_mtok


def test_gemini_lineup_is_the_gemini_4_models_and_flash_lite():
    # #489 (2026-11-21): 3.8 Flash, 3.1 Pro and 4 Argon left; 4 Hydrogen, Neon and
    # Carbon joined; 3.5 Flash Lite stays.
    for retired in (
        "gemini-3-5-flash",
        "gemini-3-1-flash-lite",
        "gemini-3-flash",
        "gemini-3-6-flash",
        "gemini-3-7-flash",
        "gemini-3-8-flash",
        "gemini-3-1-pro",
        "gemini-4-argon",
    ):
        assert get_model(retired) is None, retired
    gemini = [m.key for m in MODEL_CATALOG if m.family == "Gemini"]
    assert gemini == [
        "gemini-4-hydrogen",
        "gemini-4-neon",
        "gemini-4-carbon",
        "gemini-3-5-flash-lite",
    ]
    lite = get_model("gemini-3-5-flash-lite")
    assert lite.model_id == "gemini-3.5-flash-lite"
    assert lite.provider is ModelProvider.GOOGLE
    assert lite.supports_vision is True


def test_gemini_4_models_carry_the_documented_capabilities():
    # From https://aistudio.google.com/docs/models/gemini-4-<name>, 2026-11-21.
    for key, label in (
        ("gemini-4-hydrogen", "Gemini 4 Hydrogen"),
        ("gemini-4-neon", "Gemini 4 Neon"),
        ("gemini-4-carbon", "Gemini 4 Carbon"),
    ):
        model = get_model(key)
        assert model.label == label
        assert model.model_id == key
        assert model.family == "Gemini"
        assert model.provider is ModelProvider.GOOGLE
        assert model.supports_vision is True
        assert model.context_window == 1_048_576
        assert model.max_output_tokens == 65_536
        assert model.needs_prompted_output is False
        assert model.default_reasoning is ReasoningLevel.MEDIUM


def test_gemini_4_thinking_ladders():
    # No "minimal" (the API 400s on it for Gemini 4); Hydrogen and Neon add xhigh.
    low_to_high = (ReasoningLevel.LOW, ReasoningLevel.MEDIUM, ReasoningLevel.HIGH)
    assert get_model("gemini-4-carbon").reasoning_levels == low_to_high
    for key in ("gemini-4-hydrogen", "gemini-4-neon"):
        assert get_model(key).reasoning_levels == low_to_high + (ReasoningLevel.XHIGH,)


def test_gemini_4_clamps_a_stored_minimal_to_low():
    model = get_model("gemini-4-carbon")
    assert resolve_reasoning_level(model, ReasoningLevel.MINIMAL) is ReasoningLevel.LOW
    assert resolve_reasoning_level(model, ReasoningLevel.NONE) is ReasoningLevel.LOW
    assert resolve_reasoning_level(model, ReasoningLevel.MAX) is ReasoningLevel.HIGH
    assert resolve_reasoning_level(model, None) is ReasoningLevel.MEDIUM
    hydrogen = get_model("gemini-4-hydrogen")
    assert resolve_reasoning_level(hydrogen, ReasoningLevel.MAX) is ReasoningLevel.XHIGH


def test_retired_gemini_keys_read_as_their_gemini_4_successors():
    assert successor_key("gemini-3-6-flash") == "gemini-4-hydrogen"
    assert successor_key("gemini-3-7-flash") == "gemini-4-hydrogen"
    assert successor_key("gemini-3-8-flash") == "gemini-4-hydrogen"
    assert successor_key("gemini-3-1-pro") == "gemini-4-neon"
    assert successor_key("gemini-4-argon") == "gemini-4-carbon"
    for key in ("gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon"):
        assert successor_key(key) == key


def test_restored_flash_lite_is_live_and_no_longer_read_as_3_8_flash():
    # Restored 2026-09-25: a selection or pin on it means 3.5 Flash Lite again.
    assert "gemini-3-5-flash-lite" not in RETIRED_SUCCESSORS
    assert successor_key("gemini-3-5-flash-lite") == "gemini-3-5-flash-lite"
    assert get_model("gemini-3-5-flash-lite") is not None


def test_retired_keys_resolve_to_a_live_model_in_one_step():
    """``successor_key`` is a single lookup, so no successor may itself be retired.

    A chain (a -> b, b -> c) would leave a selection on ``a`` reading as the
    dead ``b``.
    """
    for retired, successor in RETIRED_SUCCESSORS.items():
        assert successor not in RETIRED_SUCCESSORS, (retired, successor)
        assert get_model(successor_key(retired)) is not None, retired


def test_proactive_agent_model_is_attributed_to_anthropic():
    """Opus 5.6 is not in the catalog, but its spend still files under Anthropic.

    ``_normalized_model_identity`` attributes a wire id to a provider when
    writing usage rows; a bare ``claude-*`` id is the direct Anthropic API.
    Without that the proactive agent's whole spend would file under provider
    "unknown" in the invoice breakdown.
    """
    from smarter_dev.bot.plugins.proactive import DEFAULT_AGENT_MODEL
    from smarter_dev.web.api_native.chat_conversations import _normalized_model_identity

    assert DEFAULT_AGENT_MODEL == "claude-opus-5-6"
    assert not [m for m in MODEL_CATALOG if m.model_id == DEFAULT_AGENT_MODEL]
    assert catalog_model_for_id(DEFAULT_AGENT_MODEL).provider is ModelProvider.ANTHROPIC
    assert _normalized_model_identity(DEFAULT_AGENT_MODEL) == (
        "anthropic",
        "claude-opus-5-6",
        "claude-opus-5-6",
    )


def test_a_gemini_id_outside_the_catalog_is_attributed_to_google():
    """The proactive worker reports its media reader, image review and
    handler author by their bare Gemini ids (#211)."""
    from smarter_dev.web.api_native.chat_conversations import _normalized_model_identity

    for wire in ("gemini-3.1-flash-lite", "gemini-3-flash-preview"):
        assert not [m for m in MODEL_CATALOG if wire.startswith(m.model_id)]
        assert _normalized_model_identity(wire) == ("google", wire, wire)


def test_catalog_model_for_id_refuses_an_unknown_non_claude_id():
    assert catalog_model_for_id("claude-haiku-5-5") is get_model("claude-haiku-5-5")
    with pytest.raises(ValueError):
        catalog_model_for_id("gpt-6-lunar")


def test_gpt_6_lineup_is_selectable():
    expected = {
        "gpt-6-luna": "gpt-6-luna",
        "gpt-6-1-sol": "gpt-6.1-sol",
    }
    for key, model_id in expected.items():
        model = get_model(key)
        assert model is not None, f"missing {key}"
        assert model.model_id == model_id
        assert model.family == "GPT"
        assert model.provider is ModelProvider.OPENAI
        assert model.default_reasoning in model.reasoning_levels


def test_gpt_6_luna_is_served_by_openai_directly():
    # GPT-6 Luna replaced 5.6 Luna on 2026-09-24. 5.6 Luna went through
    # OpenRouter for its half-price rate; 6 Luna costs no more direct, so the
    # OpenRouter hop was dropped. OpenAI documents the full none→max ladder.
    luna = get_model("gpt-6-luna")
    assert luna is not None
    assert luna.provider is ModelProvider.OPENAI
    assert luna.model_id == "gpt-6-luna"
    assert luna.family == "GPT"
    assert luna.supports_vision is True
    assert luna.reasoning_levels == (
        ReasoningLevel.NONE,
        ReasoningLevel.LOW,
        ReasoningLevel.MEDIUM,
        ReasoningLevel.HIGH,
        ReasoningLevel.XHIGH,
        ReasoningLevel.MAX,
    )
    assert luna.default_reasoning is ReasoningLevel.MEDIUM


def test_gpt_5_6_luna_and_terra_left_the_catalog():
    assert get_model("gpt-5-6-luna") is None
    assert get_model("gpt-5-6-terra") is None
    assert not [
        m for m in MODEL_CATALOG if m.provider is ModelProvider.OPENROUTER
        and m.model_id.startswith("openai/")
    ]


def test_retired_gpt_5_x_keys_read_as_their_gpt_6_successors():
    assert successor_key("gpt-5-6-luna") == "gpt-6-luna"
    assert successor_key("gpt-5-4-mini") == "gpt-6-luna"
    assert successor_key("gpt-5-4-nano") == "gpt-6-luna"
    # The flagships went to 6 Sol, and follow it to 6.1 Sol (#37).
    for flagship in ("gpt-5-6-terra", "gpt-5-4", "gpt-5-5", "gpt-5-6-sol", "gpt-6-sol"):
        assert successor_key(flagship) == "gpt-6-1-sol"
    assert successor_key("gpt-6-1-sol") == "gpt-6-1-sol"
    assert successor_key("no-such-model") == "no-such-model"
    # No retired key is still in the catalog, and every chain ends in one.
    for retired in RETIRED_SUCCESSORS:
        assert get_model(retired) is None
        assert get_model(successor_key(retired)) is not None


def test_claude_left_the_catalog():
    # The whole Claude family was retired on 2026-09-03 for lack of traffic,
    # freeing three select slots. Its pricing stays in llm_pricing and its
    # provider mapping in usage_invoice, both for settled usage rows. Sonnet
    # and Haiku 5.5 came back later as new keys; the retired keys stay retired
    # and nothing reads them as 5.5.
    assert get_model("claude-opus-5") is None
    assert get_model("claude-sonnet-5") is None
    assert get_model("claude-haiku-4-5") is None
    for key in ("claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5"):
        assert successor_key(key) == key


def test_claude_sonnet_5_5_is_served_direct_by_anthropic():
    # Moved off OpenRouter to the direct API on 2026-10-17 (#188) under the
    # same key: 1M context, 128K output, image input, tools, thinking that
    # cannot be disabled with efforts low → max defaulting to high.
    model = get_model("claude-sonnet-5-5")
    assert model is not None
    assert model.label == "Claude Sonnet 5.5"
    assert model.model_id == "claude-sonnet-5-5"
    assert model.family == "Claude"
    assert model_vendor(model) == "Anthropic"
    assert model.provider is ModelProvider.ANTHROPIC
    assert model.supports_forced_tool_choice is False
    assert model.supports_vision is True
    assert model.supports_tools is True
    assert model.context_window == 1_000_000
    assert model.max_output_tokens == 128_000
    assert model.reasoning_levels == (
        ReasoningLevel.LOW,
        ReasoningLevel.MEDIUM,
        ReasoningLevel.HIGH,
        ReasoningLevel.XHIGH,
        ReasoningLevel.MAX,
    )
    assert model.default_reasoning is ReasoningLevel.HIGH
    # Reasoning cannot be turned off, so "none" clamps to the lowest effort.
    assert resolve_reasoning_level(model, ReasoningLevel.NONE) is ReasoningLevel.LOW
    # Proprietary: structured output stays on tool calls, not prompted JSON.
    assert model.needs_prompted_output is False
    assert model.openrouter_routing is None
    assert [m.key for m in MODEL_CATALOG if m.family == "Claude"] == [
        "claude-sonnet-5-5",
        "claude-haiku-5-5",
    ]
    # Additive: no retired key is read as Sonnet 5.5.
    assert "claude-sonnet-5-5" not in RETIRED_SUCCESSORS.values()


def test_claude_haiku_5_5_is_served_direct_like_sonnet_5_5():
    # Anthropic's published capabilities (2026-10-07): 1M context, 128K
    # output, image input, adaptive thinking with efforts low → max defaulting
    # to medium. Direct from Anthropic like Sonnet 5.5 since 2026-10-17.
    model = get_model("claude-haiku-5-5")
    assert model is not None
    assert model.label == "Claude Haiku 5.5"
    assert model.model_id == "claude-haiku-5-5"
    assert model.family == "Claude"
    assert model_vendor(model) == "Anthropic"
    assert model.provider is ModelProvider.ANTHROPIC
    assert model.supports_vision is True
    assert model.supports_tools is True
    assert model.supports_forced_tool_choice is False
    assert model.context_window == 1_000_000
    assert model.max_output_tokens == 128_000
    assert model.reasoning_levels == get_model("claude-sonnet-5-5").reasoning_levels
    assert model.default_reasoning is ReasoningLevel.MEDIUM
    assert resolve_reasoning_level(model, ReasoningLevel.NONE) is ReasoningLevel.LOW
    assert model.needs_prompted_output is False
    assert model.openrouter_routing is None
    # Additive: Haiku 4.5 stays retired and nothing is read as Haiku 5.5.
    assert "claude-haiku-5-5" not in RETIRED_SUCCESSORS.values()
    assert successor_key("claude-haiku-4-5") == "claude-haiku-4-5"


def test_unknown_claude_ids_are_still_rejected():
    # Admitting Haiku 5.5 admits exactly its key: neighbouring Claude names,
    # the retired direct-Anthropic key and the OpenRouter wire id are not keys.
    for key in (
        "claude-haiku-5",
        "claude-haiku-5-6",
        "claude-haiku-4-5",
        "claude-haiku-5.5",
        "anthropic/claude-haiku-5.5",
    ):
        assert get_model(key) is None, key
        assert is_valid_model_key(key) is False, key


def test_poolside_left_the_catalog():
    # Laguna S 2.1 was retired on 2026-08-13, taking the whole Poolside family
    # with it. Its pricing stays in llm_pricing for historical usage rows.
    assert get_model("poolside-laguna-s-2-1") is None
    assert get_model("poolside-laguna-xs-2-1") is None
    assert "Poolside" not in MODEL_FAMILIES


def test_grok_routes_through_openrouter_with_verified_capabilities():
    # We hold no first-party xAI key, so Grok rides OpenRouter. Capabilities
    # verified against OpenRouter's endpoints API (2026-09-24). Grok 4.5 was
    # retired for 4.6 on 2026-08-13, and 4.6 for 4.7 on 2026-09-24.
    assert get_model("grok-4-5") is None
    assert get_model("grok-4-6") is None
    assert successor_key("grok-4-6") == "grok-4-7"
    model = get_model("grok-4-7")
    assert model is not None
    assert model.model_id == "x-ai/grok-4.7"
    assert model.family == "Grok"
    assert model.provider is ModelProvider.OPENROUTER
    assert model.supports_vision is True
    assert model.supports_tools is True
    assert model.context_window == 500_000
    assert model.reasoning_levels == (
        ReasoningLevel.LOW,
        ReasoningLevel.MEDIUM,
        ReasoningLevel.HIGH,
    )
    assert model.default_reasoning is ReasoningLevel.MEDIUM
    assert [m.key for m in MODEL_CATALOG if m.family == "Grok"] == ["grok-4-7"]


def test_mistral_large_4_routes_through_openrouter_with_verified_capabilities():
    # Verified against OpenRouter's models and endpoints APIs (2026-10-06):
    # 512K context, 256K output, image input, tools, no reasoning parameter,
    # and Mistral's own endpoint as the only one.
    model = get_model("mistral-large-4")
    assert model is not None
    assert model.label == "Mistral Large 4"
    assert model.model_id == "mistralai/mistral-large-4-0"
    assert model.family == "Mistral"
    assert model_vendor(model) == "Mistral AI"
    assert model.provider is ModelProvider.OPENROUTER
    assert model.supports_vision is True
    assert model.supports_tools is True
    assert model.supports_forced_tool_choice is True
    assert model.context_window == 524_288
    assert model.max_output_tokens == 262_144
    assert model.reasoning_levels == ()
    assert model.default_reasoning is None
    # Weights unpublished until 2026-10-27: structured output stays on tool
    # calls, not prompted JSON.
    assert model.needs_prompted_output is False
    # Ceiling at the rate llm_pricing meters, so a price rise refuses requests
    # instead of under-billing.
    assert model.openrouter_routing.as_provider_block() == {
        "max_price": {"prompt": 0.70, "completion": 2.10}
    }
    assert [m.key for m in MODEL_CATALOG if m.family == "Mistral"] == [
        "mistral-large-4"
    ]
    # Additive: no retired key is read as Mistral Large 4.
    assert "mistral-large-4" not in RETIRED_SUCCESSORS.values()


def test_qwen3_8_routes_through_openrouter_not_digital_ocean():
    # DO's live account carries qwen3.8-max but not the 2.4T A95B weights, so
    # OpenRouter is the only route that can serve it (its cheapest OpenRouter
    # endpoint is in fact DO-served, at the same $2/$6 as every other route).
    # Text-only: OpenRouter reports input_modalities ["text"].
    model = get_model("qwen3-8-2-4t")
    assert model is not None
    assert model.model_id == "qwen/qwen3.8-2.4t-a95b"
    assert model.family == "Qwen"
    assert model.provider is ModelProvider.OPENROUTER
    assert model.supports_vision is False
    assert model.supports_tools is True
    assert model.context_window == 262_144
    assert model.reasoning_levels == (
        ReasoningLevel.LOW,
        ReasoningLevel.MEDIUM,
        ReasoningLevel.HIGH,
    )
    assert model.default_reasoning is ReasoningLevel.MEDIUM


def test_digitalocean_and_zen_providers_are_gone():
    assert {p.name for p in ModelProvider} == {
        "GOOGLE", "OPENAI", "ANTHROPIC", "OPENROUTER",
    }


def test_qwen3_5_397b_serves_from_openrouter():
    model = get_model("qwen3-5-397b")
    assert model.provider is ModelProvider.OPENROUTER
    assert model.model_id == "qwen/qwen3.5-397b-a17b"


def test_kimi_and_minimax_route_to_their_authors_on_openrouter():
    # Verified against GET /api/v1/models/{id}/endpoints on 2026-11-03: the
    # authors' endpoints (tags "moonshotai" and "minimax") are at exactly the
    # Zen rate, and neither declares a quantization, so order + price ceiling
    # is the whole constraint.
    expected = {
        "kimi-k3": ("moonshotai/kimi-k3", "moonshotai", 3.00, 15.00),
        "minimax-m3": ("minimax/minimax-m3", "minimax", 0.30, 1.20),
    }
    for key, (model_id, author, in_cap, out_cap) in expected.items():
        model = get_model(key)
        assert model is not None, key
        assert model.model_id == model_id
        assert model.provider is ModelProvider.OPENROUTER
        assert model.openrouter_routing.as_provider_block() == {
            "order": [author],
            "max_price": {"prompt": in_cap, "completion": out_cap},
        }


def test_prompted_output_follows_the_model_not_the_endpoint():
    """Open weights need prompted JSON wherever they are served.

    Regression guard for the 2026-08-13 moves: gating on provider alone meant
    GLM/DeepSeek silently lost PromptedOutput the moment they moved to
    OpenRouter, while Grok — which shares that provider and DOES handle
    native tool output — must not be forced onto it.
    """
    for key in (
        "glm-5-3-flash",
        "deepseek-v4",
        "qwen3-6-plus",
        "kimi-k3",
        "minimax-m3",
    ):
        model = get_model(key)
        assert model.provider is ModelProvider.OPENROUTER, key
        assert model.needs_prompted_output is True, key

    assert get_model("qwen3-5-397b").needs_prompted_output is True

    # Proprietary models keep native structured output, including Grok, which
    # shares OpenRouter with the open weights.
    for key in ("grok-4-7", "gpt-6-luna", "gemini-4-neon", "gemini-4-hydrogen"):
        assert get_model(key).needs_prompted_output is False, key


def test_keys_are_unique():
    keys = [model.key for model in MODEL_CATALOG]
    assert len(keys) == len(set(keys))


def test_catalog_fits_in_one_discord_select():
    # 25-option Discord limit, leaving room for a "server default" sentinel.
    assert len(MODEL_CATALOG) <= 24


def test_every_family_is_represented():
    present = {model.family for model in MODEL_CATALOG}
    assert present == set(MODEL_FAMILIES)


def test_get_model_round_trips():
    for model in MODEL_CATALOG:
        assert get_model(model.key) is model
        assert is_valid_model_key(model.key) is True


def test_unknown_key_returns_none_and_false():
    assert get_model("does-not-exist") is None
    assert is_valid_model_key("does-not-exist") is False


def test_catalog_by_key_covers_all_entries():
    mapping = catalog_by_key()
    assert set(mapping) == {model.key for model in MODEL_CATALOG}
    assert all(mapping[key].key == key for key in mapping)


def test_provider_routing_by_family():
    for model in MODEL_CATALOG:
        if model.family == "Gemini":
            assert model.provider is ModelProvider.GOOGLE
        elif model.family == "GPT":
            # Luna rides OpenRouter (same OpenAI upstream, half the rate);
            # the rest of the GPT lineup is served direct.
            assert model.provider in (
                ModelProvider.OPENAI,
                ModelProvider.OPENROUTER,
            )
        elif model.family == "Claude":
            # Direct on our own Claude key since 2026-10-17 (#188).
            assert model.provider is ModelProvider.ANTHROPIC
        elif model.family in ("Grok", "Mistral"):
            assert model.provider is ModelProvider.OPENROUTER
        elif model.family in _OPEN_WEIGHTS_FAMILIES:
            # Open weights normally ride DO or Zen, but Qwen3.8 2.4T A95B is on
            # neither account, so it rides OpenRouter like Luna does.
            assert model.provider in (
                *_OPEN_WEIGHTS_PROVIDERS,
                ModelProvider.OPENROUTER,
            )
        else:  # pragma: no cover - guarded by test_catalog_entries_are_well_formed
            raise AssertionError(f"unexpected family {model.family}")


def test_models_by_family_preserves_catalog_order():
    grouped = models_by_family()
    # Every grouped model keeps its relative catalog order within its family.
    for family, models in grouped.items():
        catalog_order = [m for m in MODEL_CATALOG if m.family == family]
        assert models == catalog_order
    # Family keys follow first appearance in the catalog.
    first_seen: list[str] = []
    for model in MODEL_CATALOG:
        if model.family not in first_seen:
            first_seen.append(model.family)
    assert list(grouped) == first_seen
