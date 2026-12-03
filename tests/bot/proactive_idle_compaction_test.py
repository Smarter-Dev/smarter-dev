"""Idle compaction of the embedded proactive history (#89, #532).

A guild history unwritten for ``PROACTIVE_IDLE_WINDOW`` (55 minutes) becomes
its memory note alone, with no verbatim message, when the fold pays; one whose
oldest verbatim message nears 24 hours folds whatever it costs and however
recently it was written.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC
from datetime import datetime
from types import SimpleNamespace

import fakeredis.aioredis
import pytest
from pydantic_ai.messages import ModelMessagesTypeAdapter
from pydantic_ai.messages import ModelRequest
from pydantic_ai.messages import ModelResponse
from pydantic_ai.messages import TextPart
from pydantic_ai.messages import UserPromptPart

from smarter_dev.bot.plugins import proactive
from smarter_dev.bot.privacy.purge import privacy_lock_key
from smarter_dev.bot.proactive.agent import KimiAgentRunner
from smarter_dev.bot.proactive.agent import is_summary_only
from smarter_dev.bot.proactive.agent import memory_note_pair
from smarter_dev.bot.proactive.history_store import AGE_INDEX_KEY
from smarter_dev.bot.proactive.history_store import IDLE_INDEX_KEY
from smarter_dev.bot.proactive.history_store import ProactiveHistoryStore
from smarter_dev.bot.services import chat_memory
from smarter_dev.shared.retention_policy import AGENT_VERBATIM_AGE_FOLD_AT
from smarter_dev.shared.retention_policy import AGENT_VERBATIM_IDLE_WINDOW
from smarter_dev.shared.retention_policy import AGENT_VERBATIM_MAX_AGE
from smarter_dev.shared.retention_policy import PROACTIVE_IDLE_WINDOW

GUILD = 2
IDLE = PROACTIVE_IDLE_WINDOW.total_seconds()
AGE_FOLD = AGENT_VERBATIM_AGE_FOLD_AT.total_seconds()
VERBATIM = "my cat Miso is sick"


def verbatim_wake() -> list:
    return [
        ModelRequest(parts=[UserPromptPart(f"[id=1] A·kai (uid=11): {VERBATIM}")]),
        ModelResponse(parts=[TextPart("told kai to see a vet")]),
    ]


def verbatim_wake_aged(seconds_ago: float) -> list:
    """The same wake, as if its messages entered ``seconds_ago``."""
    at = datetime.fromtimestamp(time.time() - seconds_ago, UTC)
    return [
        ModelRequest(
            parts=[UserPromptPart(f"[id=1] A·kai (uid=11): {VERBATIM}", timestamp=at)]
        ),
        ModelResponse(parts=[TextPart("told kai to see a vet")], timestamp=at),
    ]


def compacted_with_tail() -> list:
    return [*memory_note_pair("earlier: kai asked about cats"), *verbatim_wake()]


class Setup:
    def __init__(self, monkeypatch):
        self.redis = fakeredis.aioredis.FakeRedis()
        self.store = ProactiveHistoryStore(self.redis)
        self.runtime = proactive.ProactiveRuntime(
            SimpleNamespace(
                cache=SimpleNamespace(get_guild=lambda _gid: None),
                get_me=lambda: None,
                d={"chat_memory_redis": self.redis},
            ),
            start_consumers=False,
        )
        monkeypatch.setattr(self.runtime, "history_store", lambda: self.store)
        # No provider is built: the agent and its model are stand-ins.
        self.runtime._agent_model_id = "agent-model"
        monkeypatch.setattr(proactive, "build_twopass_model", lambda model_id: model_id)
        monkeypatch.setattr(
            proactive,
            "build_proactive_agent",
            lambda model, system_prompt: SimpleNamespace(),
        )
        self.summaries: list[list] = []
        # Most tests fold a one-wake history, too small to pay; the rule has
        # its own tests below.
        monkeypatch.setattr(proactive, "fold_pays_estimated", lambda *_a, **_k: True)

        async def summarize(messages) -> str:
            self.summaries.append(list(messages))
            return "kai asked about a sick cat in #general"

        monkeypatch.setattr(self.runtime, "compaction_summarize", summarize)

    async def backdate(self, seconds_ago: float) -> None:
        """As if the last write happened ``seconds_ago``."""
        await self.redis.zadd(IDLE_INDEX_KEY, {str(GUILD): time.time() - seconds_ago})

    async def stored(self) -> list:
        return await self.store.read_guild(GUILD)


@pytest.fixture
def setup(monkeypatch):
    return Setup(monkeypatch)


def dumped(history) -> str:
    return ModelMessagesTypeAdapter.dump_json(history).decode()


async def test_idle_history_is_folded_to_summary_only_at_the_idle_window(setup):
    await setup.store.write_guild(GUILD, verbatim_wake())
    await setup.backdate(IDLE + 1)

    outcomes = await proactive.compact_idle_histories(setup.runtime)

    assert outcomes == {GUILD: "folded"}
    assert len(setup.summaries) == 1
    stored = await setup.stored()
    assert is_summary_only(stored)
    assert VERBATIM not in dumped(stored)
    assert await setup.redis.zscore(IDLE_INDEX_KEY, str(GUILD)) is None


async def test_history_inside_the_window_is_untouched(setup):
    # Negative control for the fold: a minute short of the window.
    await setup.store.write_guild(GUILD, verbatim_wake())
    await setup.backdate(IDLE - 60)
    before = await setup.store.read_guild_raw(GUILD)

    assert await proactive.compact_idle_histories(setup.runtime) == {}
    assert setup.summaries == []
    assert await setup.store.read_guild_raw(GUILD) == before


async def test_a_write_while_waiting_for_the_lock_restarts_the_clock(setup):
    # The sweep listed the guild as idle, then waited on its wake lock while
    # a wake wrote: once held, the lock-side check sees the new write.
    await setup.store.write_guild(GUILD, verbatim_wake())
    before = await setup.store.read_guild_raw(GUILD)

    outcome = await proactive._compact_idle_guild(setup.runtime, setup.store, GUILD)

    assert outcome == "written since"
    assert setup.summaries == []
    assert await setup.store.read_guild_raw(GUILD) == before


async def test_freshly_compacted_history_drops_its_tail_without_a_model_call(setup):
    await setup.store.write_guild(GUILD, compacted_with_tail(), freshly_compacted=True)
    await setup.backdate(IDLE + 1)

    assert await proactive.compact_idle_histories(setup.runtime) == {
        GUILD: "tail dropped"
    }
    assert setup.summaries == []
    stored = await setup.stored()
    assert is_summary_only(stored)
    assert "earlier: kai asked about cats" in dumped(stored)
    assert VERBATIM not in dumped(stored)


async def test_unflagged_compacted_history_is_folded_by_the_model(setup):
    # Negative control for the flag: the same history without it.
    await setup.store.write_guild(GUILD, compacted_with_tail())
    await setup.backdate(IDLE + 1)

    assert await proactive.compact_idle_histories(setup.runtime) == {GUILD: "folded"}
    assert len(setup.summaries) == 1
    assert VERBATIM in dumped(setup.summaries[0])


async def test_any_later_write_clears_the_fresh_flag(setup):
    await setup.store.write_guild(GUILD, compacted_with_tail(), freshly_compacted=True)
    assert (await setup.store.guild_idle_state(GUILD))[1] is True
    await setup.store.write_guild(GUILD, [*compacted_with_tail(), *verbatim_wake()])
    assert (await setup.store.guild_idle_state(GUILD))[1] is False


async def test_the_in_memory_copy_takes_the_fold(setup):
    # A loaded runner must not write its verbatim RAM copy back next wake.
    state = setup.runtime.guild_state_for(GUILD)
    state.agent_runner = SimpleNamespace(history=verbatim_wake())
    state.history_loaded = True
    await setup.store.write_guild(GUILD, verbatim_wake())
    await setup.backdate(IDLE + 1)

    await proactive.compact_idle_histories(setup.runtime)

    assert is_summary_only(state.agent_runner.history)


async def test_a_running_purge_defers_the_fold(setup):
    await setup.store.write_guild(GUILD, verbatim_wake())
    await setup.backdate(IDLE + 1)
    await setup.redis.set(privacy_lock_key(str(GUILD)), "purge")

    assert await proactive.compact_idle_histories(setup.runtime) == {
        GUILD: "purge running"
    }
    assert VERBATIM in dumped(await setup.stored())


async def test_histories_from_before_the_index_start_their_clock(setup):
    # Written before this change: a history key with no index entry.
    await setup.redis.set(
        ProactiveHistoryStore._guild_history_key(GUILD),
        ModelMessagesTypeAdapter.dump_json(verbatim_wake()),
    )
    assert await setup.redis.zscore(IDLE_INDEX_KEY, str(GUILD)) is None

    assert await setup.store.index_unindexed_guild_histories(now=time.time()) == 1
    assert await setup.redis.zscore(IDLE_INDEX_KEY, str(GUILD)) is not None


async def test_the_ticker_folds_with_no_wake(setup, monkeypatch):
    # The sweep runs on its own clock, whether or not anything wakes.
    await setup.store.write_guild(GUILD, verbatim_wake())
    await setup.backdate(IDLE + 1)
    monkeypatch.setattr(proactive, "runtime", setup.runtime)
    monkeypatch.setattr(
        proactive,
        "PROACTIVE_IDLE_SWEEP_TICK",
        SimpleNamespace(total_seconds=lambda: 0.01),
    )
    task = asyncio.create_task(proactive._idle_compaction_ticker())
    for _ in range(100):
        await asyncio.sleep(0.01)
        if is_summary_only(await setup.stored()):
            break
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert is_summary_only(await setup.stored())


async def test_a_wake_stores_its_compaction_flagged(setup):
    state = setup.runtime.guild_state_for(GUILD)
    state.history_loaded = True
    runner = setup.runtime.agent_runner_for(state)

    compacted = compacted_with_tail()
    await runner.on_compacted(compacted)

    assert dumped(await setup.stored()) == dumped(compacted)
    assert (await setup.store.guild_idle_state(GUILD))[1] is True


async def test_an_unloaded_history_is_never_written_over(setup):
    # Negative control: a wake that could not load the stored history (it
    # may be unreadable) writes nothing early either.
    state = setup.runtime.guild_state_for(GUILD)
    state.history_loaded = False
    runner = setup.runtime.agent_runner_for(state)

    await runner.on_compacted(compacted_with_tail())

    assert await setup.store.read_guild_raw(GUILD) is None


class _FakeAgent:
    def __init__(self):
        self.started_from = None

    async def run(self, brief, *, deps, message_history):
        self.started_from = list(message_history or [])
        messages = [*self.started_from, ModelRequest(parts=[UserPromptPart(brief)])]
        usage = SimpleNamespace(
            input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0
        )
        return SimpleNamespace(
            output="done",
            all_messages=lambda: messages,
            new_messages=lambda: messages[len(self.started_from) :],
            usage=usage,
        )


async def test_runner_stores_the_compaction_before_the_model_runs():
    stored = []

    async def summarize(_messages):
        return "note"

    async def on_compacted(history):
        stored.append(list(history))

    agent = _FakeAgent()
    runner = KimiAgentRunner(
        agent=agent,
        summarize=summarize,
        token_limit=10,
        history=verbatim_wake() * 6,
        on_compacted=on_compacted,
    )
    await runner.wake("brief", deps=None)

    assert len(stored) == 1
    assert stored[0] == agent.started_from


async def test_runner_under_the_limit_stores_nothing_early():
    stored = []

    async def on_compacted(history):
        stored.append(history)

    runner = KimiAgentRunner(
        agent=_FakeAgent(),
        summarize=None,
        history=verbatim_wake(),
        on_compacted=on_compacted,
    )
    await runner.wake("brief", deps=None)
    assert stored == []


def test_chat_memory_keys_keep_the_two_hour_idle_window():
    # The chat agent's window is its own (#532): the proactive agent's moved
    # to the 1-hour cache's, which the chat agent's turns do not share.
    seconds = int(AGENT_VERBATIM_IDLE_WINDOW.total_seconds())
    assert chat_memory.TOPIC_TTL_SECONDS == seconds == 7200
    assert chat_memory.NOTES_TTL_SECONDS == seconds
    assert chat_memory.HISTORY_TTL_SECONDS == seconds
    assert chat_memory.TOPIC_STALE_AFTER == AGENT_VERBATIM_IDLE_WINDOW
    assert chat_memory.CHAT_MEMORY_MAX_AGE_SECONDS == 24 * 3600


async def _legacy_world(redis):
    store = ProactiveHistoryStore(redis)
    await store.write(7, verbatim_wake())  # legacy per-channel key
    await store.write(8, verbatim_wake())
    await store.write_guild(GUILD, verbatim_wake())
    # Keys the legacy pattern also matches, or sits beside: never deleted.
    keep = {
        b"proactive:v1:{guild:2}:history": b"worker",
        b"chat_agent:7:history": b"chat",
        b"proactive:7:cursor": b"cursor",
    }
    for key, value in keep.items():
        await redis.set(key, value)
    return store, keep


async def test_the_first_tick_deletes_the_legacy_channel_histories(setup, monkeypatch):
    _store, keep = await _legacy_world(setup.redis)
    monkeypatch.setattr(proactive, "runtime", setup.runtime)
    monkeypatch.setattr(
        proactive,
        "PROACTIVE_IDLE_SWEEP_TICK",
        SimpleNamespace(total_seconds=lambda: 0.01),
    )
    task = asyncio.create_task(proactive._idle_compaction_ticker())
    for _ in range(100):
        await asyncio.sleep(0.01)
        if not await setup.redis.exists("proactive:7:history", "proactive:8:history"):
            break
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert await setup.redis.exists("proactive:7:history", "proactive:8:history") == 0
    for key, value in keep.items():
        assert await setup.redis.get(key) == value
    assert VERBATIM in dumped(await setup.stored())  # not idle: untouched


async def test_a_purge_racing_the_sweep_cannot_restore_a_legacy_key(monkeypatch):
    # The purge read a legacy key, then the sweep deleted it before the
    # purge wrote its rewrite back: the rewrite must not recreate it.
    from tests.bot.privacy_purge_test import LIVE_CHANNEL
    from tests.bot.privacy_purge_test import _command
    from tests.bot.privacy_purge_test import _consume_once
    from tests.bot.privacy_purge_test import _publish
    from tests.bot.privacy_purge_test import build_world

    world = await build_world()
    read_raw = ProactiveHistoryStore.read_raw

    async def read_then_swept(self, channel_id):
        raw = await read_raw(self, channel_id)
        await self.delete_legacy_channel_histories()
        return raw

    monkeypatch.setattr(ProactiveHistoryStore, "read_raw", read_then_swept)
    await _publish(world.redis, _command())
    await _consume_once(world)

    assert world.acks[0][1].outcome == "purged"
    assert await world.redis.exists(f"proactive:{LIVE_CHANNEL}:history") == 0


async def test_a_purge_with_no_legacy_keys_left_completes():
    from tests.bot.privacy_purge_test import _command
    from tests.bot.privacy_purge_test import _consume_once
    from tests.bot.privacy_purge_test import _publish
    from tests.bot.privacy_purge_test import build_world

    world = await build_world()
    assert await world.store.delete_legacy_channel_histories() == 2
    await _publish(world.redis, _command())
    await _consume_once(world)

    assert world.acks[0][1].outcome == "purged"
    assert await world.redis.keys("proactive:1*:history") == []


async def test_a_purge_rewrite_keeps_the_idle_clock():
    # Idle for a minute short of the window, then purged: the rest of the
    # history must still fold on time, not a full window after the purge.
    from tests.bot.privacy_purge_test import GUILD as PURGE_GUILD
    from tests.bot.privacy_purge_test import _command
    from tests.bot.privacy_purge_test import _consume_once
    from tests.bot.privacy_purge_test import _publish
    from tests.bot.privacy_purge_test import build_world

    world = await build_world()
    written_at = time.time() - IDLE + 60
    await world.redis.zadd(IDLE_INDEX_KEY, {PURGE_GUILD: written_at})
    before = await world.store.read_guild_raw(int(PURGE_GUILD))

    await _publish(world.redis, _command())
    await _consume_once(world)

    assert world.acks[0][1].outcome == "purged"
    assert await world.store.read_guild_raw(int(PURGE_GUILD)) != before
    assert await world.redis.zscore(IDLE_INDEX_KEY, PURGE_GUILD) == written_at


async def test_an_unreadable_history_is_deleted_at_the_idle_point(setup, caplog):
    secret = b"not json: " + VERBATIM.encode()
    await setup.store.write_guild(GUILD, verbatim_wake())
    await setup.redis.set(ProactiveHistoryStore._guild_history_key(GUILD), secret)
    await setup.backdate(IDLE + 1)
    state = setup.runtime.guild_state_for(GUILD)
    state.agent_runner = SimpleNamespace(history=verbatim_wake())
    state.history_loaded = True

    with caplog.at_level("INFO"):
        outcomes = await proactive.compact_idle_histories(setup.runtime)

    assert outcomes == {GUILD: "unreadable deleted"}
    assert setup.summaries == []
    assert await setup.store.read_guild_raw(GUILD) is None
    assert await setup.redis.zscore(IDLE_INDEX_KEY, str(GUILD)) is None
    assert state.agent_runner.history == []
    assert "unreadable deleted" in caplog.text
    assert VERBATIM not in caplog.text


async def test_an_unreadable_history_inside_the_window_is_kept(setup):
    # Negative control for the delete: only the idle point removes it.
    await setup.store.write_guild(GUILD, verbatim_wake())
    await setup.redis.set(ProactiveHistoryStore._guild_history_key(GUILD), b"{bad")
    await setup.backdate(IDLE - 60)

    assert await proactive.compact_idle_histories(setup.runtime) == {}
    assert await setup.store.read_guild_raw(GUILD) == b"{bad"


# -- the fold rule (#532) --


async def test_a_fold_that_costs_more_than_it_saves_is_skipped(setup, monkeypatch):
    from smarter_dev.bot.proactive.fold_cost import fold_pays_estimated

    monkeypatch.setattr(proactive, "fold_pays_estimated", fold_pays_estimated)
    await setup.store.write_guild(GUILD, verbatim_wake())  # far too small
    await setup.backdate(IDLE + 1)
    before = await setup.store.read_guild_raw(GUILD)

    outcomes = await proactive.compact_idle_histories(setup.runtime)

    assert outcomes == {GUILD: "fold skipped: costs more than it saves"}
    assert setup.summaries == []
    assert await setup.store.read_guild_raw(GUILD) == before
    # No retry every minute: the idle entry is dropped until the next write.
    assert await setup.redis.zscore(IDLE_INDEX_KEY, str(GUILD)) is None
    assert await setup.redis.zscore(AGE_INDEX_KEY, str(GUILD)) is not None


async def test_a_big_enough_idle_history_is_folded_by_the_real_rule(
    setup, monkeypatch
):
    from smarter_dev.bot.proactive.fold_cost import break_even_estimated_tokens
    from smarter_dev.bot.proactive.fold_cost import fold_pays_estimated

    monkeypatch.setattr(proactive, "fold_pays_estimated", fold_pays_estimated)
    big = verbatim_wake()
    estimate = break_even_estimated_tokens(warm=False)
    monkeypatch.setattr(proactive, "estimated_history_tokens", lambda _h: estimate)
    await setup.store.write_guild(GUILD, big)
    await setup.backdate(IDLE + 1)

    assert await proactive.compact_idle_histories(setup.runtime) == {GUILD: "folded"}


@pytest.mark.parametrize(
    "estimate, folds",
    [
        (35_308, False),  # one under the break-even for an estimate
        (35_309, True),
        # The true break-even (27,541) is cleared by the estimate but not by the
        # estimate at the worst measured bias: a real history this size could be
        # below break-even, so it is not folded.
        (27_541 + 2_000, False),
    ],
)
async def test_the_cold_gate_prices_the_estimate_at_the_lowest_measured_ratio(
    setup, monkeypatch, estimate, folds
):
    from smarter_dev.bot.proactive.fold_cost import fold_pays_estimated

    monkeypatch.setattr(proactive, "fold_pays_estimated", fold_pays_estimated)
    monkeypatch.setattr(proactive, "estimated_history_tokens", lambda _h: estimate)
    await setup.store.write_guild(GUILD, verbatim_wake())
    await setup.backdate(IDLE + 1)

    outcomes = await proactive.compact_idle_histories(setup.runtime)

    assert outcomes == (
        {GUILD: "folded"}
        if folds
        else {GUILD: "fold skipped: costs more than it saves"}
    )


def test_the_bot_and_the_worker_price_a_fold_the_same():
    """The worker (proactive-agent ``fold_cost.py``) prices the same warm table.

    The cold tables differ on purpose (the module's docstring says why): the
    worker's cold fold carries the tools and instructions and is sent with no
    cache breakpoints, so it breaks even at 34,919 tokens (its test pins that);
    this fold carries neither and breaks even at 27,541.
    """
    from smarter_dev.bot.proactive.fold_cost import break_even_tokens
    from smarter_dev.bot.proactive.fold_cost import fold_pays

    assert break_even_tokens(warm=True) == 14334
    assert break_even_tokens(warm=False) == 27541
    for tokens, warm, expected in (
        (14333, True, False),
        (14334, True, True),
        (27540, False, False),
        (27541, False, True),
        (0, True, False),
    ):
        assert fold_pays(tokens, warm=warm) is expected


def test_the_estimate_floor_and_its_break_evens_match_the_worker():
    """proactive-agent ``test_fold_timing.py`` pins the same floor and the same
    warm estimate break-even; the cold one here is this fold's own (35,309)."""
    from smarter_dev.bot.proactive import fold_cost

    assert fold_cost.ESTIMATE_RATIO_FLOOR == 0.78
    assert fold_cost.break_even_estimated_tokens(warm=True) == 18377
    assert fold_cost.break_even_estimated_tokens(warm=False) == 35309
    for tokens, warm, expected in (
        (18376, True, False),
        (18377, True, True),
        (35308, False, False),
        (35309, False, True),
    ):
        assert fold_cost.fold_pays_estimated(tokens, warm=warm) is expected
    # Whatever the estimate's bias, down to the worst measured (real = 0.787 of
    # it), a history the gate folds is one the true rule folds.
    for warm in (True, False):
        start = fold_cost.break_even_estimated_tokens(warm=warm)
        for estimated in range(start, start + 2000):
            assert fold_cost.fold_pays(int(estimated * 0.787), warm=warm)


def test_the_output_term_is_the_highest_production_fold_not_the_mean():
    """The first 8 production folds output 3,562-4,274 tokens; the rule has to
    hold for the dear fold, so N + T is 4,300, with the measured note, 2,200,
    as the saving's N. The worker pins the same numbers."""
    from smarter_dev.bot.proactive import fold_cost

    assert fold_cost.NOTE_TOKENS == 2_200
    assert fold_cost.NOTE_TOKENS + fold_cost.THINKING_TOKENS == 4_300
    assert fold_cost.NOTE_TOKENS + fold_cost.THINKING_TOKENS >= 4_274


# Real history size H of the 8 folds production ran (Dec 2-3 2026), the worker's
# idle gate. This sweep prices every fold cold, so none of them would fold here
# either; the worker's test pins which of the 8 it prices warm.
PRODUCTION_FOLD_HISTORIES = (18_644, 8_865, 6_971, 7_480, 6_387, 6_078, 6_157, 9_841)


@pytest.mark.parametrize("history", PRODUCTION_FOLD_HISTORIES)
def test_no_production_fold_size_pays_in_the_bots_sweep(history):
    from smarter_dev.bot.proactive import fold_cost

    worst_estimate = int(history / fold_cost.ESTIMATE_RATIO_FLOOR) + 1
    assert not fold_cost.fold_pays(history, warm=False)
    assert not fold_cost.fold_pays_estimated(worst_estimate, warm=False)


# -- the 24-hour cap (#532) --


async def test_an_old_history_that_was_written_a_minute_ago_is_folded(setup):
    # A busy guild: never idle, but its oldest message is past the bound.
    await setup.store.write_guild(GUILD, verbatim_wake_aged(AGE_FOLD + 60))
    assert await setup.redis.zscore(AGE_INDEX_KEY, str(GUILD)) is not None

    outcomes = await proactive.compact_idle_histories(setup.runtime)

    assert outcomes == {GUILD: "folded (aged)"}
    stored = await setup.stored()
    assert is_summary_only(stored)
    assert VERBATIM not in dumped(stored)
    assert await setup.redis.zscore(AGE_INDEX_KEY, str(GUILD)) is None


async def test_a_history_inside_the_age_bound_is_untouched(setup):
    # Negative control: a minute short of the bound, and not idle.
    await setup.store.write_guild(GUILD, verbatim_wake_aged(AGE_FOLD - 60))
    before = await setup.store.read_guild_raw(GUILD)

    assert await proactive.compact_idle_histories(setup.runtime) == {}
    assert setup.summaries == []
    assert await setup.store.read_guild_raw(GUILD) == before


async def test_the_age_bound_folds_even_when_the_fold_does_not_pay(
    setup, monkeypatch
):
    monkeypatch.setattr(proactive, "fold_pays_estimated", lambda *_a, **_k: False)
    await setup.store.write_guild(GUILD, verbatim_wake_aged(AGE_FOLD + 60))

    assert await proactive.compact_idle_histories(setup.runtime) == {
        GUILD: "folded (aged)"
    }
    assert VERBATIM not in dumped(await setup.stored())


async def test_a_failed_summary_still_drops_the_verbatim_text(setup, monkeypatch):
    # compaction_summarize's last resort is a fixed sentence, never the text.
    async def truncated(_messages) -> str:
        return "[Earlier history could not be summarized this wake and was dropped]"

    monkeypatch.setattr(setup.runtime, "compaction_summarize", truncated)
    await setup.store.write_guild(GUILD, verbatim_wake_aged(AGE_FOLD + 60))

    await proactive.compact_idle_histories(setup.runtime)

    stored = await setup.stored()
    assert is_summary_only(stored)
    assert VERBATIM not in dumped(stored)


async def test_the_kept_tail_keeps_its_age(setup):
    # A size compaction keeps 8 messages: their age counts from when they
    # entered, not from the compaction, and the note pair is not verbatim.
    old = verbatim_wake_aged(AGE_FOLD + 60)
    await setup.store.write_guild(GUILD, [*memory_note_pair("earlier"), *old])

    assert await setup.store.guild_age(GUILD) == pytest.approx(
        time.time() - AGE_FOLD - 60, abs=5
    )
    assert await proactive.compact_idle_histories(setup.runtime) == {
        GUILD: "folded (aged)"
    }


async def test_the_clock_survives_a_restart_and_an_index_loss(setup):
    # The age lives in the messages: with the index gone, the startup pass
    # reads it back from what is stored.
    await setup.store.write_guild(GUILD, verbatim_wake_aged(AGE_FOLD + 60))
    await setup.redis.delete(AGE_INDEX_KEY)

    assert await setup.store.index_guild_ages() == 1
    assert await proactive.compact_idle_histories(setup.runtime) == {
        GUILD: "folded (aged)"
    }


async def test_a_note_alone_has_no_age(setup):
    await setup.store.write_guild(GUILD, memory_note_pair("only a note"))

    assert await setup.store.guild_age(GUILD) is None


async def test_the_index_is_not_trusted_over_the_stored_history(setup):
    # A stale index entry (the history was purged to something newer) does
    # not fold a history whose messages are young.
    await setup.store.write_guild(GUILD, verbatim_wake())
    await setup.store.set_age(GUILD, time.time() - AGE_FOLD - 3600)

    assert await proactive.compact_idle_histories(setup.runtime) == {
        GUILD: "written since"
    }
    assert VERBATIM in dumped(await setup.stored())
    assert await setup.store.guild_age(GUILD) > time.time() - 60


def test_the_note_prefix_matches_the_agents():
    from smarter_dev.bot.proactive.agent import MEMORY_NOTE_PREFIX
    from smarter_dev.bot.proactive.history_store import NOTE_PREFIX

    assert MEMORY_NOTE_PREFIX.startswith(NOTE_PREFIX)


def test_the_age_bound_leaves_margin_before_24_hours():
    assert AGENT_VERBATIM_AGE_FOLD_AT < AGENT_VERBATIM_MAX_AGE
    assert AGENT_VERBATIM_MAX_AGE.total_seconds() - AGE_FOLD >= 60 * 30


# -- the chat agent's 24-hour cap (#532) --


async def test_chat_memory_never_outlives_24_hours_of_writes(setup):
    memory = chat_memory.ChatMemory(setup.redis)
    await memory.write_history(7, verbatim_wake())
    await memory.write_notes(7, "notes")
    await memory.write_topic(7, "topic")
    # A fresh channel: the idle window applies.
    assert 0 < await setup.redis.ttl("chat_agent:7:history") <= 7200

    # The channel's clock has 90 minutes left: no write runs past it.
    await setup.redis.pexpire("chat_agent:7:born", 90 * 60 * 1000)
    await memory.write_history(7, verbatim_wake())
    await memory.write_notes(7, "notes")
    await memory.write_topic(7, "topic")
    for key in ("history", "notes", "topic", "topic_ts"):
        assert await setup.redis.ttl(f"chat_agent:7:{key}") <= 90 * 60

    # 10 minutes left, written with the guarded (expected_raw) form too.
    await setup.redis.pexpire("chat_agent:7:born", 10 * 60 * 1000)
    raw = await setup.redis.get("chat_agent:7:history")
    assert await memory.write_history(7, verbatim_wake(), expected_raw=raw)
    assert await setup.redis.ttl("chat_agent:7:history") <= 10 * 60


async def test_chat_memory_clock_starts_over_when_every_key_is_gone(setup):
    memory = chat_memory.ChatMemory(setup.redis)
    await memory.write_history(7, verbatim_wake())
    await setup.redis.pexpire("chat_agent:7:born", 5000)
    await memory.clear_history(7)
    await memory.write_notes(7, "a")
    await memory.clear_notes(7)

    await memory.write_history(7, verbatim_wake())  # a new conversation

    assert await setup.redis.ttl("chat_agent:7:history") > 3600
    assert await setup.redis.ttl("chat_agent:7:born") > 23 * 3600


async def test_a_purge_rewrite_keeps_the_chat_cap(setup):
    memory = chat_memory.ChatMemory(setup.redis)
    await memory.write_history(7, verbatim_wake())
    await setup.redis.pexpire("chat_agent:7:born", 30 * 60 * 1000)
    await memory.write_history(7, verbatim_wake())
    raw = await memory.read_history_raw(7)

    assert await memory.replace_history_if_unchanged(7, raw, verbatim_wake())

    assert await setup.redis.ttl("chat_agent:7:history") <= 30 * 60
