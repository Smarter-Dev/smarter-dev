"""When an idle fold pays for itself (#532): prices and sizes, no model call.

A fold at the end of a quiet hour turns the history (H tokens) into a memory
note (N tokens). It costs one request that reads the history from the cache
and writes the note; it saves the next wake having to write that history into
a cache that has by then expired, which is the common case after an idle
hour. Per million tokens, Claude Opus 5.5 (smarter_dev/web/llm_pricing.py):

    input $4, output $20, cache read $0.20, 1-hour cache write $8

    fold cost (warm)  = (S + H) * read + P * write + (N + T) * output
    fold cost (cold)  = H * input     + P * write + (N + T) * output
    fold saving       = (H - N) * write

S is the tools and instructions that precede the history, P the compaction
prompt (the only new block), T the thinking the model spends before the note.
The fold pays when saving > cost. Warm, that is

    H > (write + output * (N + T) / N) / (write - read) * N
        + (read * S + write * P) / (write - read)

which is a threshold on H alone: about 3.3k tokens warm and 6.0k cold, with
the sizes below. Only the history's size is looked at: the
saving of later wakes reading a shorter prefix, and of a size compaction that
does not come, are left out, so the rule errs towards keeping history.

A skipped fold leaves the history verbatim; the 24-hour age cap
(``compact_idle_histories``) still folds it, whatever it costs. The
proactive-agent worker carries the same
numbers (``proactive_agent/fold_cost.py``); a test in each repo pins the same
table of sizes to the same answer. The bot's own fold is a request of the
cold shape (no tools, no message breakpoint), so its sweep asks with
``warm=False``; the worker's, which shares the wake's cache, asks warm.
"""

from __future__ import annotations

# Claude Opus 5.5, dollars per million tokens.
INPUT_PRICE = 4.0
OUTPUT_PRICE = 20.0
CACHE_READ_PRICE = 0.20
CACHE_WRITE_PRICE = 8.0

# Measured on real runs of the wake-shaped fold (task #532, 6 runs on Opus 5.5):
# tokens in the tools and instructions ahead of the history (7.1k cache-read at
# the head of every wake), the compaction prompt (the 780-850 tokens the fold
# newly writes), and what the fold outputs: 480-714 tokens, of which the note
# is 350-450 and the rest thinking.
PREFIX_TOKENS = 7_065
PROMPT_TOKENS = 820
NOTE_TOKENS = 450
THINKING_TOKENS = 250


def fold_cost(history_tokens: int, *, warm: bool) -> float:
    """Dollars the fold request costs."""
    if warm:
        read = (PREFIX_TOKENS + history_tokens) * CACHE_READ_PRICE
    else:
        read = history_tokens * INPUT_PRICE
    return (
        read
        + PROMPT_TOKENS * CACHE_WRITE_PRICE
        + (NOTE_TOKENS + THINKING_TOKENS) * OUTPUT_PRICE
    ) / 1_000_000


def fold_saving(history_tokens: int) -> float:
    """Dollars the next wake no longer writes into the cache."""
    return max(0, history_tokens - NOTE_TOKENS) * CACHE_WRITE_PRICE / 1_000_000


def fold_pays(history_tokens: int, *, warm: bool) -> bool:
    return fold_saving(history_tokens) > fold_cost(history_tokens, warm=warm)


def break_even_tokens(*, warm: bool) -> int:
    """The smallest history (tokens) a fold pays for."""
    low, high = 0, 10_000_000
    while low < high:
        middle = (low + high) // 2
        if fold_pays(middle, warm=warm):
            high = middle
        else:
            low = middle + 1
    return low
