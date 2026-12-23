"""Cost calculation for research sessions using genai-prices.

Patches missing models into the genai-prices snapshot at import time,
then exposes calc_session_cost() for computing per-session costs.

Chat and compaction costs are calculated once when their usage rows are created
and persisted with those rows. Updating a rate here therefore affects newly
ingested usage only; it does not retroactively reprice existing invoice rows.
"""

from __future__ import annotations

import datetime
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from genai_prices import calc_price
from genai_prices import types
from genai_prices.data_snapshot import find_provider_by_id
from genai_prices.data_snapshot import get_snapshot

from smarter_dev.shared.request_usage import RequestTokens

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Patch missing models into the genai-prices snapshot
# ---------------------------------------------------------------------------

_snapshot = get_snapshot()


# Every patch applied, so tests can check each one still prices something.
_PATCHES: list[tuple[str, types.ModelInfo]] = []


def _patch_provider(
    provider_id: str, model: types.ModelInfo, *, ahead_of_library: bool = False
) -> None:
    provider = find_provider_by_id(_snapshot.providers, provider_id)
    if provider is not None:
        if ahead_of_library:
            provider.models.insert(0, model)
        else:
            provider.models.append(model)
        _PATCHES.append((provider_id, model))


# Patched ids that genai-prices also ships. A patch is APPENDED after the
# library's own entries, so the library's entry is found first and prices the
# id itself (and the dated snapshots its clause lists), long-context tier and
# all. These patches still price the other ids under their prefix, which the
# library's exact-id clauses miss, so they stay. All are retired or priced the
# same by the library, and usage costs are persisted at ingest, so no settled
# row changes. A guard test fails when this set drifts from the snapshot or a
# patch no longer prices anything (#5).
_LIBRARY_PRICES_OWN_ID = frozenset(
    {
        "gemini-3-flash-preview",
        "gemini-3.1-flash-lite",
        "gemini-4-argon",
        "gemini-3.5-flash",
        "gemini-2.5-flash-preview-tts",
        "gpt-5.4-nano",
        "gpt-5.4-mini",
        "gpt-5.4",
        "gpt-5.5",
        "gpt-5.6-luna",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
    }
)


# Gemini 3.1 Flash Lite (GA + preview prefix). Its
# direct pins moved to GPT-6 Luna on 2026-09-24; kept for the usage rows it
# wrote.
# genai-prices prices the id itself; this patch prices only other ids under
# its prefix (see _LIBRARY_PRICES_OWN_ID).
_patch_provider(
    "google",
    types.ModelInfo(
        id="gemini-3.1-flash-lite",
        match=types.ClauseStartsWith(starts_with="gemini-3.1-flash-lite"),
        prices=types.ModelPrice(
            input_mtok=Decimal("0.25"),
            output_mtok=Decimal("1.50"),
            cache_read_mtok=Decimal("0.025"),
        ),
    ),
)

# Gemini 3 Flash Preview. Its direct pins moved to
# Gemini 3.8 Flash on 2026-09-24; kept for the usage rows it wrote.
# genai-prices prices the id itself; this patch prices only other ids under
# its prefix (see _LIBRARY_PRICES_OWN_ID).
_patch_provider(
    "google",
    types.ModelInfo(
        id="gemini-3-flash-preview",
        match=types.ClauseStartsWith(starts_with="gemini-3-flash"),
        prices=types.ModelPrice(
            input_mtok=Decimal("0.15"),
            output_mtok=Decimal("0.60"),
            cache_read_mtok=Decimal("0.0375"),
        ),
    ),
)

# Gemini 3.5 Flash. Retired as a selectable model (replaced by 3.6 Flash).
# genai-prices prices the id itself; this patch prices only other ids under
# its prefix (see _LIBRARY_PRICES_OWN_ID).
_patch_provider(
    "google",
    types.ModelInfo(
        id="gemini-3.5-flash",
        match=types.ClauseStartsWith(starts_with="gemini-3.5-flash"),
        prices=types.ModelPrice(
            input_mtok=Decimal("1.50"),
            output_mtok=Decimal("9.00"),
            cache_read_mtok=Decimal("0.15"),
        ),
    ),
)

# Gemini 3.5 Flash Lite and 3.6, 3.7 and 3.8 Flash are priced by genai-prices
# itself, at the rates this module used to patch in: 3.6-3.8 Flash at the
# $0.75/$3.75/$0.075 promotional rate through 2026-12-31, and the library
# already carries 3.8 Flash's 2027-01-01 reversion to $1.50/$7.50/$0.15. Their
# patches never applied (the library's identical prefixes match first) and were
# removed in #5. Only 3.8 Flash is live.

# Gemini 3.1 Pro — base tier (up to 200K input tokens). Google applies
# $4/$18 long-context pricing above 200K; the current usage ledger does not
# expose the threshold split, so admission uses the documented base rate.
# https://ai.google.dev/gemini-api/docs/pricing
_patch_provider(
    "google",
    types.ModelInfo(
        id="gemini-3.1-pro",
        match=types.ClauseStartsWith(starts_with="gemini-3.1-pro"),
        prices=types.ModelPrice(
            input_mtok=Decimal("2.00"),
            output_mtok=Decimal("12.00"),
            cache_read_mtok=Decimal("0.20"),
        ),
    ),
)

# Gemini 4 Argon — admitted 2026-10-16. Promotional rate through 2026-11-30:
# $2/M input, $10/M output (thinking included), $0.10/M cached reads. On
# 2026-12-01 every rate doubles to $4/$20/$0.20. No prompt-length tier, and
# only implicit caching, so there is no cache write.
# https://ai.google.dev/gemini-api/docs/pricing
# genai-prices prices the id itself since 0.1.10 (#188's upgrade), at these
# rates and with the 2026-12-01 doubling dated in, so the library's entry is
# the one that applies; this patch prices only other ids under its prefix
# (see _LIBRARY_PRICES_OWN_ID).
_patch_provider(
    "google",
    types.ModelInfo(
        id="gemini-4-argon",
        match=types.ClauseStartsWith(starts_with="gemini-4-argon"),
        prices=types.ModelPrice(
            input_mtok=Decimal("2.00"),
            output_mtok=Decimal("10.00"),
            cache_read_mtok=Decimal("0.10"),
        ),
    ),
)

# Gemini 4 Hydrogen, Neon and Carbon — admitted 2026-11-21 (#489). Standard-tier
# rates per M from https://aistudio.google.com/docs/pricing (ai.google.dev
# redirects there), read 2026-11-21: no prompt-length tiers, implicit caching
# only. genai-prices does not know them yet, so they are patched ahead of the
# library; once it ships them, add the ids to _LIBRARY_PRICES_OWN_ID.
for _gemini_4_id, _in, _out, _cache in (
    ("gemini-4-hydrogen", "1.50", "7.50", "0.075"),
    ("gemini-4-neon", "3.00", "15.00", "0.15"),
):
    _patch_provider(
        "google",
        types.ModelInfo(
            id=_gemini_4_id,
            match=types.ClauseStartsWith(starts_with=_gemini_4_id),
            prices=types.ModelPrice(
                input_mtok=Decimal(_in),
                output_mtok=Decimal(_out),
                cache_read_mtok=Decimal(_cache),
            ),
        ),
        ahead_of_library=True,
    )

# Carbon's launch rate is $2/$10/$0.10 through 2026-11-30 and doubles to
# $4/$20/$0.20 on 2026-12-01, dated the way genai-prices dates Argon's change.
_patch_provider(
    "google",
    types.ModelInfo(
        id="gemini-4-carbon",
        match=types.ClauseStartsWith(starts_with="gemini-4-carbon"),
        prices=[
            types.ConditionalPrice(
                constraint=None,
                prices=types.ModelPrice(
                    input_mtok=Decimal("2.00"),
                    output_mtok=Decimal("10.00"),
                    cache_read_mtok=Decimal("0.10"),
                ),
            ),
            types.ConditionalPrice(
                constraint=types.StartDateConstraint(
                    start_date=datetime.date(2026, 12, 1)
                ),
                prices=types.ModelPrice(
                    input_mtok=Decimal("4.00"),
                    output_mtok=Decimal("20.00"),
                    cache_read_mtok=Decimal("0.20"),
                ),
            ),
        ],
    ),
    ahead_of_library=True,
)

# GPT-5.4 Nano
# genai-prices prices the id itself; this patch prices only other ids under
# its prefix (see _LIBRARY_PRICES_OWN_ID).
_patch_provider(
    "openai",
    types.ModelInfo(
        id="gpt-5.4-nano",
        match=types.ClauseStartsWith(starts_with="gpt-5.4-nano"),
        prices=types.ModelPrice(
            input_mtok=Decimal("0.20"),
            output_mtok=Decimal("1.25"),
            cache_read_mtok=Decimal("0.02"),
        ),
    ),
)

# Gemini 2.5 Flash Preview TTS.
# Pricing per Google's docs (Gemini 2.5 Flash TTS preview tier):
#   text input  ~$0.50/M tokens
#   audio output ~$10.00/M tokens (1M tokens ≈ ~700-1k seconds @ 24kHz)
# These are approximations — the operator should true up against real bills
# if needed.
# genai-prices prices the id itself; this patch prices only other ids under
# its prefix (see _LIBRARY_PRICES_OWN_ID).
_patch_provider(
    "google",
    types.ModelInfo(
        id="gemini-2.5-flash-preview-tts",
        match=types.ClauseStartsWith(starts_with="gemini-2.5-flash-preview-tts"),
        prices=types.ModelPrice(
            input_mtok=Decimal("0.50"),
            output_mtok=Decimal("10.00"),
        ),
    ),
)

# Gemini 3.8 Flash TTS (Discord voice messages; replaces
# gemini-2.5-flash-preview-tts, which Google shuts down on 2026-12-18).
# Rates per Google's Gemini API pricing page (https://aistudio.google.com/docs/pricing,
# Standard tier, read 2026-12-01): text input $0.50/M and audio output $9.00/M
# through 2026-12-31, doubling to $1.00/$18.00 on 2027-01-01. Audio output is
# 25 tokens per second of audio.
# Placed ahead of the library on purpose: genai-prices has no TTS entry for this
# id, so its "gemini-3.8-flash" prefix would price it at the chat model's rates.
_patch_provider(
    "google",
    types.ModelInfo(
        id="gemini-3.8-flash-tts",
        match=types.ClauseStartsWith(starts_with="gemini-3.8-flash-tts"),
        prices=[
            types.ConditionalPrice(
                constraint=None,
                prices=types.ModelPrice(
                    input_mtok=Decimal("0.50"),
                    output_mtok=Decimal("9.00"),
                ),
            ),
            types.ConditionalPrice(
                constraint=types.StartDateConstraint(
                    start_date=datetime.date(2027, 1, 1)
                ),
                prices=types.ModelPrice(
                    input_mtok=Decimal("1.00"),
                    output_mtok=Decimal("18.00"),
                ),
            ),
        ],
    ),
    ahead_of_library=True,
)

# GPT Image 2.6 Sunburst (the proactive agent's pictures; the Images API reports
# usage as text-prompt input tokens plus image output tokens). Rates per
# OpenAI's model page (https://developers.openai.com/api/docs/models/gpt-image-2.6-sunburst,
# read 2026-12-01): text input $5.00/M and image output $30.00/M. Image input
# ($8.00/M) and cached rates are not used: the agent sends a text prompt only.
# A medium 1536x1024 picture is about 460 tokens in and 1,130 out, near $0.036.
# genai-prices has no entry for this id, so without this patch a row prices at $0.
_patch_provider(
    "openai",
    types.ModelInfo(
        id="gpt-image-2.6-sunburst",
        match=types.ClauseStartsWith(starts_with="gpt-image-2.6-sunburst"),
        prices=types.ModelPrice(
            input_mtok=Decimal("5.00"),
            output_mtok=Decimal("30.00"),
        ),
    ),
    ahead_of_library=True,
)

# GPT-5.5 — official legacy rate. Retired for GPT-6 Sol on 2026-09-24; kept
# for the usage rows it wrote. Long-context requests above 272K input
# tokens receive a 2x input / 1.5x output multiplier that cannot be separated
# from aggregate provider usage, so this is the documented base rate.
# https://developers.openai.com/api/docs/models/gpt-5.5
# genai-prices prices the id itself; this patch prices only other ids under
# its prefix (see _LIBRARY_PRICES_OWN_ID).
_patch_provider(
    "openai",
    types.ModelInfo(
        id="gpt-5.5",
        match=types.ClauseStartsWith(starts_with="gpt-5.5"),
        prices=types.ModelPrice(
            input_mtok=Decimal("5.00"),
            output_mtok=Decimal("30.00"),
            cache_read_mtok=Decimal("0.50"),
        ),
    ),
)

# GPT-5.6 Luna DIRECT-OpenAI rates, effective 2026-07-30 after OpenAI's 80%
# price cut. Luna moved to the OpenRouter route on 2026-08-06 (see
# _OPENROUTER_PRICES) and was retired for GPT-6 Luna on 2026-09-24; this patch
# stays so rows written before the move keep pricing at OpenAI's own rates.
# genai-prices prices the id itself; this patch prices only other ids under
# its prefix (see _LIBRARY_PRICES_OWN_ID).
_patch_provider(
    "openai",
    types.ModelInfo(
        id="gpt-5.6-luna",
        match=types.ClauseStartsWith(starts_with="gpt-5.6-luna"),
        prices=types.ModelPrice(
            input_mtok=Decimal("0.20"),
            output_mtok=Decimal("1.20"),
            cache_read_mtok=Decimal("0.02"),
            cache_write_mtok=Decimal("0.25"),
        ),
    ),
)

# GPT-5.6 Sol — retired for GPT-6 Sol on 2026-09-24; kept for the usage rows
# it wrote. Explicit cache writes are 1.25x
# uncached input and cache reads are 10% of uncached input.
# https://developers.openai.com/api/docs/models/gpt-5.6-sol
# genai-prices prices the id itself; this patch prices only other ids under
# its prefix (see _LIBRARY_PRICES_OWN_ID).
_patch_provider(
    "openai",
    types.ModelInfo(
        id="gpt-5.6-sol",
        match=types.ClauseStartsWith(starts_with="gpt-5.6-sol"),
        prices=types.ModelPrice(
            input_mtok=Decimal("5.00"),
            output_mtok=Decimal("30.00"),
            cache_read_mtok=Decimal("0.50"),
            cache_write_mtok=Decimal("6.25"),
        ),
    ),
)

# GPT-5.6 Terra. Rates effective 2026-07-30
# after OpenAI's 20% price cut. Retired for GPT-6 Sol on 2026-09-24; kept for
# the usage rows that carry its wire id.
# genai-prices prices the id itself; this patch prices only other ids under
# its prefix (see _LIBRARY_PRICES_OWN_ID).
_patch_provider(
    "openai",
    types.ModelInfo(
        id="gpt-5.6-terra",
        match=types.ClauseStartsWith(starts_with="gpt-5.6-terra"),
        prices=types.ModelPrice(
            input_mtok=Decimal("2.00"),
            output_mtok=Decimal("12.00"),
            cache_read_mtok=Decimal("0.20"),
            cache_write_mtok=Decimal("2.50"),
        ),
    ),
)

# GPT-6 Luna, GPT-6 Sol and GPT-6.1 Sol are ahead of genai-prices, which has
# priced all three since 0.1.9 at the same base rates but with the >272K tier
# built in. The library applies its tier to whatever count it is handed, and
# most callers hand it a turn's total across several requests, the surcharge
# _LONG_CONTEXT_TIERS exists to avoid; a per-request price would also take the
# tier twice. These base-rate patches therefore go ahead of the library's
# entries, and _LONG_CONTEXT_TIERS stays the one place the tier is applied.
#
# GPT-6 Sol — retired for GPT-6.1 Sol on 2026-09-29; kept for the usage rows
# it wrote. Cache writes are 1.25x uncached input
# and cache reads are 10% of uncached input. Prompts above 272K input tokens
# are billed at 2x input/cache and 1.5x output for the whole request; this is
# the base rate, and _LONG_CONTEXT_TIERS carries the tier.
# https://developers.openai.com/api/docs/models/gpt-6-sol
_patch_provider(
    "openai",
    types.ModelInfo(
        id="gpt-6-sol",
        match=types.ClauseStartsWith(starts_with="gpt-6-sol"),
        prices=types.ModelPrice(
            input_mtok=Decimal("2.00"),
            output_mtok=Decimal("10.00"),
            cache_read_mtok=Decimal("0.20"),
            cache_write_mtok=Decimal("2.50"),
        ),
    ),
    ahead_of_library=True,
)

# GPT-6.1 Sol — replaced GPT-6 Sol on 2026-09-29
# (#37). Same input, output and cache-write rates as 6 Sol, but cached input is
# $0.10 (5% of input) where 6 Sol's is $0.20. Same >272K long-context tier,
# carried by _LONG_CONTEXT_TIERS. Its own prefix: "gpt-6-sol" does not match
# "gpt-6.1-sol", so neither patch prices the other's rows.
# https://developers.openai.com/api/docs/models/gpt-6.1-sol
_patch_provider(
    "openai",
    types.ModelInfo(
        id="gpt-6.1-sol",
        match=types.ClauseStartsWith(starts_with="gpt-6.1-sol"),
        prices=types.ModelPrice(
            input_mtok=Decimal("2.00"),
            output_mtok=Decimal("10.00"),
            cache_read_mtok=Decimal("0.10"),
            cache_write_mtok=Decimal("2.50"),
        ),
    ),
    ahead_of_library=True,
)

# GPT-6.2 Sol — joined 2026-11-21 (#494). Same rates as 6.1 Sol.
# >272K input bills 2x input/cache and 1.5x output, carried by
# _LONG_CONTEXT_TIERS.
# https://developers.openai.com/api/docs/models/gpt-6.2-sol
_patch_provider(
    "openai",
    types.ModelInfo(
        id="gpt-6.2-sol",
        match=types.ClauseStartsWith(starts_with="gpt-6.2-sol"),
        prices=types.ModelPrice(
            input_mtok=Decimal("2.00"),
            output_mtok=Decimal("10.00"),
            cache_read_mtok=Decimal("0.10"),
            cache_write_mtok=Decimal("2.50"),
        ),
    ),
    ahead_of_library=True,
)

# GPT-6.2 Astra — joined 2026-11-21 (#494). 30-minute cache writes; 12-hour writes are $20.
# >272K input bills 2x input/cache and 1.5x output, carried by
# _LONG_CONTEXT_TIERS.
# https://developers.openai.com/api/docs/models/gpt-6.2-astra
_patch_provider(
    "openai",
    types.ModelInfo(
        id="gpt-6.2-astra",
        match=types.ClauseStartsWith(starts_with="gpt-6.2-astra"),
        prices=types.ModelPrice(
            input_mtok=Decimal("8.00"),
            output_mtok=Decimal("40.00"),
            cache_read_mtok=Decimal("0.40"),
            cache_write_mtok=Decimal("10.00"),
        ),
    ),
    ahead_of_library=True,
)

# GPT-6.1 Terra — joined 2026-11-21 (#494). 30-minute cache writes; 12-hour writes are $2.50.
# >272K input bills 2x input/cache and 1.5x output, carried by
# _LONG_CONTEXT_TIERS.
# https://developers.openai.com/api/docs/models/gpt-6.1-terra
_patch_provider(
    "openai",
    types.ModelInfo(
        id="gpt-6.1-terra",
        match=types.ClauseStartsWith(starts_with="gpt-6.1-terra"),
        prices=types.ModelPrice(
            input_mtok=Decimal("1.00"),
            output_mtok=Decimal("5.00"),
            cache_read_mtok=Decimal("0.05"),
            cache_write_mtok=Decimal("1.25"),
        ),
    ),
    ahead_of_library=True,
)

# GPT-6 Luna — served by OpenAI directly, the
# server-default chat model since 2026-09-24. Same cache ratios and same
# >272K-input long-context multiplier as GPT-6 Sol, carried by
# _LONG_CONTEXT_TIERS.
# https://developers.openai.com/api/docs/models/gpt-6-luna
_patch_provider(
    "openai",
    types.ModelInfo(
        id="gpt-6-luna",
        match=types.ClauseStartsWith(starts_with="gpt-6-luna"),
        prices=types.ModelPrice(
            input_mtok=Decimal("0.10"),
            output_mtok=Decimal("0.50"),
            cache_read_mtok=Decimal("0.01"),
            cache_write_mtok=Decimal("0.125"),
        ),
    ),
    ahead_of_library=True,
)

# GPT-5.4 Mini — keep this more-specific prefix ahead of standard GPT-5.4.
# Retired for GPT-6 Luna on 2026-09-24; kept for the usage rows it wrote.
# genai-prices prices the id itself; this patch prices only other ids under
# its prefix (see _LIBRARY_PRICES_OWN_ID).
_patch_provider(
    "openai",
    types.ModelInfo(
        id="gpt-5.4-mini",
        match=types.ClauseStartsWith(starts_with="gpt-5.4-mini"),
        prices=types.ModelPrice(
            input_mtok=Decimal("0.75"),
            output_mtok=Decimal("4.50"),
            cache_read_mtok=Decimal("0.075"),
        ),
    ),
)

# GPT-5.4 (standard). Retired for GPT-6 Sol on
# 2026-09-24; kept for the usage rows it wrote.
# NOTE: must come after mini/nano so the more specific matches win.
# genai-prices prices the id itself; this patch prices only other ids under
# its prefix (see _LIBRARY_PRICES_OWN_ID).
_patch_provider(
    "openai",
    types.ModelInfo(
        id="gpt-5.4",
        match=types.ClauseStartsWith(starts_with="gpt-5.4"),
        prices=types.ModelPrice(
            input_mtok=Decimal("2.50"),
            output_mtok=Decimal("15.00"),
            cache_read_mtok=Decimal("0.25"),
        ),
    ),
)


# Claude Opus 5 and Sonnet 5 are priced by genai-prices itself, at the rates
# this module used to patch in ($5/$25 and Sonnet's $2/$10 introductory rate,
# 1.25x cache writes, 10% cache reads). Their patches never applied and were
# removed in #5; settled rows keep the cost persisted at ingest.


# ---------------------------------------------------------------------------
# Claude, direct from Anthropic
# ---------------------------------------------------------------------------
# Direct Claude pricing (#188, #582). USD per million tokens from
# https://platform.claude.com/docs/en/about-claude/pricing.
#
# Cache writes are priced at the 1-HOUR rate (2x input), not the 5-minute one
# (1.25x). Every breakpoint model_router sends to these models is a 1-hour
# breakpoint (ANTHROPIC_CACHE_TTL), so every write is a 1-hour write, and the
# usage ledger keeps one cache-write count with no TTL split. If a 5-minute
# breakpoint is ever added, that ledger needs the split first.
#
# Cache reads on Opus 5.5/5.6 and Sonnet 5.5 are 0.05x input ($0.20 and $0.10);
# Haiku 5.5 keeps 0.1x. Use this table before genai-prices, which assumes
# 5-minute cache writes.
_ANTHROPIC_PRICES: dict[str, types.ModelPrice] = {
    "claude-opus-5-6": types.ModelPrice(
        input_mtok=Decimal("4.00"),
        output_mtok=Decimal("20.00"),
        cache_read_mtok=Decimal("0.20"),
        cache_write_mtok=Decimal("8.00"),
    ),
    "claude-opus-5-5": types.ModelPrice(
        input_mtok=Decimal("4.00"),
        output_mtok=Decimal("20.00"),
        cache_read_mtok=Decimal("0.20"),
        cache_write_mtok=Decimal("8.00"),
    ),
    "claude-sonnet-5-5": types.ModelPrice(
        input_mtok=Decimal("2.00"),
        output_mtok=Decimal("10.00"),
        cache_read_mtok=Decimal("0.10"),
        cache_write_mtok=Decimal("4.00"),
    ),
    # Base tier, prompts up to 100,000 tokens; above that every rate is 5x
    # (_LONG_CONTEXT_TIERS).
    "claude-haiku-5-5": types.ModelPrice(
        input_mtok=Decimal("0.10"),
        output_mtok=Decimal("0.50"),
        cache_read_mtok=Decimal("0.01"),
        cache_write_mtok=Decimal("0.20"),
    ),
}


# ---------------------------------------------------------------------------
# DigitalOcean serverless inference pricing
# ---------------------------------------------------------------------------
# genai-prices has no DigitalOcean provider, and DO resells these open-weight
# models at its own rates (not the origin vendors'), so they are priced
# directly from this table. USD per million tokens, from
# https://docs.digitalocean.com/products/inference/details/pricing/ (2026-07).

_DIGITALOCEAN_PRICES: dict[str, types.ModelPrice] = {
    # Retired from the catalog on 2026-08-02 (superseded by Kimi K3 on Zen).
    # Kept because rows written while it was selectable still carry this id.
    "kimi-k2.6": types.ModelPrice(
        input_mtok=Decimal("0.76"),
        output_mtok=Decimal("3.20"),
        cache_read_mtok=Decimal("0.19"),
    ),
    "glm-5.2": types.ModelPrice(
        input_mtok=Decimal("1.05"),
        output_mtok=Decimal("4.40"),
        cache_read_mtok=Decimal("0.21"),
    ),
    "deepseek-4-flash": types.ModelPrice(
        input_mtok=Decimal("0.112"),
        output_mtok=Decimal("0.224"),
        cache_read_mtok=Decimal("0.028"),
    ),
    "gemma-4-31B-it": types.ModelPrice(
        input_mtok=Decimal("0.18"),
        output_mtok=Decimal("0.50"),
    ),
    # Re-read from DO's live pricing page on 2026-08-13. DO cut this rate from
    # $0.385/$2.45 after the table was first written on 2026-07-21 (the
    # 2026-07-24 Wayback snapshot still shows the old figure, so the original
    # entry was right when recorded). Rows written before this edit keep the
    # rate they were costed at; only new usage prices at the cut rate.
    "qwen3.5-397b-a17b": types.ModelPrice(
        input_mtok=Decimal("0.302"),
        output_mtok=Decimal("1.925"),
        cache_read_mtok=Decimal("0.111"),
    ),
}

# Models served through OpenRouter. USD per million tokens;
# cache is cached-input/read pricing. Cache writes bill at the input rate
# unless a cache_write_mtok tier is supplied.
# Rates read from GET https://openrouter.ai/api/v1/models (2026-08).
_OPENROUTER_PRICES: dict[str, types.ModelPrice] = {
    # Luna moved here from direct OpenAI on 2026-08-06: the same OpenAI
    # upstream at half the rate. Retired for GPT-6 Luna (direct) on 2026-09-24;
    # kept for the rows written while it served. OpenRouter's long-context override (>272K
    # prompt tokens: $0.20/$0.90) has no tier here; chat compacts far below
    # 272K, so the base rate is the honest one for our traffic.
    "openai/gpt-5.6-luna": types.ModelPrice(
        input_mtok=Decimal("0.10"),
        output_mtok=Decimal("0.60"),
        cache_read_mtok=Decimal("0.01"),
        cache_write_mtok=Decimal("0.125"),
    ),
    "poolside/laguna-xs-2.1": types.ModelPrice(
        input_mtok=Decimal("0.06"),
        output_mtok=Decimal("0.12"),
        cache_read_mtok=Decimal("0.03"),
    ),
    # Laguna S left the catalog on 2026-08-13; kept so rows written while it
    # was selectable keep pricing at the rate they ran under.
    "poolside/laguna-s-2.1": types.ModelPrice(
        input_mtok=Decimal("0.10"),
        output_mtok=Decimal("0.20"),
        cache_read_mtok=Decimal("0.01"),
    ),
    # Grok 4.5 doubles every rate once a single prompt exceeds 200K tokens
    # ($4/$12/$0.60). This table has no length tier, so long-context turns
    # under-bill; chat compacts well below 200K, so the base rate is the
    # honest one for our traffic. Retired 2026-08-13 in favour of 4.6; kept
    # for historical rows.
    "x-ai/grok-4.5": types.ModelPrice(
        input_mtok=Decimal("2.00"),
        output_mtok=Decimal("6.00"),
        cache_read_mtok=Decimal("0.30"),
    ),
    # Grok 4.6 carries 4.5's headline rate and the same >200K doubling
    # ($4/$12/$1.00), but charges more for cached reads: $0.50 against $0.30.
    # Retired 2026-09-24 in favour of 4.7; kept for historical rows.
    "x-ai/grok-4.6": types.ModelPrice(
        input_mtok=Decimal("2.00"),
        output_mtok=Decimal("6.00"),
        cache_read_mtok=Decimal("0.50"),
    ),
    # Grok 4.7 undercuts 4.6 by 20% on every axis — $1.60/$4.80/$0.40 — and
    # keeps the same >200K doubling ($3.20/$9.60/$0.80), priced from
    # _LONG_CONTEXT_TIERS for single requests only. Read from GET
    # https://openrouter.ai/api/v1/models on 2026-09-24.
    "x-ai/grok-4.7": types.ModelPrice(
        input_mtok=Decimal("1.60"),
        output_mtok=Decimal("4.80"),
        cache_read_mtok=Decimal("0.40"),
    ),
    # Claude Sonnet 5.5, added 2026-09-28; moved to the direct Anthropic API
    # on 2026-10-17 (_ANTHROPIC_PRICES) and kept for the rows written before.
    # Read from GET
    # https://openrouter.ai/api/v1/models and its /endpoints on 2026-09-28:
    # every endpoint (anthropic, claude-on-aws, amazon-bedrock) quotes
    # $2/$10, $0.20 cache reads and $2.50 five-minute cache writes — the same
    # as Anthropic's own price list — with no long-context tier across the 1M
    # window. One-hour writes ($4) and batch rates have no column here; chat
    # sends no one-hour cache breakpoints and never batches.
    "anthropic/claude-sonnet-5.5": types.ModelPrice(
        input_mtok=Decimal("2.00"),
        output_mtok=Decimal("10.00"),
        cache_read_mtok=Decimal("0.20"),
        cache_write_mtok=Decimal("2.50"),
    ),
    # Claude Haiku 5.5, added 2026-10-07; moved to the direct Anthropic API
    # on 2026-10-17 (_ANTHROPIC_PRICES) and kept for the rows written before.
    # Read from GET
    # https://openrouter.ai/api/v1/models and its /endpoints on 2026-10-07:
    # Anthropic's only endpoint quotes $0.10/$0.50, $0.01 cache reads and
    # $0.125 five-minute cache writes — Anthropic's own price list — with an
    # override from 100K prompt tokens at 5x every rate, priced from
    # _LONG_CONTEXT_TIERS for single requests. One-hour writes ($0.20) have no
    # column here; chat sends no one-hour cache breakpoints.
    "anthropic/claude-haiku-5.5": types.ModelPrice(
        input_mtok=Decimal("0.10"),
        output_mtok=Decimal("0.50"),
        cache_read_mtok=Decimal("0.01"),
        cache_write_mtok=Decimal("0.125"),
    ),
    # Mistral Large 4, added 2026-10-06. Read from OpenRouter's /endpoints on
    # 2026-12-23: Mistral's only endpoint quotes $0.70/$2.10 and $0.07 cache
    # reads (it launched at $0.68/$2.09). This records what OpenRouter bills
    # today, and the catalog's routing ceiling matches it; when the price
    # moves, update both together. No cache-write
    # rate and no long-context tier across the 512K window.
    "mistralai/mistral-large-4-0": types.ModelPrice(
        input_mtok=Decimal("0.70"),
        output_mtok=Decimal("2.10"),
        cache_read_mtok=Decimal("0.07"),
    ),
    # Qwen3.8 2.4T A95B. Every OpenRouter endpoint quotes the same rate, so
    # there is no route-dependent price to model here.
    "qwen/qwen3.8-2.4t-a95b": types.ModelPrice(
        input_mtok=Decimal("2.00"),
        output_mtok=Decimal("6.00"),
        cache_read_mtok=Decimal("0.20"),
    ),
    # --- Moved off Zen / Digital Ocean onto author-precision routes 2026-08-13.
    #
    # These rates are MEASURED, not quoted. OpenRouter load-balances across every
    # endpoint a model's OpenRouterRouting admits rather than always taking the
    # cheapest, so the headline price of the endpoint we would prefer is not what
    # traffic actually bills at. Each figure below is the endpoint that served
    # the majority of a 6-request sample on 2026-08-13, and each is bounded above
    # by that entry's max_price ceiling.
    #
    # This table holds ONE rate per wire id, so it cannot represent a pool
    # honestly — a turn served by a different endpoint in the pool bills at this
    # rate regardless. The durable fix is to read the exact per-call figure that
    # OpenRouter already returns on ``usage.cost`` instead of inferring it here.
    #
    # Gemma 4 31B, retired from the catalog 2026-12-23 and kept for historical
    # rows: bf16 pool, sampled across open-inference/coreweave/venice/novita
    # ($0.08-$0.14 in, $0.34-$0.40 out). Priced mid-pool. Still under DO's
    # $0.18/$0.50, which was undeclared precision.
    "google/gemma-4-31b-it": types.ModelPrice(
        input_mtok=Decimal("0.12"),
        output_mtok=Decimal("0.36"),
        cache_read_mtok=Decimal("0.09"),
    ),
    # Qwen3.6 Plus: Alibaba's own and only endpoint, so this rate is exact — no
    # pool, nothing to average. No cache tier published, so cached reads fall
    # through to the input rate.
    "qwen/qwen3.6-plus": types.ModelPrice(
        input_mtok=Decimal("0.325"),
        output_mtok=Decimal("1.95"),
    ),
    # Qwen3.5 397B moved here from DigitalOcean inference (#484); OpenRouter's
    # listed rate (2026-11-20), including its published cache-read price.
    "qwen/qwen3.5-397b-a17b": types.ModelPrice(
        input_mtok=Decimal("0.45"),
        output_mtok=Decimal("3.00"),
        cache_read_mtok=Decimal("0.22"),
    ),
    # GLM-5.2: fp8 pool. Sampling never reached sail-research's $0.50/$3.15 —
    # gmicloud and novita split every request at ~$0.742/$2.332, so that is what
    # this bills at. Against Z.AI's own $1.40/$4.40 for the same fp8 build.
    # Retired from the catalog 2026-08-27 in favour of GLM-5.3-Flash; kept
    # because rows written while it was selectable still carry this id.
    "z-ai/glm-5.2": types.ModelPrice(
        input_mtok=Decimal("0.742"),
        output_mtok=Decimal("2.332"),
        cache_read_mtok=Decimal("0.1378"),
    ),
    # GLM-5.3-Flash: unlike 5.2's pool, every endpoint the catalog's routing
    # admits (parasail, reka, deepinfra, baseten, gmicloud, modal, io-net,
    # cloudflare) quotes the identical flat rate — no sampling needed, this is
    # the declared price on every one of them (2026-08-27).
    "z-ai/glm-5.3-flash": types.ModelPrice(
        input_mtok=Decimal("0.15"),
        output_mtok=Decimal("0.50"),
        cache_read_mtok=Decimal("0.03"),
    ),
    # DeepSeek V4 Pro: the catalog's price ceiling, siliconflow/fp8's rate
    # (/endpoints, 2026-12-23). baidu/fp8 bills a little less ($0.755/$1.511 and
    # a floating discount), so this can overstate a turn but never understate
    # it. Was $0.4225/$0.845 until 2026-12-23; costs are stored per turn, so
    # earlier turns keep the rate they were recorded at.
    "deepseek/deepseek-v4-pro": types.ModelPrice(
        input_mtok=Decimal("0.90"),
        output_mtok=Decimal("1.70"),
        cache_read_mtok=Decimal("0.08"),
    ),
    # DeepSeek V4 Flash: streamlake/fp8 served 6 of 6, never the authors' own
    # endpoint — consistent with DeepSeek rate-limiting heavy callers. So the
    # authors' $0.0028 cache read is NOT what we get; streamlake's $0.0173 is,
    # which still beats the $0.028 Zen charged, at 38% less input and output.
    "deepseek/deepseek-v4-flash": types.ModelPrice(
        input_mtok=Decimal("0.0867"),
        output_mtok=Decimal("0.1733"),
        cache_read_mtok=Decimal("0.0173"),
    ),
    # Kimi K3 and MiniMax M3 moved from Zen on 2026-11-03. Both route to the
    # authors' own endpoints first with a price ceiling at the authors' rate,
    # so these are the exact figures Zen charged for the same endpoints; a
    # fallback can only come in at or below them.
    "moonshotai/kimi-k3": types.ModelPrice(
        input_mtok=Decimal("3.00"),
        output_mtok=Decimal("15.00"),
        cache_read_mtok=Decimal("0.30"),
    ),
    "minimax/minimax-m3": types.ModelPrice(
        input_mtok=Decimal("0.30"),
        output_mtok=Decimal("1.20"),
        cache_read_mtok=Decimal("0.06"),
    ),
}

# OpenCode Zen models. USD per million tokens, from
# https://opencode.ai/docs/zen/#pricing (2026-07). Nothing has been served from
# Zen since 2026-11-03 (Kimi K3 and MiniMax M3 were the last to leave); every
# row here is historical and kept so usage rows written while a model WAS on
# Zen still price instead of falling through. "laguna-s-2.1-free" is a
# limited-time free tier and prices at zero on every axis; it is listed
# explicitly rather than omitted so a free turn resolves to Decimal("0")
# instead of falling through to genai-prices, which does not know the id.
_OPENCODE_ZEN_PRICES: dict[str, types.ModelPrice] = {
    "kimi-k3": types.ModelPrice(
        input_mtok=Decimal("3.00"),
        output_mtok=Decimal("15.00"),
        cache_read_mtok=Decimal("0.30"),
    ),
    "minimax-m3": types.ModelPrice(
        input_mtok=Decimal("0.30"),
        output_mtok=Decimal("1.20"),
        cache_read_mtok=Decimal("0.06"),
    ),
    "qwen3.6-plus": types.ModelPrice(
        input_mtok=Decimal("0.50"),
        output_mtok=Decimal("3.00"),
        cache_read_mtok=Decimal("0.05"),
    ),
    "glm-5.2": types.ModelPrice(
        input_mtok=Decimal("1.40"),
        output_mtok=Decimal("4.40"),
        cache_read_mtok=Decimal("0.26"),
    ),
    "deepseek-v4-flash": types.ModelPrice(
        input_mtok=Decimal("0.14"),
        output_mtok=Decimal("0.28"),
        cache_read_mtok=Decimal("0.028"),
    ),
    # No longer in the catalog — Laguna S went back to OpenRouter's paid route
    # after the free pool throttled. Kept because rows written while it WAS
    # selectable still carry this id, and dropping it would fall them through to
    # genai-prices, which does not know it.
    "laguna-s-2.1-free": types.ModelPrice(
        input_mtok=Decimal("0"),
        output_mtok=Decimal("0"),
        cache_read_mtok=Decimal("0"),
    ),
}

# TypeSafe classifiers. USD per million tokens, Jev's list price: input only,
# output free, no cache tiers. genai-prices has no TypeSafe provider, so
# _patch_provider cannot carry these and they are priced directly. The web
# search ranker and address check price Jev themselves from
# JEV_INPUT_PRICE_PER_MILLION_USD, so the rate lives only here (#101). The
# proactive watcher reports "typesafe:jev-1.16.0" and its rows store the bare
# id; both resolve here. Jev 1.16's 50% introductory offer ($0.021/M through
# 2026-12-31) is not recorded: the ledger keeps list price, as for every other
# provider. jev-1.13.0 stays priced for the rows written before the upgrade.
JEV_MODEL_ID = "jev-1.16.0"
_JEV_LIST_PRICE = types.ModelPrice(
    input_mtok=Decimal("0.042"),
    output_mtok=Decimal("0"),
)
_TYPESAFE_PRICES: dict[str, types.ModelPrice] = {
    JEV_MODEL_ID: _JEV_LIST_PRICE,
    "jev-1.13.0": _JEV_LIST_PRICE,
}
JEV_INPUT_PRICE_PER_MILLION_USD = _TYPESAFE_PRICES[JEV_MODEL_ID].input_mtok

_TOKENS_PER_MTOK = Decimal("1000000")


def _direct_model_cost(
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    price: types.ModelPrice,
) -> Decimal:
    """Direct cost computation for a locally priced model.

    Cache tokens follow the provider-reporting convention (same one
    genai-prices assumes): they are a SUBSET of ``input_tokens``. The
    uncached share bills at the input rate, cached reads at the model's
    prompt-caching rate when it has one (otherwise plain input), and cache
    writes at the model's write tier when it has one (otherwise plain
    input). The uncached share is clamped at zero in case a provider
    reports cache tokens without folding them into ``input_tokens``.
    """
    input_rate = price.input_mtok
    cache_read_rate = (
        price.cache_read_mtok if price.cache_read_mtok is not None else input_rate
    )
    cache_write_rate = (
        price.cache_write_mtok if price.cache_write_mtok is not None else input_rate
    )
    uncached_input_tokens = max(
        input_tokens - cache_read_tokens - cache_write_tokens, 0
    )
    return (
        Decimal(uncached_input_tokens) * input_rate
        + Decimal(output_tokens) * price.output_mtok
        + Decimal(cache_read_tokens) * cache_read_rate
        + Decimal(cache_write_tokens) * cache_write_rate
    ) / _TOKENS_PER_MTOK


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

# pydantic-ai provider prefix → genai-prices provider ID
_PROVIDER_MAP: dict[str, str] = {
    "google-gla": "google",
    "openai": "openai",
    "anthropic": "anthropic",
}


@dataclass(frozen=True, slots=True)
class LongContextTier:
    """A whole request's price multipliers once its prompt reaches a size."""

    min_input_tokens: int
    input_multiplier: Decimal  # also applies to cache reads and writes
    output_multiplier: Decimal


# Models whose price rises for the whole request once a single prompt reaches a
# token count. The patches and tables above carry the base rate; the tier is
# applied only when the tokens priced are ONE provider request's
# (``per_request=True``: web chat settles each request on its own). A turn's or
# session's total across several requests cannot decide it: a tier keyed on the
# total would surcharge turns whose requests were each well under the
# threshold. Callers metering several requests keep each response's counts and
# price through ``calc_cost_by_request``; a total with no per-request counts
# stays at the base rate, which undercharges a request that really did reach
# the tier, so a total over the threshold is logged rather than priced silently.
_LONG_CONTEXT_TIERS: dict[str, LongContextTier] = {
    # OpenAI: prompts above 272K bill 2x input/cache and 1.5x output.
    "gpt-6-sol": LongContextTier(272_001, Decimal("2"), Decimal("1.5")),
    "gpt-6.1-sol": LongContextTier(272_001, Decimal("2"), Decimal("1.5")),
    "gpt-6-luna": LongContextTier(272_001, Decimal("2"), Decimal("1.5")),
    "gpt-6.2-sol": LongContextTier(272_001, Decimal("2"), Decimal("1.5")),
    "gpt-6.2-astra": LongContextTier(272_001, Decimal("2"), Decimal("1.5")),
    "gpt-6.1-terra": LongContextTier(272_001, Decimal("2"), Decimal("1.5")),
    # OpenRouter's xAI endpoints: an override from min_prompt_tokens 200000
    # doubles prompt, cache read and completion ($3.20/$0.80/$9.60). Read from
    # GET /api/v1/models/x-ai/grok-4.7/endpoints on 2026-09-24.
    "x-ai/grok-4.7": LongContextTier(200_000, Decimal("2"), Decimal("2")),
    # OpenRouter's Anthropic endpoint for Haiku 5.5: an override from
    # min_prompt_tokens 100000 bills 5x every rate ($0.50/$2.50, $0.05 reads,
    # $0.625 writes). Read from GET
    # /api/v1/models/anthropic/claude-haiku-5.5/endpoints on 2026-10-07.
    "anthropic/claude-haiku-5.5": LongContextTier(100_000, Decimal("5"), Decimal("5")),
    # Anthropic's own price list for Haiku 5.5: a prompt over 100,000 tokens,
    # cache reads and writes included, bills 5x every rate ($0.50/$2.50,
    # $0.05 reads, $1 one-hour writes).
    "claude-haiku-5-5": LongContextTier(100_001, Decimal("5"), Decimal("5")),
}


def long_context_tier(model_ref: str, input_tokens: int) -> LongContextTier | None:
    """The tier one request of *input_tokens* bills at, or None for base rate.

    *model_ref* is a wire id with or without its ``provider:`` prefix.
    """
    model_ref = model_ref.split(":", 1)[-1]
    for prefix, tier in _LONG_CONTEXT_TIERS.items():
        if model_ref.startswith(prefix):
            return tier if input_tokens >= tier.min_input_tokens else None
    return None


def calc_session_cost(
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    model_name: str,
    *,
    per_request: bool = False,
) -> Decimal:
    """Calculate the USD cost for a research session.

    *model_name* is the pydantic-ai model string, e.g.
    ``"google-gla:gemini-3.1-flash-lite-preview"``.  We split on ``":"``
    to extract the provider_id and model_ref expected by genai-prices.
    Pass ``per_request=True`` only when the counts are one provider
    request's, so a long-context tier can be priced (see
    ``_LONG_CONTEXT_TIERS``).
    """
    tier = long_context_tier(model_name, input_tokens)
    if tier is not None and not per_request:
        logger.warning(
            "%s usage of %d input tokens priced at the base rate; if one "
            "request reached %d tokens, it bills at %sx input and cache and "
            "%sx output",
            model_name,
            input_tokens,
            tier.min_input_tokens,
            tier.input_multiplier,
            tier.output_multiplier,
        )
    if tier is None or not per_request:
        return _base_cost(
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_write_tokens,
            model_name,
        )
    # Every rate is linear in its tokens, so the input side and the output side
    # can be priced apart and scaled by their own multipliers.
    input_cost = _base_cost(
        input_tokens, 0, cache_read_tokens, cache_write_tokens, model_name
    )
    output_cost = _base_cost(0, output_tokens, 0, 0, model_name)
    return input_cost * tier.input_multiplier + output_cost * tier.output_multiplier


def _base_cost(
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    model_name: str,
) -> Decimal:
    parts = model_name.split(":", 1)
    if len(parts) == 2:
        pydantic_provider, model_ref = parts
        provider_id = _PROVIDER_MAP.get(pydantic_provider, pydantic_provider)
    else:
        provider_id, model_ref = None, parts[0]

    # Zen is checked BEFORE Digital Ocean because the two share one wire id:
    # "glm-5.2" means the same model on both, at different rates ($1.40 vs
    # $1.05 input). Names arrive flat (provider_id None), so the id alone cannot
    # say which endpoint served a given turn. GLM now runs only on Zen, so every
    # NEW row is a Zen row and Zen-first prices those correctly; the cost is that
    # pre-move GLM rows re-price at the Zen rate too, overstating historical GLM
    # lines by ~33%. Deliberate: mispricing live traffic forever is worse than a
    # bounded restatement of one model's history. The other moved ids do not
    # collide — Zen's DeepSeek is "deepseek-v4-flash" against DO's
    # "deepseek-4-flash", and the Laguna ids differ from the OpenRouter paths.
    if provider_id in (None, "opencode_zen"):
        zen_price = _OPENCODE_ZEN_PRICES.get(model_ref)
        if zen_price is not None:
            return _direct_model_cost(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                price=zen_price,
            )

    # DO-served models are unknown to genai-prices and billed at DO's own
    # rates; price them directly. Chat/voice/summarizer names arrive flat
    # (provider_id None), a "digitalocean:" prefix also resolves here.
    if provider_id in (None, "digitalocean"):
        digitalocean_price = _DIGITALOCEAN_PRICES.get(model_ref)
        if digitalocean_price is not None:
            return _direct_model_cost(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                price=digitalocean_price,
            )

    if provider_id in (None, "anthropic"):
        anthropic_price = _ANTHROPIC_PRICES.get(model_ref)
        if anthropic_price is not None:
            return _direct_model_cost(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                price=anthropic_price,
            )

    if provider_id in (None, "openrouter"):
        openrouter_price = _OPENROUTER_PRICES.get(model_ref)
        if openrouter_price is not None:
            return _direct_model_cost(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                price=openrouter_price,
            )

    if provider_id in (None, "typesafe"):
        typesafe_price = _TYPESAFE_PRICES.get(model_ref)
        if typesafe_price is not None:
            return _direct_model_cost(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                price=typesafe_price,
            )

    usage = types.Usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
    )

    result = calc_price(usage, model_ref, provider_id=provider_id)
    return result.total_price


@dataclass(frozen=True, slots=True)
class ModelPriceRates:
    """Actual USD-per-million rates suitable for user-facing comparisons."""

    input_mtok: Decimal
    output_mtok: Decimal
    cache_read_mtok: Decimal
    cache_write_mtok: Decimal


def price_rates_for_model(model) -> ModelPriceRates | None:
    """Resolve provider-explicit rates for a catalog model.

    Synthetic one-million-token calculations deliberately reuse the canonical
    calculator, avoiding a second pricing table. Unknown models return ``None``
    rather than inventing a discount or silently recording a misleading quote.
    """
    provider = getattr(getattr(model, "provider", None), "value", None)
    provider_prefix = {
        "google": "google-gla", "openai": "openai", "anthropic": "anthropic",
        "openrouter": "openrouter",
    }.get(provider)
    wire_id = getattr(model, "model_id", str(model))
    model_name = f"{provider_prefix}:{wire_id}" if provider_prefix else wire_id
    try:
        # Base rates: a synthetic 1M-token prompt is not a long-context request.
        uncached = _base_cost(1_000_000, 0, 0, 0, model_name)
        output = _base_cost(0, 1_000_000, 0, 0, model_name)
        cached = _base_cost(1_000_000, 0, 1_000_000, 0, model_name)
        cache_write = _base_cost(1_000_000, 0, 0, 1_000_000, model_name)
    except (LookupError, ValueError):
        return None
    return ModelPriceRates(uncached, output, cached, cache_write)


def model_change_warning(old_model, new_model) -> str:
    """Build an honest confirmation warning from known provider pricing."""
    old_rates = price_rates_for_model(old_model)
    new_rates = price_rates_for_model(new_model)
    if old_rates is None or new_rates is None:
        return (
            f"Change from {old_model.label} to {new_model.label}? Exact provider "
            "pricing is unavailable for at least one model; usage cost may change."
        )
    return (
        f"Change from {old_model.label} to {new_model.label}? Per 1M tokens, "
        f"the new model is ${new_rates.input_mtok} uncached input, "
        f"${new_rates.cache_read_mtok} cached input, and "
        f"${new_rates.output_mtok} output (current: ${old_rates.input_mtok}, "
        f"${old_rates.cache_read_mtok}, ${old_rates.output_mtok})."
    )


def calc_cost(
    input_tokens: int,
    output_tokens: int,
    model_name: str,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    *,
    per_request: bool = False,
) -> Decimal:
    """Cheaper-to-call cost helper for per-turn token totals.

    Same provider/model resolution as ``calc_session_cost``. Cache tokens
    follow the provider-reporting convention: a subset of ``input_tokens``,
    billed at the cache rates instead of the full input rate. Used by
    per-turn cost computations on the chat agent (chat, compaction, voice
    buckets each call this once); ``per_request`` is as in
    ``calc_session_cost``. An unknown model returns Decimal("0") so
    the turn write still lands, but logs loudly — a $0 model means this
    module needs a price entry.
    """
    try:
        return calc_session_cost(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            model_name=model_name,
            per_request=per_request,
        )
    except LookupError:
        logger.warning(
            "No pricing found for model %r — recording cost as $0. "
            "Add rates to llm_pricing (or genai-prices) to bill this model.",
            model_name,
        )
        return Decimal("0")


def calc_cost_by_request(
    model_name: str,
    total: RequestTokens,
    requests: Iterable[RequestTokens] = (),
) -> Decimal:
    """Price *total*, with each of its known *requests* priced on its own.

    A long-context tier is decided per provider request, so each request in
    *requests* is priced with ``per_request=True``. Whatever *total* holds
    beyond them (requests whose counts were not kept, a fallback model's) is
    priced at the base rate, as the total alone would be. Requests that add up
    to more than *total* are not its parts; they are ignored and the total is
    priced at the base rate.
    """
    requests = list(requests)
    known = [sum(column) for column in zip(*requests)] or [0] * len(total)
    rest = RequestTokens(*(whole - part for whole, part in zip(total, known)))
    if any(value < 0 for value in rest):
        logger.warning(
            "%s: %d request counts add up to more than their total %s; "
            "pricing the total at the base rate",
            model_name,
            len(requests),
            tuple(total),
        )
        requests, rest = [], total

    def priced(tokens: RequestTokens, *, per_request: bool) -> Decimal:
        return calc_cost(
            tokens.input_tokens,
            tokens.output_tokens,
            model_name,
            tokens.cache_read_tokens,
            tokens.cache_write_tokens,
            per_request=per_request,
        )

    cost = sum(
        (priced(request, per_request=True) for request in requests), Decimal("0")
    )
    if any(rest):
        cost += priced(rest, per_request=False)
    return cost


def calc_cost_by_stage(
    model_name: str,
    total: RequestTokens,
    stages: Iterable[tuple[str, RequestTokens, Iterable[RequestTokens]]],
) -> Decimal:
    """Price *total*, made of model runs that may each be on another model.

    Each stage is ``(model, its total, its requests)`` and is priced by
    :func:`calc_cost_by_request` at its own model's rates, so a cheap drafter's
    requests are not billed as the writer's and every request gets its own
    tier. What the stages leave of *total* is priced on *model_name* at the
    base rate. Stages that add up to more than *total* are not its parts; they
    are ignored and the total is priced on *model_name* at the base rate.
    """
    stages = [(model, tokens, list(requests)) for model, tokens, requests in stages]
    known = [sum(column) for column in zip(*(tokens for _, tokens, _ in stages))]
    rest = RequestTokens(
        *(whole - part for whole, part in zip(total, known or [0] * len(total)))
    )
    if any(value < 0 for value in rest):
        logger.warning(
            "%s: %d stage totals add up to more than the turn's %s; pricing the "
            "total at the base rate",
            model_name,
            len(stages),
            tuple(total),
        )
        return calc_cost_by_request(model_name, total)
    cost = sum(
        (
            calc_cost_by_request(model, tokens, requests)
            for model, tokens, requests in stages
        ),
        Decimal("0"),
    )
    if any(rest):
        cost += calc_cost_by_request(model_name, rest)
    return cost
