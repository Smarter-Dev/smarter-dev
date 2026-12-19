"""Every live Jev call names jev-1.16.0, and every one of those ids is priced.

TypeSafe deprecates Jev 1.13 and 1.14 (#5). The live paths pin the version
in different shapes: the bot passes ``typesafe:``-prefixed ids through
pydantic-ai, the web search modules and the ledger carry the bare id. The
frozen eval experiments keep the version they were scored at.
"""

from __future__ import annotations

import importlib
import logging
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from scripts.proactive_eval import benchmark_watchers
from scripts.proactive_eval import jev_batch_subset
from scripts.proactive_eval import jev_pilot
from scripts.proactive_eval import smoke_models
from smarter_dev.bot import spam_ring
from smarter_dev.bot.agents import message_gate
from smarter_dev.bot.moderation_coordinator import classifier
from smarter_dev.bot.plugins import proactive
from smarter_dev.bot.proactive.watcher import JevWatcherRunner
from smarter_dev.web import llm_pricing
from smarter_dev.web.web_search import address
from smarter_dev.web.web_search import ranking

REPO_ROOT = Path(__file__).resolve().parents[1]
CURRENT_JEV = "jev-1.16.0"
CURRENT_PREFIXED_JEV = f"typesafe:{CURRENT_JEV}"
FROZEN_EXPERIMENT_JEV = "typesafe:jev-1.13.0"
JEV_LIST_PRICE_PER_MILLION_USD = Decimal("0.042")


def _configmap_value(key: str) -> str:
    documents = yaml.safe_load_all((REPO_ROOT / "k8s" / "configmap.yaml").read_text())
    values = [
        document["data"][key]
        for document in documents
        if document and key in document.get("data", {})
    ]
    assert len(values) == 1, f"{key} must be set exactly once in the ConfigMap"
    return values[0]


@pytest.fixture
def search_modules_with_env(monkeypatch):
    """Re-read the search modules' env-driven model ids, then restore them."""

    def reload(**env: str | None):
        for name, value in env.items():
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        return importlib.reload(ranking), importlib.reload(address)

    yield reload
    monkeypatch.delenv("WEB_SEARCH_RANK_MODEL", raising=False)
    monkeypatch.delenv("WEB_SEARCH_ADDRESS_MODEL", raising=False)
    importlib.reload(ranking)
    importlib.reload(address)


def test_bot_paths_pin_the_prefixed_current_jev():
    assert proactive.DEFAULT_WATCHER_MODEL == CURRENT_PREFIXED_JEV
    assert message_gate.GATE_MODEL_ID == CURRENT_PREFIXED_JEV
    assert spam_ring.JEV_MODEL_ID == CURRENT_PREFIXED_JEV
    assert JevWatcherRunner(model="test").model_id == CURRENT_PREFIXED_JEV


def test_deployment_config_matches_the_runtime_default():
    assert (
        _configmap_value("PROACTIVE_WATCHER_MODEL") == proactive.DEFAULT_WATCHER_MODEL
    )


def test_search_paths_default_to_the_bare_current_jev(search_modules_with_env):
    rank_module, address_module = search_modules_with_env(
        WEB_SEARCH_RANK_MODEL=None, WEB_SEARCH_ADDRESS_MODEL=None
    )

    assert rank_module.RANK_MODEL == CURRENT_JEV
    assert address_module.ADDRESS_MODEL == CURRENT_JEV


def test_search_model_overrides_still_win(search_modules_with_env):
    rank_module, address_module = search_modules_with_env(
        WEB_SEARCH_RANK_MODEL="jev-override-rank",
        WEB_SEARCH_ADDRESS_MODEL="jev-override-address",
    )

    assert rank_module.RANK_MODEL == "jev-override-rank"
    assert address_module.ADDRESS_MODEL == "jev-override-address"


def test_watcher_model_override_still_wins(monkeypatch):
    monkeypatch.setenv(proactive.WATCHER_MODEL_ENV_VAR, "z-ai/glm-5.3-flash")
    runtime = proactive.ProactiveRuntime(SimpleNamespace(d={}), start_consumers=False)

    assert runtime.watcher_model_id == "z-ai/glm-5.3-flash"
    assert not runtime.uses_jev_batching


def test_moderation_classifier_calls_the_bare_current_jev(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key")

    assert classifier.build_jev_model().model_name == CURRENT_JEV


@pytest.mark.parametrize(
    "model_id",
    [
        CURRENT_JEV,
        CURRENT_PREFIXED_JEV,
        proactive.DEFAULT_WATCHER_MODEL,
        message_gate.GATE_MODEL_ID,
        spam_ring.JEV_MODEL_ID,
        llm_pricing.JEV_MODEL_ID,
    ],
)
def test_every_live_jev_id_is_priced_at_list_price(model_id, caplog):
    with caplog.at_level(logging.WARNING, logger="smarter_dev.web.llm_pricing"):
        cost = llm_pricing.calc_cost(1_000_000, 1_000_000, model_id)

    assert "No pricing found" not in caplog.text
    assert cost == JEV_LIST_PRICE_PER_MILLION_USD


def test_runnable_smoke_default_names_the_current_jev_not_an_alias():
    jev_models = [model for model in smoke_models.DEFAULT_MODELS if "jev" in model]

    assert jev_models == [CURRENT_PREFIXED_JEV]


def test_frozen_experiments_keep_the_version_they_were_scored_at():
    assert jev_pilot.JEV_MODEL_ID == FROZEN_EXPERIMENT_JEV
    assert jev_batch_subset.MODEL_ID == FROZEN_EXPERIMENT_JEV
    assert benchmark_watchers.PINNED_JEV_MODEL_ID == FROZEN_EXPERIMENT_JEV
