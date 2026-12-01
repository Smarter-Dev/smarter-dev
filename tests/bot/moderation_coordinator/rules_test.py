"""The pure rules and the one decision, on plain data."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from smarter_dev.bot.moderation_coordinator import rules
from smarter_dev.bot.moderation_coordinator.decide import decide
from smarter_dev.bot.moderation_coordinator.model import ABUSE
from smarter_dev.bot.moderation_coordinator.model import ANSWERED
from smarter_dev.bot.moderation_coordinator.model import DM_REQUEST
from smarter_dev.bot.moderation_coordinator.model import SCAM
from smarter_dev.bot.moderation_coordinator.model import Attachment
from smarter_dev.bot.moderation_coordinator.model import AuthorHistory
from smarter_dev.bot.moderation_coordinator.model import Cleanup
from smarter_dev.bot.moderation_coordinator.model import LabelVerdict
from smarter_dev.bot.moderation_coordinator.model import PastAction
from smarter_dev.bot.moderation_coordinator.model import Provisional
from smarter_dev.bot.moderation_coordinator.model import RecentPost
from smarter_dev.bot.moderation_coordinator.model import RuleHit
from smarter_dev.bot.moderation_coordinator.model import Sanction
from smarter_dev.bot.moderation_coordinator.model import Verdicts
from smarter_dev.bot.moderation_coordinator.model import settle
from smarter_dev.bot.moderation_coordinator.policy import AttachmentPolicy
from smarter_dev.bot.spam_engine import SpamDecision
from smarter_dev.web.moderation_gateway import types as gw
from tests.bot.moderation_coordinator.replay_cases import NOW
from tests.bot.moderation_coordinator.replay_cases import OTHER
from tests.bot.moderation_coordinator.replay_cases import Member
from tests.bot.moderation_coordinator.replay_cases import say

DAY = 86400
REGULAR = Member("erin", 4, NOW - timedelta(days=900), NOW - timedelta(days=800))
NEWBIE = Member("newbie", 8, NOW - timedelta(days=3), NOW - timedelta(hours=2))
SETTLED = AuthorHistory(is_first_message=False, days_since_last_message=0)


def verdicts(**answers) -> Verdicts:
    return Verdicts({k: settle(k, *v) for k, v in answers.items()})


# -- spam engine, attachments, edit-ping, bump channel -----------------------


def test_spam_engine_mute_warn_and_delete_map_to_hits():
    facts = say(REGULAR, "x", NOW)
    mute = rules.spam_engine_hits(
        facts,
        SpamDecision("mute", ("posting scam links",), True),
        mute_duration_seconds=DAY,
    )
    assert mute[0].sanction == Sanction(gw.TIMEOUT, DAY)
    assert mute[0].cleanup == (Cleanup(facts.channel_id, facts.message_id),)
    warn = rules.spam_engine_hits(
        facts,
        SpamDecision("warn", ("mentioning everyone",), True),
        mute_duration_seconds=DAY,
    )
    assert warn[0].sanction == Sanction(gw.WARN)
    assert warn[0].notice == "spam_warning" and warn[0].cleanup
    assert (
        rules.spam_engine_hits(
            facts, SpamDecision("none", (), False), mute_duration_seconds=DAY
        )
        == []
    )


def test_attachment_tiers():
    policy = AttachmentPolicy(ignored_extensions=(".png",), warn_extensions=(".pdf",))

    def files(*names):
        return say(REGULAR, "", NOW, attachments=tuple(Attachment(n) for n in names))

    assert rules.attachment_hits(files("a.png"), policy) == []
    warned = rules.attachment_hits(files("a.png", "b.pdf"), policy)
    assert warned[0].notice == "attachment_warned" and not warned[0].cleanup
    blocked = rules.attachment_hits(files("b.pdf", "c.exe"), policy)
    assert blocked[0].notice == "attachment_blocked" and blocked[0].cleanup
    assert blocked[0].reason == "blocked attachment type .exe"  # never the name
    # #255: after the last dot is still the member's text, unless it looks
    # like a file type.
    odd = rules.attachment_hits(files("x.call me at 555-0100"), policy)
    assert odd[0].reason == "blocked attachment type (unusual extension)"
    bare = rules.attachment_hits(files("README"), policy)
    assert bare[0].reason == "blocked attachment type (no extension)"


def test_edit_ping_only_on_edits_and_case_sensitive_like_the_handler():
    assert rules.edit_ping_hits(say(REGULAR, "hi @everyone", NOW)) == []
    hit = rules.edit_ping_hits(say(REGULAR, "hi @everyone", NOW, is_edit=True))
    assert hit[0].cleanup and hit[0].sanction is None
    assert rules.edit_ping_hits(say(REGULAR, "hi @Everyone", NOW, is_edit=True)) == []


@pytest.mark.parametrize(
    "text", ["mail me@here.com", "@hereby resign", "`@everyone` is a ping"]
)
def test_an_edit_with_an_email_a_longer_word_or_code_is_not_an_edit_ping(text):
    """Round 3, item 4: the edit-ping read a substring, so an edit to
    ``me@here.com`` was removed as a server-wide mention."""
    assert rules.edit_ping_hits(say(REGULAR, text, NOW, is_edit=True)) == []


def test_bump_channel_chatter_is_cleanup_only():
    chatter = say(REGULAR, "bump pls", NOW, channel="B")
    hit = rules.bump_channel_hits(chatter, frozenset({"B"}))
    assert hit[0].cleanup and hit[0].sanction is None
    assert rules.bump_channel_hits(say(REGULAR, "x", NOW), frozenset({"B"})) == []


# -- high signal ---------------------------------------------------------------


def _metrics(**flags):
    from smarter_dev.bot.spam_engine import SpamMetrics

    values = dict.fromkeys(
        (
            "message_rate",
            "channel_spread",
            "duplicate_message",
            "mass_mention",
            "nitro_scam",
            "scam_link",
            "current_message_mass_mention",
            "current_message_nitro_keyword",
        ),
        False,
    )
    values.update(flags)
    return SpamMetrics(**values)


def test_the_high_signal_set():
    plain = say(REGULAR, "see https://example.com", NOW)
    assert rules.high_signal_reasons(plain, metrics=_metrics()) == ()
    assert rules.high_signal_reasons(plain, metrics=_metrics(scam_link=True)) == (
        "scam link",
    )
    assert rules.high_signal_reasons(plain, metrics=_metrics(nitro_scam=True)) == (
        "mass mention with nitro bait",
    )
    ping_link = say(REGULAR, "@here look https://example.com", NOW)
    assert "mass mention with a link" in rules.high_signal_reasons(
        ping_link, metrics=_metrics()
    )
    # A mass mention alone is the spam engine's warn, not a scam event.
    ping = say(REGULAR, "@here standup in 5", NOW)
    assert rules.high_signal_reasons(ping, metrics=_metrics(mass_mention=True)) == ()
    # Without the spam engine only scam-banner's suspect counts.
    assert rules.high_signal_reasons(
        ping_link, metrics=None, suspect=("four or more images",)
    ) == ("four or more images",)


# -- scam gate -----------------------------------------------------------------


def _review(
    member, content, *, history=SETTLED, recent=(), high_signal=(), attachments=()
):
    facts = say(member, content, NOW, attachments=attachments)
    return rules.scam_gate_review(
        facts,
        key="k",
        history=history,
        recent=recent,
        high_signal=high_signal,
        now=NOW,
    ), facts


def test_scam_gate_needs_content_and_a_reason_to_look():
    assert _review(REGULAR, "nice weather")[0] is None  # no content gate
    assert (
        _review(REGULAR, "docs at https://docs.python.org")[0] is None
    )  # settled author
    assert (
        _review(NEWBIE, "docs at https://docs.python.org")[0] is not None
    )  # joined < 1 day
    first = AuthorHistory(is_first_message=True, days_since_last_message=None)
    assert _review(REGULAR, "my wallet", history=first)[0] is not None
    silent = AuthorHistory(is_first_message=False, days_since_last_message=45)
    assert _review(REGULAR, "free nitro", history=silent)[0] is not None
    moderated = AuthorHistory(
        is_first_message=False,
        days_since_last_message=0,
        actions=(PastAction("timeout", NOW - timedelta(days=10)),),
    )
    review, _ = _review(REGULAR, "airdrop", history=moderated)
    assert review is not None and review.repeat
    # A warning is a day of risk only (Zech, Oct 24).
    warned = AuthorHistory(
        is_first_message=False,
        days_since_last_message=0,
        actions=(PastAction("warn", NOW - timedelta(days=10)),),
    )
    assert _review(REGULAR, "airdrop", history=warned)[0] is None
    images = tuple(Attachment(f"{i}.png", "image/png") for i in range(4))
    review, _ = _review(REGULAR, "", attachments=images)
    assert review.suspect == ("four or more images",)
    # An image the uploader's client left unlabelled still counts.
    unlabelled = tuple(Attachment(f"{i}.png") for i in range(3)) + (
        Attachment("blob", width=640, height=480),
    )
    review, _ = _review(REGULAR, "", attachments=unlabelled)
    assert review.suspect == ("four or more images",)
    # High signal alone opens a review of an established account.
    assert (
        _review(REGULAR, "https://x.example", high_signal=("scam link",))[0] is not None
    )


def test_a_cross_channel_copy_within_ten_seconds_is_a_burst():
    copy = RecentPost(OTHER, "999", NOW.timestamp() - 4, "k")
    review, _ = _review(REGULAR, "https://x.example", recent=(copy,))
    assert review.suspect == ("same post in several channels within 10 s",)
    assert [p.message_id for p in review.copies] == ["999"]
    late = RecentPost(OTHER, "998", NOW.timestamp() - 30, "k")
    assert _review(REGULAR, "https://x.example", recent=(late,))[0] is None


@pytest.mark.parametrize(
    ("member", "high_signal", "history", "expected"),
    [
        (NEWBIE, (), SETTLED, (gw.BAN, None)),
        (NEWBIE, ("scam link",), SETTLED, (gw.BAN, None)),
        # Zech, Oct 25 (#376): an established account's high-signal scam is
        # an hour; a repeat is a day, high-signal or not.
        (REGULAR, ("scam link",), SETTLED, (gw.TIMEOUT, 3600)),
        (
            REGULAR,
            ("scam link",),
            AuthorHistory(False, 0, (PastAction("warn", NOW - timedelta(days=3)),)),
            (gw.TIMEOUT, DAY),
        ),
        (
            REGULAR,
            (),
            AuthorHistory(False, 0, (PastAction("timeout", NOW - timedelta(days=3)),)),
            (gw.TIMEOUT, DAY),
        ),
        (REGULAR, (), AuthorHistory(True, None), (gw.WARN, None)),
    ],
)
def test_a_confirmed_scam_ladder(member, high_signal, history, expected):
    review, facts = _review(
        member, "free nitro https://x.example", history=history, high_signal=high_signal
    )
    hits, outcome, _ = review.resolve(verdicts(scam=(True, 0.9), abuse=(False, 0.9)))
    assert outcome == "violation"
    assert (hits[0].sanction.kind, hits[0].sanction.duration_seconds) == expected
    assert hits[0].model_justified
    assert hits[0].cleanup[0].message_id == facts.message_id


def test_clean_and_unknown_verdicts_propose_nothing():
    review, _ = _review(NEWBIE, "https://x.example")
    assert review.resolve(verdicts(scam=(False, 0.9), abuse=(False, 0.8)))[:2] == (
        [],
        "clean",
    )
    hits, outcome, lines = review.resolve(
        verdicts(scam=(True, 0.5), abuse=(False, 0.9))
    )
    assert (hits, outcome) == ([], "unknown")
    assert "too unsure" in lines[0]
    hits, outcome, _ = review.resolve(Verdicts({SCAM: LabelVerdict(SCAM, "timeout")}))
    assert (hits, outcome) == ([], "unknown")


def test_a_refused_verdict_removes_the_message_and_holds_the_author_a_day():
    review, facts = _review(NEWBIE, "https://x.example")
    refused = {
        label: LabelVerdict(label, "refused", detail="general_harms")
        for label in (SCAM, ABUSE)
    }
    hits, outcome, _ = review.resolve(Verdicts(refused))
    assert outcome == "refused"
    (hit,) = hits
    assert (hit.sanction.kind, hit.sanction.duration_seconds) == (gw.TIMEOUT, DAY)
    assert hit.cleanup[0].message_id == facts.message_id
    assert hit.reason == "held for moderator review"
    assert not hit.model_justified and not hit.high_signal
    assert hit.sanction.review_hold
    assert "general" not in hit.reason  # the member's DM carries the reason


def test_a_yes_beats_a_refusal_and_a_copy_is_removed_only():
    review, _ = _review(NEWBIE, "https://x.example")
    mixed = Verdicts(
        {
            SCAM: LabelVerdict(SCAM, "answered", True, 0.9),
            ABUSE: LabelVerdict(ABUSE, "refused"),
        }
    )
    assert review.resolve(mixed)[1] == "violation"
    copy = replace(review, copy=True)
    hits, outcome, _ = copy.resolve(
        Verdicts({label: LabelVerdict(label, "refused") for label in (SCAM, ABUSE)})
    )
    assert outcome == "refused" and hits[0].sanction is None and hits[0].cleanup


def test_a_refused_check_settles_the_provisional_hold_without_a_sanction():
    hold = Provisional("A", 300, ("scam link",))
    for outcome in ("refused",):
        decision = decide([], refusals={}, provisional=hold, scam_outcome=outcome)
        assert decision.provisional.resolution == "decided"


# -- decide --------------------------------------------------------------------


def test_strongest_per_target_cleanup_once_and_staff_excluded():
    a, b = "A", "B"
    hits = [
        RuleHit("spam_engine", "flood", a, Sanction(gw.WARN), (Cleanup("C", "1"),)),
        RuleHit(
            "scam_gate",
            "scam",
            a,
            Sanction(gw.TIMEOUT, 600),
            (Cleanup("C", "1"), Cleanup("C", "2")),
            model_justified=True,
        ),
        RuleHit(
            "spam_ring", "ring", a, Sanction(gw.TIMEOUT, 7 * DAY), model_justified=True
        ),
        RuleHit("spam_engine", "ping", b, Sanction(gw.WARN), (Cleanup("C", "3"),)),
    ]
    decision = decide(hits, refusals={a: None, b: "holds a staff role"})
    target = decision.targets[a]
    assert target.sanction == Sanction(gw.TIMEOUT, 7 * DAY)
    assert [c.message_id for c in target.cleanup] == ["1", "2"]
    assert set(target.rules) == {"spam_engine", "scam_gate", "spam_ring"}
    assert decision.staff_excluded == {b: "holds a staff role"}
    assert b not in decision.targets
    assert decision.strongest == gw.TIMEOUT
    assert decision.acted_on == [a]


def test_an_unchecked_target_is_never_acted_on():
    decision = decide([RuleHit("x", "y", "A", Sanction(gw.BAN))], refusals={})
    assert decision.targets == {}
    assert "A" in decision.staff_excluded


def test_a_deterministic_reason_of_equal_strength_is_not_model_only():
    hits = [
        RuleHit(
            "scam_gate", "scam", "A", Sanction(gw.TIMEOUT, DAY), model_justified=True
        ),
        RuleHit("spam_engine", "scam link", "A", Sanction(gw.TIMEOUT, DAY)),
    ]
    assert decide(hits, refusals={"A": None}).targets["A"].model_justified is False


@pytest.mark.parametrize(
    ("sanction", "outcome", "resolution"),
    [
        (Sanction(gw.BAN), "violation", "upgraded"),
        (Sanction(gw.TIMEOUT, DAY), "violation", "upgraded"),
        (None, "clean", "released"),
        (None, "unknown", "expired"),
        # A verdict landed: the hold is the incident's to resolve (#333).
        (Sanction(gw.WARN), "violation", "decided"),
        (None, "violation", "decided"),
    ],
)
def test_provisional_resolution(sanction, outcome, resolution):
    hits = [RuleHit("scam_gate", "s", "A", sanction)] if sanction else []
    decision = decide(
        hits,
        refusals={"A": None},
        provisional=Provisional("A", 300, ("scam link",)),
        scam_outcome=outcome,
    )
    assert decision.provisional.resolution == resolution


def test_no_provisional_for_a_protected_author():
    decision = decide(
        [],
        refusals={"A": "holds a staff role"},
        provisional=Provisional("A", 300, ("x",)),
    )
    assert decision.provisional is None


def test_settle_bounds():
    assert settle("x", True, 0.7).outcome == ANSWERED
    assert settle("x", True, 0.69).outcome == "low_confidence"
    assert settle("x", None, 0.9).outcome == "invalid_output"
    assert settle("x", False, None).outcome == "low_confidence"
    assert not settle(ABUSE, True, 0.2).yes


@pytest.mark.parametrize(
    "text",
    [
        "@everyone logger.info(msg) is broken",
        "@here self.store.get(key) returns None",
        "@everyone check github.com",
        "@here foo.bar(1)",
    ],
)
def test_a_mass_mention_next_to_code_or_a_bare_domain_is_not_high_signal(text):
    """#310 item 7: a bare domain or a dotted name is not a link for the
    mention+link check, so a staff-style @everyone with code is not held."""
    message = say(REGULAR, text, NOW)
    assert "mass mention with a link" not in rules.high_signal_reasons(
        message, metrics=_metrics()
    )


@pytest.mark.parametrize(
    "text",
    [
        "@everyone join discord.gg/x",
        "@here https://scam.ru/claim",
        "@everyone www.x.io",
    ],
)
def test_a_mass_mention_with_a_scheme_link_or_invite_is_high_signal(text):
    message = say(REGULAR, text, NOW)
    assert "mass mention with a link" in rules.high_signal_reasons(
        message, metrics=_metrics()
    )


@pytest.mark.parametrize(
    "text",
    [
        "logger.info(msg) is broken",
        "call self.store.get(key)",
        "`self.store`",
        "foo.bar(1)",
        "the app.run() call",
    ],
)
def test_code_snippets_do_not_open_the_scam_gate(text):
    assert not rules.scam_gate_content(say(REGULAR, text, NOW))


@pytest.mark.parametrize(
    "text",
    ["discord.gg/x", "claim it scam.ru/claim", "go to scam.ru", "github.com is up"],
)
def test_a_known_tld_before_a_slash_space_or_the_end_opens_the_scam_gate(text):
    assert rules.scam_gate_content(say(REGULAR, text, NOW))


# -- the re-review of a326953a (#310 items 5 and 6) ----------------------------


@pytest.mark.parametrize("text", ["a@everyone.com", "mail me@here.com", "@hereby"])
def test_an_email_or_a_longer_word_is_not_a_mass_mention(text):
    """Re-review item 5: these were removed and left the author high risk."""
    assert rules.mass_mention_hits(say(REGULAR, text, NOW)) == []


@pytest.mark.parametrize("text", ["hey @everyone", "@here.", "(@everyone)"])
def test_a_mass_mention_as_a_word_still_counts(text):
    assert rules.mass_mention_hits(say(REGULAR, text, NOW)) != []


def test_a_mass_mention_in_code_with_a_docs_link_is_not_high_signal():
    """Re-review item 6: the mention+link check honours the code exemption."""
    in_code = say(
        REGULAR, "`@everyone` is escaped, see https://docs.python.org/3/", NOW
    )
    assert "mass mention with a link" not in rules.high_signal_reasons(
        in_code, metrics=_metrics()
    )
    plain = say(REGULAR, "@everyone see https://docs.python.org/3/", NOW)
    assert "mass mention with a link" in rules.high_signal_reasons(
        plain, metrics=_metrics()
    )


def test_an_action_after_the_message_is_no_earlier_action():
    """Review item 2: a warning recorded after the message (its own early
    mass-mention warning) is not an earlier one: neither a repeat nor a risk."""
    history = AuthorHistory(
        is_first_message=False,
        days_since_last_message=0,
        actions=(PastAction(gw.WARN, NOW + timedelta(seconds=1)),),
    )
    assert rules.actions_within(history, rules.RECENT_ACTION_SECONDS, NOW) == []
    assert rules.recent_moderation(history, NOW) == []


# -- #478: get-rich and off-platform-contact lures open the scam gate ------------


@pytest.mark.parametrize(
    "text",
    [
        "I'll help the first 10 people… earn $50k… pay me 10%… DM me… on "
        "TELEGRAM @Jeffmarcus33",
        "message me on whatsapp for details",
        "add me on signal",
        "earn $500 a day from home",
        "I made $5,000 this week, dm me",
        "invest with us and get double returns",
        "guaranteed profits, 20% of the profit goes to me",
        "Telegram @Jeffmarcus33",
        "my telegram is @jeffmarcus33",
        "TG: @jeffmarcus33",
        "Whatsapp +1 555 123 4567",
        "reach out to me on Telegram",
        "write to me on telegram",
        "send me a message on whatsapp",
        "I made $30,000 last month, contact her on WhatsApp +1 555 123 4567",
        "earn 100k within a week, send me a friend request. Telegram @Jeffmarcus33",
        "my AI trading bot makes $500 daily, contact me on telegram @jeffmarcus33",
        "my AI trading bot makes $500 daily, telegram @jeffmarcus33",
        "free signals from my bot, 90% win rate, telegram @jeffmarcus33",
        "dm me on telegram @cryptotradingbot",
        "Telegram @cryptotradingbot earn $500 daily",
        "telegram @tradingbot_support, guaranteed profits",
        "my bot made me $5,000 this week, message me on whatsapp",
        "bot pays 20% daily returns, telegram: @jeffmarcus33",
        "add me on telegram, my bot trades forex for you",
        "chatbot earns passive income, telegram +1 555 123 4567",
        "telegram - @jeffmarcus33",
        "Telegram \u279c @jeffmarcus33",
        "Telegram(@jeffmarcus33)",
        "Telegram: '@Jeffmarcus33'",
        "MEV bot, Telegram @mevmaster",
        "USDT bot, telegram @abcd",
        "Telegram @CryptoKing bot",
        "Telegram \U0001f449 @abcd",
        "Telegram | @abcd",
        "Telegram >> @abcd",
        "Telegram = @abcd",
        "telegram, @abcd",
        "telegram. @abcd",
    ],
)
def test_lures_open_the_scam_gate(text):
    assert rules.scam_gate_content(say(REGULAR, text, NOW))


@pytest.mark.parametrize(
    "text",
    [
        "dm me if you need help with that",
        "how do I handle a signal in asyncio?",
        "the signal handler runs on SIGINT",
        "what is the profit margin of this function?",
        "I invest a lot of time in learning rust",
        "it costs $5k per year hm",
        "I earn this per day lol",
        "use @property here, I charge $5k for a review",
        "decorate it with @staticmethod, the bug bounty is $5,000",
        "<@123456789> dm me the log",
        "<@123> $150k",
        "<@alice1> $150k",
        "@alice thanks, I paid $5k for it",
        "@pytest.fixture works on a profit-and-loss report, $5k",
        "ask Telegram @BotFather for a token",
        "how do I make the whatsapp @mention work",
        "go to telegram, @BotFather",
        "my whatsapp +1 doesn't work",
        "my whatsapp +1 test number is not receiving webhooks",
        "send_message('telegram', '@durov')",
        "how do I get $1 to expand inside single quotes",
        "in JS replace() how do I get $1",
        "make $2 optional",
        "get $PATH",
        "get $_POST",
        "make $(MAKEFLAGS)",
        "receive 50k requests",
        "how to signal the main thread",
        "connect to signal post_save",
        "on signal SIGTERM",
        "returns daily stats as JSON",
        "compute daily returns with pandas",
        "compute daily profits per store in SQL",
        "make a telegram bot with python-telegram-bot",
        "telegram: 12345",
        "my script made $5 in test data",
        "ping me on discord when it deploys",
        "git@github.com:me/repo.git",
    ],
)
def test_ordinary_programming_talk_is_not_a_lure(text):
    assert not rules.scam_gate_content(say(REGULAR, text, NOW))


def test_the_lure_check_stays_fast_on_a_long_message():
    """A scammer can pad a message to the length limit: the gate must not
    slow down with the text (no per-match rescans)."""
    import time

    text = "telegram @abcd bot " * 210  # ~4000 chars
    message = say(REGULAR, text, NOW)
    best = min(
        (lambda t0: (rules.scam_gate_content(message), time.perf_counter() - t0)[1])(
            time.perf_counter()
        )
        for _ in range(5)
    )
    assert best < 0.01


# -- asking members to DM the author (#540) -----------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Dm me if interested",
        "my DMs are open",
        "PM me",
        "hit me up in dms",
        "message me for details",
        "I got a scam DM",  # the gate is wide; the model decides
        "how do I send a DM with hikari",
    ],
)
def test_the_dm_gate_passes_anything_that_mentions_taking_it_to_dms(text):
    assert rules.dm_request_gate(say(REGULAR, text, NOW))


@pytest.mark.parametrize("text", ["see you at 5 pm", "5pm works", "hello world"])
def test_the_dm_gate_ignores_other_talk(text):
    assert not rules.dm_request_gate(say(REGULAR, text, NOW))


def test_the_dm_gate_ignores_webhooks_and_bots():
    from dataclasses import replace as _replace

    post = say(REGULAR, "dm me", NOW)
    assert rules.dm_request_gate(post)
    assert not rules.dm_request_gate(_replace(post, is_webhook=True))


def test_a_confident_yes_removes_the_post_and_warns():
    post = say(REGULAR, "Dm me if interested", NOW)
    hits, lines = rules.DmRequestReview(post).resolve(
        verdicts(**{DM_REQUEST: (True, 0.95)})
    )
    assert lines == []
    (hit,) = hits
    assert hit.rule == rules.DM_REQUEST
    assert hit.sanction == Sanction(gw.WARN)  # nothing stronger
    assert hit.cleanup == (Cleanup(post.channel_id, post.message_id),)
    assert hit.notice == rules.NOTICE_DM_REQUEST
    assert hit.model_justified


def test_with_the_warning_off_the_post_is_only_removed():
    post = say(REGULAR, "Dm me if interested", NOW)
    (hit,), _ = rules.DmRequestReview(post, warn=False).resolve(
        verdicts(**{DM_REQUEST: (True, 0.95)})
    )
    assert hit.sanction is None and hit.notice is None
    assert hit.cleanup


def test_a_no_does_nothing_and_an_unsure_answer_is_reported():
    post = say(REGULAR, "I got a scam DM", NOW)
    review = rules.DmRequestReview(post)
    assert review.resolve(verdicts(**{DM_REQUEST: (False, 0.95)})) == ([], [])
    hits, lines = review.resolve(verdicts(**{DM_REQUEST: (True, 0.4)}))
    assert hits == []
    assert len(lines) == 1 and "unknown" in lines[0]
