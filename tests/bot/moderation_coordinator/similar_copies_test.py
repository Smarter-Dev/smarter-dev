"""Near-identical posts are one post (#561).

The 2026-12-02 13:19Z Belgium pitch went to #introductions and #general six
seconds apart, the second copy ending ``you!+``. Matching was exact, so the
promotional gate saw no cross-post and the DM-request rule opened two
incidents: two warnings, two DMs. These tests run the real tracker and the
real rules; the negative controls are the pairs that must stay two posts.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from smarter_dev.bot.moderation_coordinator import rules
from smarter_dev.bot.moderation_coordinator import similarity as sim
from smarter_dev.bot.moderation_coordinator.model import ABUSE
from smarter_dev.bot.moderation_coordinator.model import DM_REQUEST
from smarter_dev.bot.moderation_coordinator.model import PROMOTIONAL_SPAM
from smarter_dev.bot.moderation_coordinator.model import SCAM
from smarter_dev.bot.moderation_coordinator.model import RecentPost
from smarter_dev.bot.moderation_coordinator.state import RecentPosts
from tests.bot.moderation_coordinator import act_test
from tests.bot.moderation_coordinator.act_test import FIRST
from tests.bot.moderation_coordinator.act_test import REPORTS
from tests.bot.moderation_coordinator.act_test import _actions
from tests.bot.moderation_coordinator.act_test import _incident_ids
from tests.bot.moderation_coordinator.act_test import harness
from tests.bot.moderation_coordinator.dm_request_jev_test import NEWCOMER
from tests.bot.moderation_coordinator.dm_request_jev_test import _case_for
from tests.bot.moderation_coordinator.promo_test import DANNIE
from tests.bot.moderation_coordinator.promo_test import PROMO
from tests.bot.moderation_coordinator.promo_test import QUESTION
from tests.bot.moderation_coordinator.promo_test import _case
from tests.bot.moderation_coordinator.replay_cases import GENERAL
from tests.bot.moderation_coordinator.replay_cases import NOW
from tests.bot.moderation_coordinator.replay_cases import OTHER
from tests.bot.moderation_coordinator.replay_cases import say

PITCH = (
    "Hi everyone, I'm Lars from Belgium and I'm looking for a Python study "
    "partner to build small projects with. I know the basics and want to "
    "learn Django. DM me if that sounds good to you!"
)

# -- the measure: pairs that match, and pairs that must not -------------------

MATCHES = {
    "belgium you!/you!+": (PITCH, PITCH + "+"),
    "an emoji added": (PITCH, PITCH.replace("Hi everyone,", "Hi everyone 👋,") + " 🚀"),
    "greeting and name changed": (
        PITCH,
        PITCH.replace("Hi everyone, I'm Lars", "Hey guys, I'm Jan"),
    ),
    "one short sentence swapped": (
        PITCH,
        PITCH.replace(
            "I know the basics and want to learn Django.",
            "I am free most evenings and weekends.",
        ),
    ),
}
NON_MATCHES = {
    "thanks!/thanks a lot": ("thanks!", "thanks a lot"),
    "yes/yes (two channels)": ("yes", "yes"),
    "short but identical": ("sounds good to me!", "sounds good to me!"),
    "same snippet, two help channels": (
        "Try this:\n```py\nfor i in range(10):\n    print(i)\n```",
        "Here you go:\n```py\nfor i in range(10):\n    print(i)\n```",
    ),
    "code only": (
        "```py\nx = [i for i in range(100) if i % 2]\n```",
        "```py\nx = [i for i in range(100) if i % 2]\n```",
    ),
    "only emoji": ("🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥", "🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥"),
    "reworded repost (#559)": (
        PITCH,
        "Hey! Belgian dev here, searching for someone to practise Python with "
        "and make little apps together. Still a beginner, keen on Django. "
        "Message me privately if you're interested!",
    ),
    "same lead-in, different ask": (
        "Hi everyone, I'm looking for feedback on my portfolio site, link in bio",
        "Hi everyone, I'm looking for a job as a junior dev in Berlin, anyone hiring?",
    ),
    "same template, different post": (
        "Hi everyone, I'm Sam and I'm looking for a Rust study partner to build "
        "small projects with.",
        "Hi everyone, I'm Priya and I'm looking for a designer to build a small "
        "startup project with.",
    ),
}


@pytest.mark.parametrize("pair", MATCHES, ids=list(MATCHES))
def test_a_pair_that_is_one_post_matches(pair):
    a, b = MATCHES[pair]
    assert sim.similar(sim.comparable(a), sim.comparable(b))
    assert sim.similar(sim.comparable(b), sim.comparable(a))


@pytest.mark.parametrize("pair", NON_MATCHES, ids=list(NON_MATCHES))
def test_a_pair_that_is_two_posts_does_not_match(pair):
    a, b = NON_MATCHES[pair]
    assert not sim.similar(sim.comparable(a), sim.comparable(b))


def test_the_threshold_is_what_separates_them():
    """The control for the one constant: at 0.95 the swapped-sentence pair
    falls out, at 0.6 the same-template pair comes in. Each side of the line
    is the threshold's doing, not an accident of the texts."""
    swapped = [sim.comparable(t) for t in MATCHES["one short sentence swapped"]]
    template = [sim.comparable(t) for t in NON_MATCHES["same template, different post"]]
    assert sim.similar(*swapped) and not sim.similar(*swapped, threshold=0.95)
    assert not sim.similar(*template) and sim.similar(*template, threshold=0.6)


def test_a_text_is_cut_before_it_is_compared_and_held():
    assert len(sim.comparable("a" * 5000)) == sim.COMPARED_CHARS
    # A copy is a copy by how it opens: the tail past the cap is not compared.
    assert sim.similar(
        sim.comparable(PITCH * 20 + "one ending"),
        sim.comparable(PITCH * 20 + "another"),
    )


# -- the tracker: bounded, and the text it holds is the capped one ------------


def test_the_tracker_holds_at_most_the_capped_text_for_a_bounded_window():
    from smarter_dev.bot.moderation_coordinator import state

    posts = RecentPosts()
    for index in range(state.MAX_RECENT_POSTS + 20):
        posts.record(
            "g",
            "a",
            RecentPost(
                "c",
                str(index),
                float(index) / 100,
                f"h{index}",
                text=sim.comparable("x" * 5000),
            ),
        )
    held = posts.read("g", "a", 1.0)
    assert len(held) <= state.MAX_RECENT_POSTS
    assert all(len(post.text) <= sim.COMPARED_CHARS for post in held)
    # Two minutes on, the author has nothing left in the tracker.
    assert posts.read("g", "a", 1.0 + state.RECENT_POST_SECONDS + 1) == []


# -- the promotional gate: a near copy is a cross-post -------------------------


async def test_a_near_copy_in_another_channel_is_rated_as_a_cross_post():
    posts = [
        say(DANNIE, PROMO, NOW),
        say(DANNIE, PROMO + "!+", NOW + timedelta(seconds=6), channel=OTHER),
    ]
    h = harness(_case(DANNIE, posts, FIRST, {PROMOTIONAL_SPAM: (True, 0.94)}))

    await h.judge(*posts)

    assert len(h.calls.jev) == 1  # one question for the pair
    assert {p.message_id for p in posts} <= h.deleted()
    assert h.port.count("timeout", DANNIE.id) == 1


async def test_a_reworded_repost_is_not_rated_as_a_cross_post():
    """The control: same author, same two channels, a rewrite. The gate does
    not see a copy, so no cross-post rating is asked for."""
    posts = [
        say(DANNIE, PROMO, NOW),
        say(
            DANNIE,
            "Want more followers? I sell real views and subscribers, prices from "
            "five dollars. Write to me on Instagram, dannie.growth",
            NOW + timedelta(seconds=6),
            channel=OTHER,
        ),
    ]
    h = harness(_case(DANNIE, posts, FIRST, {PROMOTIONAL_SPAM: (True, 0.94)}))

    await h.judge(*posts)

    assert h.calls.jev == []
    assert h.port.count("timeout", DANNIE.id) == 0


# -- the DM-request rule: the Belgium pair is one incident ---------------------


async def test_the_belgium_pair_under_the_dm_rule_is_one_incident_and_one_warning():
    posts = [
        say(NEWCOMER, PITCH, NOW),
        say(NEWCOMER, PITCH + "+", NOW + timedelta(seconds=6), channel=OTHER),
    ]
    h = harness(
        _case_for(
            posts,
            {PROMOTIONAL_SPAM: (False, 0.9), DM_REQUEST: (True, 0.95)},
            ring=None,
        )
    )

    await h.judge(*posts)

    assert {p.message_id for p in posts} <= h.deleted()
    assert len(h.deleted() & {p.message_id for p in posts}) == 2
    assert len(await _incident_ids()) == 1
    warns = [r for kind, r in await _actions() if kind == "warn"]
    assert warns == [rules.DM_REQUEST_WARNING]
    assert [user for user, _ in h.messenger.dms] == [NEWCOMER.id]


async def test_the_belgium_pair_is_two_incidents_when_the_copies_are_not_grouped(
    monkeypatch,
):
    """The control for the grouping itself: with it switched off the same pair
    is the old outcome (two incidents), so the test above is the grouping's
    doing and not the gateway's exact fingerprint."""
    monkeypatch.setattr(act_test.act_module, "_copy_aliases", lambda *_: ())
    posts = [
        say(NEWCOMER, PITCH, NOW),
        say(NEWCOMER, PITCH + "+", NOW + timedelta(seconds=6), channel=OTHER),
    ]
    h = harness(
        _case_for(
            posts,
            {PROMOTIONAL_SPAM: (False, 0.9), DM_REQUEST: (True, 0.95)},
            ring=None,
        )
    )

    await h.judge(*posts)

    assert len(await _incident_ids()) == 2


async def test_two_different_dm_requests_stay_two_incidents():
    """The control for the must-not-match side: the same member's two other
    DM requests, a rewrite apart, are two posts and two incidents."""
    posts = [
        say(NEWCOMER, PITCH, NOW),
        say(
            NEWCOMER,
            "Hey! Belgian dev here, searching for someone to practise Python "
            "with and make little apps together. Message me privately!",
            NOW + timedelta(seconds=6),
            channel=OTHER,
        ),
    ]
    h = harness(
        _case_for(
            posts,
            {PROMOTIONAL_SPAM: (False, 0.9), DM_REQUEST: (True, 0.95)},
            ring=None,
        )
    )

    await h.judge(*posts)

    assert len(await _incident_ids()) == 2


# -- a copy another rule acted on keeps its own warning -------------------------


async def test_a_copy_removed_by_another_rule_still_gets_its_own_warning():
    """``@everyone`` + the pitch, then the same pitch without the ping: the
    first is the @everyone rule's, the second the DM rule's. Each removal is
    told to the member on its own; the second is not folded into the first's
    incident, where the one-warning-per-incident rule would swallow it."""
    posts = [
        say(NEWCOMER, "@everyone " + PITCH, NOW),
        say(NEWCOMER, PITCH, NOW + timedelta(seconds=30), channel=OTHER),
    ]
    case = replace(
        _case_for(
            posts,
            {
                PROMOTIONAL_SPAM: (False, 0.9),
                DM_REQUEST: (True, 0.95),
                SCAM: (False, 0.9),
                ABUSE: (False, 0.9),
            },
            ring=None,
        ),
        # The @everyone post is the ping's; the DM question is no on it.
        answers_by_text={"@everyone": {DM_REQUEST: (False, 0.9)}},
    )
    h = harness(case)

    await h.judge(*posts)

    assert {p.message_id for p in posts} <= h.deleted()
    warns = sorted(r for kind, r in await _actions() if kind == "warn")
    assert warns == sorted([rules.MASS_MENTION_WARNING, rules.DM_REQUEST_WARNING])
    assert len(h.messenger.dms) == 2
    assert len(await _incident_ids()) == 2


async def test_a_ping_removed_repost_keeps_its_warning_when_the_ping_post_was_also_a_dm_request():
    """The likely case of the one above: Jev also says yes to the DM question on
    the ``@everyone`` pitch, so that post is removed by both rules and its
    incident gives the ``@everyone`` warning. The repost without the ping is
    the DM rule's removal alone and has its own warning and DM."""
    posts = [
        say(NEWCOMER, "@everyone " + PITCH, NOW),
        say(NEWCOMER, PITCH, NOW + timedelta(seconds=30), channel=OTHER),
    ]
    case = _case_for(
        posts,
        {
            PROMOTIONAL_SPAM: (False, 0.9),
            DM_REQUEST: (True, 0.95),
            SCAM: (False, 0.9),
            ABUSE: (False, 0.9),
        },
        ring=None,
    )
    h = harness(case)

    await h.judge(*posts)

    assert {p.message_id for p in posts} <= h.deleted()
    warns = sorted(r for kind, r in await _actions() if kind == "warn")
    assert warns == sorted([rules.MASS_MENTION_WARNING, rules.DM_REQUEST_WARNING])
    assert len(h.messenger.dms) == 2
    assert len(await _incident_ids()) == 2


# -- a near copy rated "not spam" says nothing --------------------------------


async def test_a_near_copy_rated_not_spam_opens_no_incident_and_says_no_warned():
    posts = [
        say(DANNIE, QUESTION, NOW),
        say(
            DANNIE,
            QUESTION.replace("skip", "skips"),
            NOW + timedelta(seconds=20),
            channel=OTHER,
        ),
    ]
    h = harness(_case(DANNIE, posts, FIRST, {PROMOTIONAL_SPAM: (False, 0.9)}))

    await h.judge(*posts)

    assert len(h.calls.jev) == 1  # still rated: a near copy may be the ad
    assert h.deleted() & {p.message_id for p in posts} == set()
    assert await _incident_ids() == set()
    assert h.messenger.dms == []


async def test_an_exact_copy_rated_not_spam_still_reports_the_warning():
    """The control: the same two posts, identical. The spam engine's own
    duplicate check saw an exact copy and warned, so the note and the
    incident stay as they were."""
    posts = [
        say(DANNIE, QUESTION, NOW),
        say(DANNIE, QUESTION, NOW + timedelta(seconds=20), channel=OTHER),
    ]
    h = harness(_case(DANNIE, posts, FIRST, {PROMOTIONAL_SPAM: (False, 0.9)}))

    await h.judge(*posts)

    assert len(await _incident_ids()) == 1
    assert "warned, Jev said not spam" in h.port.latest_report_text(REPORTS)


async def test_belgium_copy_one_yes_copy_two_no_is_one_incident_not_two():
    posts = [
        say(NEWCOMER, PITCH, NOW),
        say(NEWCOMER, PITCH + "+", NOW + timedelta(seconds=6), channel=OTHER),
    ]
    case = replace(
        _case_for(
            posts,
            {
                PROMOTIONAL_SPAM: (False, 0.9),
                DM_REQUEST: (True, 0.95),
                SCAM: (False, 0.9),
                ABUSE: (False, 0.9),
            },
            ring=None,
        ),
        answers_by_text={"you!+": {DM_REQUEST: (False, 0.9)}},
    )
    h = harness(case)

    await h.judge(*posts)

    assert posts[0].message_id in h.deleted()
    assert posts[1].message_id not in h.deleted()
    assert len(await _incident_ids()) == 1
    assert [user for user, _ in h.messenger.dms] == [NEWCOMER.id]


# -- the shared promo answer ---------------------------------------------------


async def test_three_near_copies_in_three_channels_are_one_jev_request():
    """Pins ``promo_group_key``: each later copy reuses the first copy's
    answer; under its own key the third would ask again."""
    third = "702178352395589999"
    posts = [
        say(DANNIE, PROMO, NOW),
        say(DANNIE, PROMO + "!", NOW + timedelta(seconds=6), channel=OTHER),
        say(DANNIE, PROMO + "!!", NOW + timedelta(seconds=12), channel=third),
    ]
    h = harness(_case(DANNIE, posts, FIRST, {PROMOTIONAL_SPAM: (False, 0.9)}))

    await h.judge(*posts)

    assert len(h.calls.jev) == 1


# -- the @everyone rule ---------------------------------------------------------


async def test_a_near_copied_everyone_ping_is_one_incident_and_one_warning():
    ping = "@everyone come join my new minecraft server, free ranks for everyone"
    posts = [
        say(act_test.PINGER, ping, NOW),
        say(act_test.PINGER, ping + "!!", NOW + timedelta(seconds=6), channel=OTHER),
    ]
    h = await act_test._ping_case(*posts)

    assert {p.message_id for p in posts} <= h.deleted()
    assert len(await _incident_ids()) == 1
    assert [r for kind, r in await _actions() if kind == "warn"] == [
        rules.MASS_MENTION_WARNING
    ]
    assert len(h.messenger.dms) == 1


async def test_two_different_everyone_pings_stay_two_incidents():
    posts = [
        say(act_test.PINGER, "@everyone come join my new minecraft server", NOW),
        say(
            act_test.PINGER,
            "@everyone anyone up for a code jam this weekend? sign up below",
            NOW + timedelta(seconds=6),
            channel=OTHER,
        ),
    ]
    h = await act_test._ping_case(*posts)

    assert len(await _incident_ids()) == 2
    assert len(h.messenger.dms) == 2


# -- the helpers the rules share -----------------------------------------------


def test_copies_outside_the_window_or_by_text_only_are_not_grouped():
    facts = say(NEWCOMER, PITCH, NOW)
    text = sim.comparable(PITCH)
    near = RecentPost(OTHER, "1", NOW.timestamp() - 6, "h", text=text)
    late = RecentPost(OTHER, "2", NOW.timestamp() - 600, "h2", text=text)
    other = RecentPost(OTHER, "3", NOW.timestamp() - 6, "h3", text="something else")
    untracked = RecentPost(GENERAL, "4", NOW.timestamp() - 6, "h4")
    found = rules.near_copies(facts, text, [near, late, other, untracked])
    assert [post.message_id for post in found] == ["1"]
    assert rules.near_copies(facts, "", [near]) == []
