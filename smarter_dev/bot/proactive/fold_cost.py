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

which is a threshold on H alone: 14,334 tokens warm and 27,541 cold, with the
sizes below. Only the history's size is looked at: the saving of later wakes
reading a shorter prefix, and of a size compaction that does not come, are left
out, so the rule errs towards keeping history. At today's sizes (6-10k real H)
the idle fold therefore rarely fires; the 24-hour age cap still folds it.

A skipped fold leaves the history verbatim; the 24-hour age cap
(``compact_idle_histories``) still folds it, whatever it costs. The
proactive-agent worker carries a copy of this module
(``proactive_agent/fold_cost.py``). The warm half is the same in both, and a
test in each repo pins the same warm sizes to the same answer. The cold half
differs on purpose, and each repo's test pins its own number (here 27,541; the
worker's is 34,919):

- The worker's fold is the wake's own request (same tools, same instructions)
  plus the compaction prompt. When the cache is gone it is sent with no cache
  breakpoints at all, so the whole request, S + H + P, is billed as input:
  (S + H + P) * input + (N + T) * output. That is the worst case, also right
  when the cache is only partly gone.
- This module's fold is a request of the cold shape that sends no tools and no
  instructions, so it has no S to pay for. P is priced at the write rate, which
  is the conservative side of the two; the sweep asks with ``warm=False``,
  while the worker, which shares the wake's cache, asks warm when the last
  write is recent and cold otherwise.
"""

from __future__ import annotations

# Claude Opus 5.5, dollars per million tokens.
INPUT_PRICE = 4.0
OUTPUT_PRICE = 20.0
CACHE_READ_PRICE = 0.20
CACHE_WRITE_PRICE = 8.0

# Measured on real runs of the wake-shaped fold (task #532, Opus 5.5):
# tokens in the tools and instructions ahead of the history, and the compaction
# prompt (the 780-850 tokens the fold newly writes).
# What the fold outputs is from production, not from test histories: the first
# 8 production folds (Dec 2-3 2026, the live guild) output 3,562-4,274 tokens
# (the earlier 480-766 came from synthetic 54-message histories and was 5-6
# times too low), and the one note measured was 8,793 characters, about 2,200
# tokens. The rule has to hold for the expensive fold, not the mean one, so the
# output term is the highest seen, rounded up to 4,300 (N + T), and the saving
# uses the measured note, N = 2,200: THINKING_TOKENS is what is left of the
# output, not a separate measurement. The worker's copy carries the same
# numbers; re-measure from its ``outcome=`` log line.
# PREFIX_TOKENS: live wakes before #526 read 7,065 tokens from the cache ahead
# of the history. #526 (the member-stance section and its tools) grew that
# prefix by 1,133 tokens, measured in one pod as the same cold request, no
# history, with the pre-#526 source (6,292) and the merged source (7,425);
# 7,065 + 1,133 = 8,198. Re-measure when the system prompt or the tools change.
PREFIX_TOKENS = 8_198
PROMPT_TOKENS = 820
NOTE_TOKENS = 2_200
THINKING_TOKENS = 2_100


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


# The gate sees an estimate (``estimated_history_tokens``: serialised bytes
# // 4), not the history's real size H, and the estimate runs HIGH: the real H
# is 0.820-0.905 of it in the nine samples below, and the reviewer of #532
# (#538) measured it up to 27% high (real / estimate = 0.787). A high estimate
# is the direction that loses money: a true H below the break-even is read as
# above it and folds. So the gate prices the estimate times this floor, the
# lowest real / estimated ratio seen, rounded down to cover the 27%.
# An estimate that ran low would only delay a fold, which costs nothing.
# The worker's copy of this module carries the same constant and the samples:
#   samples (real H = request input minus the same pod's prefix and prompt,
#   at the same S; no sample ran low):
#     3 cold wake-shaped folds, Opus 5.5, 54 messages: estimate 13,503 /
#       14,410 / 13,304 against real 11,617 / 13,022 / 11,272 (0.860, 0.904,
#       0.847; the same real H on the pre-#526 and the merged prompt)
#     6 wakes then folds (shape run, 10 and 30 wakes): estimate 10,887 /
#       11,929 / 10,870 / 32,344 / 31,759 / 31,461 against real 9,025 /
#       10,548 / 8,912 / 29,021 / 27,632 / 27,142 (0.829, 0.884, 0.820,
#       0.897, 0.870, 0.863)
# The forced fold at the age bound (``compact_idle_histories``) does not look
# at price at all.
ESTIMATE_RATIO_FLOOR = 0.78


def fold_pays_estimated(estimated_tokens: int, *, warm: bool) -> bool:
    """``fold_pays`` for an estimated size: the real size is taken to be the
    estimate times ``ESTIMATE_RATIO_FLOOR``, so a fold the estimate's bias
    could make a loss is skipped."""
    return fold_pays(int(estimated_tokens * ESTIMATE_RATIO_FLOOR), warm=warm)


def break_even_estimated_tokens(*, warm: bool) -> int:
    """The smallest estimate the gate folds at."""
    low, high = 0, 10_000_000
    while low < high:
        middle = (low + high) // 2
        if fold_pays_estimated(middle, warm=warm):
            high = middle
        else:
            low = middle + 1
    return low
