"""A member changes their choice while the embedded agent is working.

One wake reads kai's channel through its cached channel copy, then kai
switches to "replies and mentions only" (or opts out) before the next tool
call, during a skim, or before a stored history is summarized. Every text the
model or the skim model receives after that point is read by kai's new
choice. Synthetic users only.
"""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.messages import ModelMessage
from pydantic_ai.messages import ModelMessagesTypeAdapter
from pydantic_ai.messages import ModelRequest
from pydantic_ai.messages import ModelResponse
from pydantic_ai.messages import TextPart
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.models.function import AgentInfo
from pydantic_ai.models.function import FunctionModel

from smarter_dev.bot.privacy.blocked_users import get_blocked_users
from smarter_dev.bot.proactive.agent import COMPACTION_KEEP_MESSAGES
from smarter_dev.bot.proactive.agent import KimiAgentRunner
from smarter_dev.bot.proactive.agent import build_kimi_agent
from smarter_dev.bot.proactive.message_privacy import LedgeredText
from tests.bot.privacy_reply_mention_proactive_test import CHANNEL
from tests.bot.privacy_reply_mention_proactive_test import HIDDEN_WORDS
from tests.bot.privacy_reply_mention_proactive_test import HISTORY_CALL
from tests.bot.privacy_reply_mention_proactive_test import KAI
from tests.bot.privacy_reply_mention_proactive_test import KEPT_WORDS
from tests.bot.privacy_reply_mention_proactive_test import LOOKUP_ASIDE_CALL
from tests.bot.privacy_reply_mention_proactive_test import LOOKUP_MENTION_CALL
from tests.bot.privacy_reply_mention_proactive_test import NIA_WORDS
from tests.bot.privacy_reply_mention_proactive_test import SKIM_CALL
from tests.bot.privacy_reply_mention_proactive_test import SKIM_SUMMARY
from tests.bot.privacy_reply_mention_proactive_test import _deps
from tests.bot.privacy_reply_mention_proactive_test import _wake_with_tools

BRIEF = LedgeredText.plain("NOTIFICATIONS since your last wake (oldest first):")
UNKNOWN_ID_CALL = ("lookup_message", {"channel_id": CHANNEL, "message_id": "1"})


def _selective() -> None:
    get_blocked_users().load(2, [], directed_only_user_ids=[KAI])


def _opted_out() -> None:
    get_blocked_users().load(2, [KAI])


SWITCHES = pytest.mark.parametrize(
    "switch", [_selective, _opted_out], ids=["selective", "opted-out"]
)


def _dumped(messages: list[ModelMessage]) -> str:
    return ModelMessagesTypeAdapter.dump_json(messages).decode()


def _returned_count(messages: list[ModelMessage]) -> int:
    return sum(
        isinstance(part, ToolReturnPart)
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
    )


def _scripted_model(
    calls, *, switch_after: int, switch, model_inputs: list[str]
) -> FunctionModel:
    """Calls each tool in ``calls`` in turn. Once ``switch_after`` tool
    returns have come back, kai's choice changes before the next call."""

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        model_inputs.append(_dumped(messages))
        returned = _returned_count(messages)
        if returned == switch_after:
            switch()
        if returned < len(calls):
            name, args = calls[returned]
            return ModelResponse(
                parts=[ToolCallPart(name, args, tool_call_id=f"call-{returned}")]
            )
        return ModelResponse(parts=[TextPart("done")])

    return FunctionModel(respond)


def _assert_read_by_the_new_choice(text: str, switch) -> None:
    for words in HIDDEN_WORDS:
        assert words not in text
    for words in KEPT_WORDS:
        assert (words in text) is (switch is _selective)
    assert NIA_WORDS in text


@SWITCHES
async def test_tool_reads_after_a_switch_use_the_new_choice(switch):
    """The first read primes the cached channel copy while kai allows every
    message; kai switches; every later read comes from that same copy."""
    calls = (
        HISTORY_CALL,
        LOOKUP_ASIDE_CALL,
        LOOKUP_MENTION_CALL,
        HISTORY_CALL,
        SKIM_CALL,
    )
    model_inputs: list[str] = []
    skim_transcript = AsyncMock(return_value=SKIM_SUMMARY)
    runner = KimiAgentRunner(
        agent=build_kimi_agent(
            _scripted_model(
                calls, switch_after=1, switch=switch, model_inputs=model_inputs
            ),
            system_prompt="be helpful",
        ),
        summarize=AsyncMock(return_value="note"),
    )

    await runner.wake(
        BRIEF.text, replace(_deps(brief_ledger=BRIEF), skim_transcript=skim_transcript)
    )

    _brief_only, first_read, *after_switch = model_inputs
    assert all(words in first_read for words in HIDDEN_WORDS)
    for seen in after_switch:
        _assert_read_by_the_new_choice(seen, switch)
    [skim_input] = [call.args[0] for call in skim_transcript.await_args_list]
    _assert_read_by_the_new_choice(skim_input, switch)
    _assert_read_by_the_new_choice(_dumped(runner.history), switch)


@SWITCHES
async def test_a_skim_written_while_kai_switches_is_withheld(switch):
    model_inputs: list[str] = []

    async def skim_while_kai_switches(transcript: str) -> str:
        switch()
        return SKIM_SUMMARY

    runner = KimiAgentRunner(
        agent=build_kimi_agent(
            _scripted_model(
                (SKIM_CALL,), switch_after=-1, switch=switch, model_inputs=model_inputs
            ),
            system_prompt="be helpful",
        ),
        summarize=AsyncMock(return_value="note"),
    )

    await runner.wake(
        BRIEF.text,
        replace(_deps(brief_ledger=BRIEF), skim_transcript=skim_while_kai_switches),
    )

    assert SKIM_SUMMARY not in model_inputs[-1]
    assert SKIM_SUMMARY not in _dumped(runner.history)


async def test_a_skim_of_only_visible_messages_keeps_its_summary():
    """A skim after the switch reads only what kai still allows, so its
    summary names only allowed messages and reaches the model."""
    _selective()
    model_inputs: list[str] = []
    runner = KimiAgentRunner(
        agent=build_kimi_agent(
            _scripted_model(
                (SKIM_CALL,),
                switch_after=-1,
                switch=_selective,
                model_inputs=model_inputs,
            ),
            system_prompt="be helpful",
        ),
        summarize=AsyncMock(return_value="note"),
    )

    await runner.wake(BRIEF.text, _deps(brief_ledger=BRIEF))

    assert SKIM_SUMMARY in model_inputs[-1]


async def test_tool_notices_still_reach_the_model_while_a_member_is_restricted():
    _selective()
    model_inputs: list[str] = []
    runner = KimiAgentRunner(
        agent=build_kimi_agent(
            _scripted_model(
                (UNKNOWN_ID_CALL,),
                switch_after=-1,
                switch=_selective,
                model_inputs=model_inputs,
            ),
            system_prompt="be helpful",
        ),
        summarize=AsyncMock(return_value="note"),
    )

    await runner.wake(BRIEF.text, _deps(brief_ledger=BRIEF))

    assert "No message with id 1 is visible." in model_inputs[-1]
    assert BRIEF.text in model_inputs[-1]


# -- a history loaded before the switch ---------------------------------------


@SWITCHES
async def test_a_history_loaded_before_a_switch_is_summarized_by_the_new_choice(switch):
    """The guild consumer loads and checks the history, then awaits (a
    memory refresh); kai switches meanwhile. The fold summary and the model
    read the history by kai's new choice."""
    # Three wakes: long enough that the oldest is folded into a summary.
    stored = [*(await _wake_with_tools(HISTORY_CALL)) * 3]
    assert len(stored) > COMPACTION_KEEP_MESSAGES
    summarized: list[str] = []
    model_inputs: list[str] = []

    async def summarize(old: list[ModelMessage]) -> str:
        summarized.append(_dumped(old))
        return "note"

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        model_inputs.append(_dumped(messages))
        return ModelResponse(parts=[TextPart("quiet")])

    runner = KimiAgentRunner(
        agent=build_kimi_agent(FunctionModel(respond), system_prompt="be helpful"),
        summarize=summarize,
        token_limit=1,
        history=stored,
    )
    switch()

    await runner.wake(BRIEF.text, _deps(brief_ledger=BRIEF))

    [summarized_history] = summarized
    _assert_read_by_the_new_choice(summarized_history, switch)


@SWITCHES
async def test_a_history_loaded_before_a_switch_reaches_the_model_by_the_new_choice(
    switch,
):
    stored = await _wake_with_tools(HISTORY_CALL)
    model_inputs: list[str] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        model_inputs.append(_dumped(messages))
        return ModelResponse(parts=[TextPart("quiet")])

    runner = KimiAgentRunner(
        agent=build_kimi_agent(FunctionModel(respond), system_prompt="be helpful"),
        summarize=AsyncMock(return_value="note"),
        history=stored,
    )
    switch()

    await runner.wake(BRIEF.text, _deps(brief_ledger=BRIEF))

    [seen] = model_inputs
    _assert_read_by_the_new_choice(seen, switch)
    _assert_read_by_the_new_choice(_dumped(runner.history), switch)
