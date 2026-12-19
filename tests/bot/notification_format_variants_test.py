"""The notification format variants handed to the agent worker (#4) are the
ones their generator makes today, so the bot and the worker check the same
saved histories."""

from __future__ import annotations

import json

import pytest

from tests.bot.notification_format_variants import VARIANT_FACTS
from tests.bot.notification_format_variants import variant_facts
from tests.bot.notification_format_variants import variants
from tests.bot.selective_history_fixture import FIXTURES

VARIANTS = variants()


@pytest.mark.parametrize("name", sorted(VARIANTS))
def test_each_committed_variant_is_what_its_generator_makes(name):
    build, _ = VARIANTS[name]

    assert (FIXTURES / name).read_text() == build()


def test_the_committed_variant_facts_are_what_the_generator_makes():
    assert json.loads(VARIANT_FACTS.read_text()) == variant_facts()


def test_every_variant_names_the_shared_history_it_was_made_from():
    for name, facts in variant_facts().items():
        assert (FIXTURES / facts["from"]).is_file(), name
