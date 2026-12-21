#!/usr/bin/env python
"""Replay a fixture day through a bot adapter on a periodic-activation loop.

Simulates the future proactive bot waking every --every seconds over the
pulled day, calls the chosen adapter for each non-empty window, and writes a
run record (activations, responses, token usage, USD cost) that stage 4
scores. Ends with the cost summary the repo owner asked for: cost per day,
30-day projection, and cadence sensitivity.

Real days came from fetch_history.py, removed in task #71, so only days
pulled before then can be replayed, plus the fixtures run_mode1 writes under
data/mode1/. run_mode1 also still uses this module's adapter and cost helpers.

Usage:
    uv run python -m scripts.proactive_eval.simulate scripts/proactive_eval/data/<fixture>.jsonl \
        [--every 300] [--model gemini-3.5-flash-lite] [--adapter baseline|silent] \
        [--history-size 60] [--out path.json]

The baseline adapter needs the provider API key for --model in .env.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

from dotenv import load_dotenv
from genai_prices import Usage
from genai_prices import calc_price
from pydantic_ai.messages import ModelMessagesTypeAdapter

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(SCRIPTS_DIR))
load_dotenv(REPO_ROOT / ".env")

import eval_prices  # noqa: E402  — prices for models newer than the snapshot

from scripts.proactive_eval.adapters import BaselineAdapter  # noqa: E402
from scripts.proactive_eval.adapters import SilentAdapter  # noqa: E402
from scripts.proactive_eval.replay_tools import replay_parity_tools  # noqa: E402
from scripts.proactive_eval.simulation import ActivationResult  # noqa: E402
from scripts.proactive_eval.simulation import FixtureMessage  # noqa: E402
from scripts.proactive_eval.simulation import format_cost_summary  # noqa: E402
from scripts.proactive_eval.simulation import run_simulation  # noqa: E402
from scripts.proactive_eval.twopass.adapter import TwoPassAdapter  # noqa: E402
from scripts.proactive_eval.twopass.agent import OPERATING_POLICY_BRIEF  # noqa: E402
from scripts.proactive_eval.twopass.agent import KimiAgentRunner  # noqa: E402
from scripts.proactive_eval.twopass.agent import build_agent_system_prompt  # noqa: E402
from scripts.proactive_eval.twopass.agent import build_kimi_agent  # noqa: E402
from scripts.proactive_eval.twopass.environment import InstructionStore  # noqa: E402
from scripts.proactive_eval.twopass.models import build_twopass_model  # noqa: E402
from scripts.proactive_eval.twopass.models import build_watcher_runner  # noqa: E402
from scripts.proactive_eval.twopass.models import resolve_agent_model_id  # noqa: E402
from scripts.proactive_eval.twopass.watcher import SkimRunner  # noqa: E402
from scripts.proactive_eval.twopass.windows import two_pass_windows  # noqa: E402
from smarter_dev.bot.proactive.parity import ProactiveDeps  # noqa: E402
from smarter_dev.shared.model_catalog import MODEL_CATALOG  # noqa: E402
from smarter_dev.shared.model_catalog import ModelProvider  # noqa: E402
from smarter_dev.shared.request_usage import RequestTokens  # noqa: E402
from smarter_dev.web.llm_pricing import calc_cost_by_request  # noqa: E402

eval_prices.install()

DEFAULT_BASELINE_MODEL = "gemini-3.5-flash-lite"
DEFAULT_TWOPASS_AGENT_MODEL = "kimi-k3"
DEFAULT_TWOPASS_WATCHER_MODEL = "deepseek/deepseek-v4-flash"
DEFAULT_TWOPASS_SKIM_MODEL = DEFAULT_TWOPASS_WATCHER_MODEL

RUNS_DIR = Path(__file__).resolve().parent / "data" / "runs"

_PROVIDER_IDS = {
    ModelProvider.GOOGLE: "google",
    ModelProvider.OPENAI: "openai",
    ModelProvider.ANTHROPIC: "anthropic",
    ModelProvider.OPENROUTER: "openrouter",
}


def _provider_id_for(model_id: str) -> str:
    for model in MODEL_CATALOG:
        if model.model_id == model_id:
            return _PROVIDER_IDS.get(model.provider, model.provider.name.lower())
    if model_id.startswith(("gpt-", "openai/")):
        return "openai"
    if "/" in model_id:
        return "openrouter"
    return "google"


def _usage_cost(
    model_id: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int = 0,
    requests: list[dict] | None = None,
) -> float:
    """List-price USD for one model's usage; zero usage skips the lookup."""
    if not (input_tokens or output_tokens or cache_read_tokens):
        return 0.0
    if model_id.startswith("claude-"):
        # Direct Opus IDs are outside the chat catalog. Use the same 1-hour
        # cache pricing and per-request tiers as the proactive usage ledger.
        total = RequestTokens(
            input_tokens, output_tokens, cache_read_tokens, cache_write_tokens
        )
        return float(
            calc_cost_by_request(
                model_id, total, (RequestTokens(**r) for r in requests or ())
            )
        )
    if model_id.startswith("typesafe:"):
        # Published Jev list price as of 2026-09-15. Environment overrides
        # preserve exact accounting for accounts with contracted rates.
        input_rate = os.getenv("TYPESAFE_INPUT_PRICE_PER_MILLION_USD", "0.042")
        output_rate = os.getenv("TYPESAFE_OUTPUT_PRICE_PER_MILLION_USD", "0.0")
        return (
            input_tokens * float(input_rate) + output_tokens * float(output_rate)
        ) / 1_000_000
    priced = calc_price(
        Usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
        ),
        model_ref=model_id,
        provider_id=_provider_id_for(model_id),
    )
    return float(priced.total_price)


def model_cost_calculator(model_id: str) -> Callable[[ActivationResult], float]:
    """USD cost of one activation at list price.

    Multi-model results (``usage_by_model`` set) price each entry at its own
    model's list price; otherwise the whole usage is priced on ``model_id``.
    Zero-usage entries cost nothing and skip the price lookup entirely, so
    unpriceable model ids only fail once real tokens are spent.
    """

    def activation_cost(result: ActivationResult) -> float:
        if result.usage_by_model is not None:
            return sum(
                _usage_cost(
                    usage_model_id,
                    usage.get("input_tokens", 0),
                    usage.get("output_tokens", 0),
                    usage.get("cache_read_tokens", 0),
                    usage.get("cache_write_tokens", 0),
                    usage.get("requests"),
                )
                for usage_model_id, usage in result.usage_by_model.items()
            )
        return _usage_cost(
            model_id,
            result.input_tokens,
            result.output_tokens,
            result.cache_read_tokens,
            result.cache_write_tokens,
        )

    return activation_cost


def _load_fixture(fixture_path: Path) -> tuple[list[FixtureMessage], dict]:
    messages = [
        FixtureMessage.from_record(json.loads(line))
        for line in fixture_path.read_text(encoding="utf-8").splitlines()
    ]
    meta_path = fixture_path.parent / f"{fixture_path.stem}.meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    return messages, meta


def _bot_display_name(messages: list[FixtureMessage], bot_user_id: str) -> str:
    for message in messages:
        if message.author_id == bot_user_id:
            return message.author_display
    return "the proactive bot"


def _default_out_path(
    fixture_path: Path, adapter_name: str, model_id: str, cadence_seconds: int
) -> Path:
    model_slug = model_id.replace("/", "-")
    return (
        RUNS_DIR
        / f"{fixture_path.stem}.{adapter_name}.{model_slug}.{cadence_seconds}s.json"
    )


def _fixture_name_for_record(fixture_path: Path, out_path: Path) -> str:
    """The run record's fixture reference, resolved from the runs dir's data
    dir — keeps subset fixtures under data/cases/ scoreable."""
    data_dir = out_path.parent.parent
    try:
        return str(fixture_path.resolve().relative_to(data_dir.resolve()))
    except ValueError:
        return fixture_path.name


def _build_twopass_adapter(
    args: argparse.Namespace,
    messages: list[FixtureMessage],
    meta: dict,
    bot_display_name: str | None = None,
) -> tuple[TwoPassAdapter, str]:
    agent_model_id = resolve_agent_model_id(
        args.model or DEFAULT_TWOPASS_AGENT_MODEL
    )
    watcher_model_id = args.watcher_model
    skim_model_id = args.skim_model
    if bot_display_name is None:
        bot_display_name = _bot_display_name(messages, meta["bot_user_id"])
    skim = SkimRunner(build_twopass_model(skim_model_id))

    async def compaction_summarize(messages) -> str:
        # Compaction is rare (~100k tokens of agent history); its skim cost
        # is logged but not attributed to an activation. Production
        # self-compacts on the agent model; the replay keeps the cheaper
        # skim.
        dumped = ModelMessagesTypeAdapter.dump_json(messages).decode()
        summary, usage = await skim.skim(dumped)
        print(f"history compaction: {usage}", file=sys.stderr, flush=True)
        return summary

    kimi_agent = build_kimi_agent(
        build_twopass_model(agent_model_id),
        system_prompt=build_agent_system_prompt(
            bot_display_name=bot_display_name,
            bot_user_id=meta["bot_user_id"],
            channel_name=meta["channel_name"],
            guild_name=meta["guild_name"],
        ),
        # Production tool surface: web tools live, everything Discord/API
        # bound stubbed (see replay_tools.py).
        extra_tools=replay_parity_tools(),
        deps_type=ProactiveDeps,
    )

    def replay_deps_factory(**kwargs):
        return ProactiveDeps(
            bot=None,
            channel_id=0,
            guild_id=0,
            channel_name=meta["channel_name"],
            **kwargs,
        )
    adapter = TwoPassAdapter(
        watcher=build_watcher_runner(watcher_model_id),
        agent_runner=KimiAgentRunner(
            agent=kimi_agent, summarize=compaction_summarize
        ),
        skim=skim,
        # The condensed brief also seeds the watcher: it rides every watch
        # call, so brevity is watcher cost.
        instruction_store=InstructionStore(seed=OPERATING_POLICY_BRIEF),
        watcher_model_id=watcher_model_id,
        skim_model_id=skim_model_id,
        agent_model_id=agent_model_id,
        bot_display_name=bot_display_name,
        deps_factory=replay_deps_factory,
    )
    return adapter, agent_model_id


async def run(args: argparse.Namespace) -> None:
    messages, meta = _load_fixture(args.fixture)
    windows = None
    cadence_seconds = args.every
    if args.adapter == "silent":
        adapter = SilentAdapter()
        model_id = "none"
    elif args.adapter == "twopass":
        adapter, agent_model_id = _build_twopass_adapter(args, messages, meta)
        model_id = f"{agent_model_id}+{args.watcher_model}"
        windows = two_pass_windows([m.timestamp for m in messages])
        cadence_seconds = 0  # event-driven; see the burst parameters
    else:
        model_id = args.model or DEFAULT_BASELINE_MODEL
        adapter = BaselineAdapter(
            model_id=model_id,
            bot_display_name=_bot_display_name(messages, meta["bot_user_id"]),
            guild_name=meta["guild_name"],
            channel_name=meta["channel_name"],
            cadence_seconds=args.every,
        )
    out_path = args.out or _default_out_path(
        args.fixture, args.adapter, model_id, cadence_seconds
    )
    record = await run_simulation(
        messages=messages,
        channel_name=meta["channel_name"],
        guild_name=meta["guild_name"],
        bot_user_id=meta["bot_user_id"],
        adapter=adapter,
        adapter_name=args.adapter,
        model_id=model_id,
        cadence_seconds=cadence_seconds,
        history_size=args.history_size,
        activation_cost=model_cost_calculator(model_id),
        fixture_name=_fixture_name_for_record(args.fixture, out_path),
        windows=windows,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    totals = record["totals"]
    print(
        f"\nWrote run record to {out_path}\n"
        f"{totals['activations']} activations "
        f"({totals['activations_with_messages']} with messages, "
        f"{totals['activations_with_responses']} with responses, "
        f"{totals['responses']} responses)\n"
    )
    print(format_cost_summary(record["cost_summary"]))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="simulate",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("fixture", type=Path)
    parser.add_argument("--every", type=int, default=300)
    parser.add_argument(
        "--model",
        default=None,
        help="agent model (default: gemini-3.5-flash-lite for baseline, "
        "kimi-k3 for twopass)",
    )
    parser.add_argument(
        "--adapter",
        choices=("baseline", "silent", "twopass"),
        default="baseline",
    )
    parser.add_argument("--watcher-model", default=DEFAULT_TWOPASS_WATCHER_MODEL)
    parser.add_argument("--skim-model", default=DEFAULT_TWOPASS_SKIM_MODEL)
    parser.add_argument("--history-size", type=int, default=60)
    parser.add_argument("--out", type=Path, default=None)
    return parser


def main() -> None:
    asyncio.run(run(build_parser().parse_args()))


if __name__ == "__main__":
    main()
