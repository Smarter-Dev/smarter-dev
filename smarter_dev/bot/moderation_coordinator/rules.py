"""Pure moderation rules: what fired, on whom, and what it would take.

Every function here takes facts and settings and returns
:class:`~.model.RuleHit` values (or a *pending* rule that needs classifier
labels first). None acts, reports, reads the database or calls a model, so
each can be replayed and tested on plain data.

The rules are the legacy actors' decisions, lifted rather than rewritten:

* **spam engine**: its six metrics and its warn/mute/delete decision are the
  engine's own pure functions (``smarter_dev.bot.spam_engine``);
* **attachment filter**: its tiers (``classify_attachments``);
* **spam ring**: its prefilter, new-member and join-proximity tests and its
  candidate selection (``smarter_dev.bot.spam_ring``), with the deployed
  policy: new for ``spam_ring_new_member_days`` (2), joined within 24 h of the
  ad's author, staff and bots never, a 60 min / 100 message lookback, a yes
  counted at confidence 0.7, follow-ups for ``spam_ring_followup_minutes``;
* **scam gate**: ``scam-banner.monty``'s gates, account-age rule, repeat rule
  and copy cleanup;
* **edit-ping**: ``edit-ping-catch``'s check of an edit's current text;
* **bump channel**: ``disboard-bump-tracker``'s "anything else posted here is
  removed", for members. Disboard's own messages, the reminders and the crown
  stay with the handler: that is upkeep, not moderation.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from datetime import timedelta

from smarter_dev.bot.attachment_filter import classify_attachments
from smarter_dev.bot.moderation_coordinator.model import ABUSE
from smarter_dev.bot.moderation_coordinator.model import BAD_FAITH
from smarter_dev.bot.moderation_coordinator.model import DM_REQUEST as DM_REQUEST_LABEL
from smarter_dev.bot.moderation_coordinator.model import EVENT_PROMOTION
from smarter_dev.bot.moderation_coordinator.model import NOTICE_ATTACHMENT_BLOCKED
from smarter_dev.bot.moderation_coordinator.model import NOTICE_ATTACHMENT_WARNED
from smarter_dev.bot.moderation_coordinator.model import NOTICE_COPY
from smarter_dev.bot.moderation_coordinator.model import NOTICE_DM_REQUEST
from smarter_dev.bot.moderation_coordinator.model import NOTICE_EDIT_PING
from smarter_dev.bot.moderation_coordinator.model import NOTICE_MASS_MENTION
from smarter_dev.bot.moderation_coordinator.model import NOTICE_SCAM_REMOVED
from smarter_dev.bot.moderation_coordinator.model import NOTICE_SECURE_ACCOUNT
from smarter_dev.bot.moderation_coordinator.model import NOTICE_SPAM_WARNING
from smarter_dev.bot.moderation_coordinator.model import PROMOTIONAL_SPAM
from smarter_dev.bot.moderation_coordinator.model import REFUSED
from smarter_dev.bot.moderation_coordinator.model import SCAM
from smarter_dev.bot.moderation_coordinator.model import AuthorHistory
from smarter_dev.bot.moderation_coordinator.model import Cleanup
from smarter_dev.bot.moderation_coordinator.model import LabelVerdict
from smarter_dev.bot.moderation_coordinator.model import MessageFacts
from smarter_dev.bot.moderation_coordinator.model import RecentPost
from smarter_dev.bot.moderation_coordinator.model import RuleHit
from smarter_dev.bot.moderation_coordinator.model import Sanction
from smarter_dev.bot.moderation_coordinator.model import Verdicts
from smarter_dev.bot.moderation_coordinator.model import participant_label
from smarter_dev.bot.moderation_coordinator.model import percent
from smarter_dev.bot.moderation_coordinator.ownership import ATTACHMENT_FILTER
from smarter_dev.bot.moderation_coordinator.ownership import BUMP_CHANNEL
from smarter_dev.bot.moderation_coordinator.ownership import DM_REQUEST
from smarter_dev.bot.moderation_coordinator.ownership import EDIT_PING
from smarter_dev.bot.moderation_coordinator.ownership import MASS_MENTION
from smarter_dev.bot.moderation_coordinator.ownership import SCAM_GATE
from smarter_dev.bot.moderation_coordinator.ownership import SPAM_ENGINE
from smarter_dev.bot.moderation_coordinator.ownership import SPAM_RING
from smarter_dev.bot.moderation_coordinator.policy import AttachmentPolicy
from smarter_dev.bot.moderation_coordinator.similarity import similar
from smarter_dev.bot.spam_engine import SPAM_ACTION_MUTE
from smarter_dev.bot.spam_engine import SPAM_ACTION_NONE
from smarter_dev.bot.spam_engine import SPAM_ACTION_WARN
from smarter_dev.bot.spam_engine import SpamDecision
from smarter_dev.bot.spam_engine import SpamMetrics
from smarter_dev.bot.spam_ring import JOIN_PROXIMITY
from smarter_dev.bot.spam_ring import AuthorFacts
from smarter_dev.bot.spam_ring import TranscriptMessage
from smarter_dev.bot.spam_ring import is_new_member
from smarter_dev.bot.spam_ring import joined_near_participant
from smarter_dev.bot.spam_ring import passes_prefilter
from smarter_dev.bot.spam_ring import select_candidates
from smarter_dev.shared import moderation_policy as mp
from smarter_dev.web.moderation_gateway import types as gw

DAY = 86400

# ---------------------------------------------------------------------------
# Spam engine
# ---------------------------------------------------------------------------


def spam_engine_hits(
    facts: MessageFacts,
    decision: SpamDecision,
    *,
    mute_duration_seconds: int,
) -> list[RuleHit]:
    """The engine's decision about one message as rule hits.

    Mute → a timeout of the configured length; warn → a warn (its notice is
    the "Please stop …" message); the delete, when the message in hand carries
    the ping, the scam link or the nitro bait, is cleanup. A warn that comes
    with a delete is still a warn.
    """
    if decision.action == SPAM_ACTION_NONE:
        return []
    reason = ", ".join(decision.reasons)
    cleanup = (
        (Cleanup(facts.channel_id, facts.message_id),)
        if decision.should_delete_message
        else ()
    )
    if decision.action == SPAM_ACTION_MUTE:
        sanction = Sanction(gw.TIMEOUT, duration_seconds=mute_duration_seconds)
        notice = None
    else:
        sanction = Sanction(gw.WARN)
        notice = NOTICE_SPAM_WARNING
    return [
        RuleHit(
            rule=SPAM_ENGINE,
            reason=reason,
            target_user_id=facts.author_id,
            target_name=facts.author_name,
            sanction=sanction,
            cleanup=cleanup,
            notice=notice,
        )
    ]


SPAM_ACTIONS = (SPAM_ACTION_NONE, SPAM_ACTION_WARN, SPAM_ACTION_MUTE)


# ---------------------------------------------------------------------------
# Attachment filter
# ---------------------------------------------------------------------------


_FILE_TYPE = re.compile(r"\.[a-z0-9]{1,10}")


def _shown_type(extension: str) -> str:
    """The file type for a row's reasons. Whatever follows a name's last dot
    can be anything the member wrote (``x.call me at 555-0100``), so only an
    extension-shaped one is kept."""
    if extension == "(no extension)" or _FILE_TYPE.fullmatch(extension):
        return extension
    return "(unusual extension)"


def attachment_hits(facts: MessageFacts, policy: AttachmentPolicy) -> list[RuleHit]:
    """Blocked files: the message is removed and the author told; warn-tier
    files: the author is told. Neither is a sanction."""
    if not facts.attachments or facts.is_edit:
        return []
    warned, blocked = classify_attachments(
        [item.filename for item in facts.attachments],
        ignored_extensions=policy.ignored_extensions,
        warn_extensions=policy.warn_extensions,
    )
    if blocked:
        return [
            RuleHit(
                rule=ATTACHMENT_FILTER,
                # The file type, not its name: a name is member content.
                reason=f"blocked attachment type {_shown_type(blocked[0]['extension'])}",
                target_user_id=facts.author_id,
                target_name=facts.author_name,
                cleanup=(Cleanup(facts.channel_id, facts.message_id),),
                notice=NOTICE_ATTACHMENT_BLOCKED,
            )
        ]
    if warned:
        return [
            RuleHit(
                rule=ATTACHMENT_FILTER,
                reason=f"cautioned attachment type {_shown_type(warned[0]['extension'])}",
                target_user_id=facts.author_id,
                target_name=facts.author_name,
                notice=NOTICE_ATTACHMENT_WARNED,
            )
        ]
    return []


# ---------------------------------------------------------------------------
# Edit-ping and the bump channel
# ---------------------------------------------------------------------------


def edit_ping_hits(facts: MessageFacts) -> list[RuleHit]:
    """An edit whose current text carries ``@everyone``/``@here``: removed.

    The mention as :func:`pings_everyone` reads it: a word outside code, not
    an email address (``me@here.com``) or a longer word (``@hereby``). Only
    edits: a new message with a mass mention is the spam engine's.
    """
    if not facts.is_edit or not pings_everyone(facts.content):
        return []
    return [
        RuleHit(
            rule=EDIT_PING,
            reason="edited a server-wide mention into a posted message",
            target_user_id=facts.author_id,
            target_name=facts.author_name,
            cleanup=(Cleanup(facts.channel_id, facts.message_id),),
            notice=NOTICE_EDIT_PING,
        )
    ]


#: The reason a mass-mention removal carries. The author's history finds the
#: removal again by it (``moderation_actions.reason``), so keep it stable.
MASS_MENTION_REASON = "server-wide mention from a member"
#: The warning's reason (Zech, Oct 24): what the member is told by DM and
#: what mod history shows.
MASS_MENTION_WARNING = (
    "@everyone and @here pings aren't allowed in this server, "
    "so your message was removed."
)
#: Inline code and code blocks: a mention written there is not a ping.
_CODE = re.compile(r"```.*?(?:```|$)|`[^`\n]*`", re.DOTALL)
#: ``@everyone``/``@here`` as a word: not in an email address
#: (``me@here.com``) and not the start of a longer word (``@hereby``).
_MASS_MENTION = re.compile(r"(?<![\w@])@(?:everyone|here)(?!\w)")


def pings_everyone(content: str) -> bool:
    """Whether ``content`` carries ``@everyone``/``@here`` outside code."""
    return _MASS_MENTION.search(_CODE.sub(" ", content)) is not None


def mass_mention_hits(facts: MessageFacts, *, warn: bool = True) -> list[RuleHit]:
    """Zech, Oct 23 22:36: ``@everyone`` and ``@here`` are not for members.

    A message or an edit whose text carries either, outside inline code and
    code blocks, is removed, whether or not Discord pinged anyone (members
    without the permission can still type it, the usual scam pattern). Staff
    are exempt by the shared staff rule.

    Zech, Oct 24: and the member is warned (:data:`MASS_MENTION_WARNING`),
    on mod history and by DM, once per incident (copies of one post share
    it). Nothing stronger: a hold or a timeout comes from the other rules (a
    link, nitro bait) when they fire. Like any warning, it leaves the author
    high risk for a day (:data:`RISK_SECONDS`).

    ``warn=False`` (the policy's ``mass_mention.warn`` off): removed only.
    """
    if facts.is_webhook or facts.author_is_bot:
        return []
    if not pings_everyone(facts.content):
        return []
    return [
        RuleHit(
            rule=MASS_MENTION,
            reason=MASS_MENTION_REASON,
            target_user_id=facts.author_id,
            target_name=facts.author_name,
            sanction=Sanction(gw.WARN) if warn else None,
            cleanup=(Cleanup(facts.channel_id, facts.message_id),),
            notice=NOTICE_MASS_MENTION if warn else None,
        )
    ]


def bump_channel_hits(
    facts: MessageFacts, bump_channel_ids: frozenset[str]
) -> list[RuleHit]:
    """A member's message in the Disboard bump channel: removed, nothing more."""
    if facts.is_edit or facts.channel_id not in bump_channel_ids:
        return []
    return [
        RuleHit(
            rule=BUMP_CHANNEL,
            reason="chatter in the bump channel",
            target_user_id=facts.author_id,
            target_name=facts.author_name,
            cleanup=(Cleanup(facts.channel_id, facts.message_id),),
        )
    ]


# ---------------------------------------------------------------------------
# High signal
# ---------------------------------------------------------------------------

#: A link with a scheme (or ``www.``), or a bare Discord invite
#: (``discord.gg/x``, ``discord.com/invite/x``): what a mass mention needs
#: next to it to be high signal. Nothing a code snippet writes matches.
_SCHEME_OR_INVITE = (
    r"(?:https?://|www\.)\S+"
    r"|(?<![\w@.-])(?:discord(?:app)?\.(?:gg|com/invite)|dsc\.gg)/\S+"
)
_MENTION_LINK = re.compile(_SCHEME_OR_INVITE, re.IGNORECASE)
#: scam-banner's link test, widened to links written without a scheme (#301:
#: ferryloy's bare invites passed scam-banner as plain text): the above, or a
#: bare host on a commonly abused TLD followed by ``/``, whitespace or the end.
#: A host right after ``@`` or a word character (an email address) is not a
#: link, and neither is code: ``logger.info(``, ``self.store.get``, ``node.js``.
_SCAM_GATE_LINK = re.compile(
    _SCHEME_OR_INVITE + r"|(?<![\w@.-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"(?:com|net|org|gg|io|xyz|ru|ly|me|app|gift|link|click|shop|site|online|top"
    r"|live|co|cc|tk|ml|ga|cf|gq|pw|info|biz|store|fun|win|vip)(?=/|\s|$)",
    re.IGNORECASE,
)
_RISKY_WORDS = re.compile(
    r"\b(?:crypto|bitcoin|ethereum|eth|wallet|seed phrase|airdrop|giveaway|nitro|claim"
    r"|fag(?:got)?|nigg(?:er|a)|kike|spic|chink|tranny)\b",
    re.IGNORECASE,
)
#: Get-rich-quick and off-platform-contact lures that need no link (#478:
#: "I'll help the first 10 people earn $50k... pay me 10%... DM me on
#: TELEGRAM @x" passed no gate). The model still judges each message; this
#: only decides what is shown to it, so every part is a phrase or a
#: combination, never a common programming word ("profit", "invest",
#: "signal", "telegram", "dm me", "$" alone are not lures).
#:
#: A large dollar figure: ``$50k``, ``$5,000``, ``$ 2000``.
_MONEY_FIGURE = r"\$\s?\d[\d.]*\s?k\b|\$\s?\d{1,3}(?:,\d{3})+|\$\s?\d{4,}"
#: Asking for the DM.
_DM_ME = r"\b(?:dm|pm|message|text|inbox|contact)\s+me\b"
#: Off-platform contact: a contact verb with "me on telegram/whatsapp/signal",
#: "on telegram @x", a ``t.me/``/``wa.me/`` link, or the app followed by a
#: handle or full phone number ("telegram: @x", "Telegram \U0001f449 @x"). The app
#: named alone is a library question ("python-telegram-bot"), and "signal"
#: alone is code (SIGTERM, "signal the thread"). Handles @BotFather and
#: @mention(s) are not contacts. Bot-dev talk is not skipped: a false match
#: only costs a staff check, and any skip list is a bypass for scammers.
_HANDLE_OK = r"@(?!(?:botfather|mentions?)\b)[A-Za-z]\w{3,}"
_OFF_PLATFORM = (
    r"\b(?:dm|pm|message|text|contact|add|reach|ping|hit|write)\s+(?:(?:out\s+)?to\s+)?"
    r"(?:me|him|her|us)\s+(?:up\s+)?(?:on|via|at)\s+(?:telegram|whatsapp|signal)\b"
    r"|\bsend\s+(?:me|us)\s+a\s+(?:message|dm)\s+(?:on|via)\s+(?:telegram|whatsapp|signal)\b"
    r"|\b(?:on|via)\s+(?:telegram|whatsapp|signal)\s+"
    + _HANDLE_OK
    + r"|\bt\.me/|\bwa\.me/"
    r"|\b(?:telegram|whatsapp|tg)\b"
    r"(?:(?:[ \t]*(?:[:\-\u2013\u2014\u279c\u2192(|=,.\U0001f449]|>>))+[ \t]*['\"]?|[ \t]+)"
    r"(?:is\s+)?"
    r"(?:" + _HANDLE_OK + r"|\+\d[\d\s()-]{6,}\d)"
)
#: A payout pitch: "earn $500", "pay me 10%", "20% of the profit", guaranteed
#: or daily profits, "invest with us ... returns". Each needs a dollar sign
#: and digit, a percentage, or a phrase code talk does not use.
_PAYOUT = (
    r"\b(?:earn|make|receive|get)\s+(?:up\s+to\s+)?\$\s?\d{2,}"
    r"|\b(?:earn|make|receive|get)\s+(?:up\s+to\s+)?\d[\d,.]*\s?k?\s?"
    r"(?:usd|dollars|bucks)\b"
    r"|\bearn(?:ing)?\b[^.\n]{0,25}\$\s?\d[^.\n]{0,25}\bper\s+(?:day|week|month|hour)\b"
    r"|\bpay\s+me\s+\d+\s?%"
    r"|\b\d+\s?%\s+of\s+(?:the\s+|your\s+)?(?:profits?|earnings)\b"
    r"|\bguaranteed\s+(?:profits?|returns?)\b|\b(?:profits?|returns?)\s+guaranteed\b"
    r"|\b(?:daily|weekly)\s+profits\b[^.\n]{0,30}\b(?:guaranteed|from\s+me|with\s+me|for\s+you)\b"
    r"|\binvest\s+(?:with|in)\s+(?:me|us)\b[^.\n]{0,40}\b(?:returns?|profits?)\b"
    r"|\b(?:double|triple|10x)\s+your\s+(?:money|investment|crypto|bitcoin)\b"
)
_LURE_MONEY = re.compile(_MONEY_FIGURE, re.IGNORECASE)
_LURE_DM_ME = re.compile(_DM_ME, re.IGNORECASE)
_LURE_OFF_PLATFORM = re.compile(_OFF_PLATFORM, re.IGNORECASE)


_LURE_PAYOUT = re.compile(_PAYOUT, re.IGNORECASE)
#: A username-shaped handle: not a Discord mention (``<@123>``), a decorator
#: (``@property``, or any ``@name`` opening a line) or an email.
_HANDLE = re.compile(r"(?<![\w@.<!/])@([A-Za-z][\w.]{3,31})\b")
_DECORATORS = frozenset(
    {
        "property",
        "staticmethod",
        "classmethod",
        "dataclass",
        "override",
        "abstractmethod",
    }
)


def _has_handle(content: str) -> bool:
    for match in _HANDLE.finditer(content):
        start = match.start()
        if start == 0 or content[start - 1] == "\n":
            continue
        if match.group(1).lower() in _DECORATORS:
            continue
        return True
    return False


def scam_lure(content: str) -> bool:
    """A get-rich-quick or off-platform-contact lure (see the block above):
    an off-platform contact phrase or a payout pitch alone, or a dollar
    figure beside a DM request or a handle. "dm me" alone is no scam signal
    (asking for DMs is its own rule, :func:`dm_request_gate`), and a dollar
    figure alone is a price."""
    if _LURE_OFF_PLATFORM.search(content) or _LURE_PAYOUT.search(content):
        return True
    return bool(
        _LURE_MONEY.search(content)
        and (_LURE_DM_ME.search(content) or _has_handle(content))
    )


# ---------------------------------------------------------------------------
# DM requests (#540)
# ---------------------------------------------------------------------------

#: The reason a DM-request removal carries (mod history, the report). Stable:
#: the author's history finds the removal again by it.
DM_REQUEST_REASON = "asked members to DM the author"
#: The warning's text, as the member is told by DM and mod history shows it.
DM_REQUEST_WARNING = (
    "Your message was deleted because asking members to DM you breaks the server rules."
)
#: What decides which messages are shown to the model at all: any way of
#: saying "DM/PM me", "my DMs are open", "hit me up", "message me", "reach out
#: to me", "slide into my DMs". It is wide on purpose and cheap: the model
#: makes the call (``dm_request``), so a talk about DMs ("I got a scam DM",
#: "the DM API") costs a request, not a deletion. ``pm`` after a digit is a
#: time of day ("5 pm"), not a message.
_DM_REQUEST_GATE = re.compile(
    _DM_ME + r"|(?<!\d)(?<!\d\s)\b(?:dms?|pms?)\b"
    r"|\b(?:direct|private)\s+messages?\b"
    r"|\bhit\s+me\s+up\b|\bhmu\b"
    r"|\b(?:reach|get\s+in\s+touch|get\s+at)\s+(?:out\s+)?(?:to\s+|with\s+)?me\b"
    r"|\b(?:send|shoot|drop)\s+me\s+a\s+(?:message|msg|dm|pm|line|text)\b"
    r"|\bslide\s+(?:in|into)\b",
    re.IGNORECASE,
)


def dm_request_gate(facts: MessageFacts) -> bool:
    """Whether the message's text is worth asking the model about. Nothing is
    decided here: a text that passes is only shown to the classifier."""
    if facts.is_webhook or facts.author_is_bot:
        return False
    return _DM_REQUEST_GATE.search(facts.content) is not None


def dm_context(facts: MessageFacts) -> tuple[str, ...]:
    """What the DM-request question is shown beside the message (#540): the
    message it replies to and where it was posted. Presented, not judged: the
    model decides whether the DM is solicited. The replied-to text is another
    member's: on one line, so it cannot pass for a context line of its own."""
    return (
        (
            "a reply to " + " ".join(facts.reply_to.split())
            if facts.reply_to
            else "not a reply"
        ),
        "posted in a thread" if facts.in_thread else "posted in a channel",
    )


@dataclass(frozen=True, slots=True)
class DmRequestReview:
    """A message the text gate passed, to be answered by the ``dm_request``
    label: is it an unsolicited or unwanted request to take things to DMs?

    Only a confident yes does anything: the message is removed and, with
    ``warn``, the member is warned (:data:`DM_REQUEST_WARNING`) on mod history
    and by DM, once per incident. Nothing stronger: no timeout, no ban. An
    unsure, unknown or refused answer proposes nothing (a refusal here is the
    classifier declining, not a hold: the scam gate's own check holds).
    """

    facts: MessageFacts
    warn: bool = True

    labels: frozenset[str] = frozenset({DM_REQUEST_LABEL})

    def resolve(self, verdicts: Verdicts) -> tuple[list[RuleHit], list[str]]:
        """The hits and the report's lines."""
        verdict = verdicts[DM_REQUEST_LABEL]
        facts = self.facts
        if not verdict.yes:
            if verdict.no:
                return [], []
            return [], [
                f"DM-request check on <@{facts.author_id}> came back unknown "
                f"({verdict.describe()}); nothing done."
            ]
        return [
            RuleHit(
                rule=DM_REQUEST,
                reason=DM_REQUEST_REASON,
                target_user_id=facts.author_id,
                target_name=facts.author_name,
                sanction=Sanction(gw.WARN) if self.warn else None,
                cleanup=(Cleanup(facts.channel_id, facts.message_id),),
                notice=NOTICE_DM_REQUEST if self.warn else None,
                model_justified=True,
            )
        ], []


HIGH_SIGNAL_SCAM_LINK = "scam link"
HIGH_SIGNAL_NITRO_SCAM = "mass mention with nitro bait"
HIGH_SIGNAL_MENTION_LINK = "mass mention with a link"
HIGH_SIGNAL_BURST = "same post in several channels within 10 s"
HIGH_SIGNAL_IMAGES = "four or more images"
#: The policy's name for each high-signal reason (``provisional.signals``).
SIGNAL_OF = {
    HIGH_SIGNAL_SCAM_LINK: mp.SIGNAL_SCAM_LINK,
    HIGH_SIGNAL_NITRO_SCAM: mp.SIGNAL_NITRO_BAIT,
    HIGH_SIGNAL_MENTION_LINK: mp.SIGNAL_MENTION_LINK,
    HIGH_SIGNAL_BURST: mp.SIGNAL_BURST,
    HIGH_SIGNAL_IMAGES: mp.SIGNAL_IMAGES_HIGH_RISK,
}


def holding_signals(reasons: Sequence[str], signals: Sequence[str]) -> tuple[str, ...]:
    """The high-signal reasons the policy holds a member for."""
    wanted = set(signals)
    return tuple(reason for reason in reasons if SIGNAL_OF.get(reason) in wanted)


def high_signal_reasons(
    facts: MessageFacts,
    *,
    metrics: SpamMetrics | None,
    suspect: Sequence[str] = (),
) -> tuple[str, ...]:
    """Why this message is a high-signal scam event, if it is.

    The exact set (Zech's decision: these get an immediate, provisional
    timeout while they are judged):

    1. the spam engine's scam-link metric (a configured domain or a
       ``d*.gift`` lookalike) fired on this message;
    2. its nitro-scam metric fired: a mass mention and a nitro keyword within
       the mass-mention window;
    3. this one message carries ``@everyone``/``@here`` outside code and a
       link with a scheme or a bare invite (not a bare domain:
       ``logger.info`` is code);
    4. scam-banner's "suspect": four or more images, or the same post in
       another channel within 10 s (``suspect`` holds those reasons).

    1–3 need the spam engine on (``metrics``), 4 the scam gate.
    """
    reasons: list[str] = []
    if metrics is not None:
        if metrics.scam_link:
            reasons.append(HIGH_SIGNAL_SCAM_LINK)
        if metrics.nitro_scam:
            reasons.append(HIGH_SIGNAL_NITRO_SCAM)
        if pings_everyone(facts.content) and _MENTION_LINK.search(facts.content):
            reasons.append(HIGH_SIGNAL_MENTION_LINK)
    reasons.extend(suspect)
    return tuple(dict.fromkeys(reasons))


# ---------------------------------------------------------------------------
# Scam gate (scam-banner.monty)
# ---------------------------------------------------------------------------

#: A repeat inside this window turns a warn into a 24 h timeout.
RECENT_ACTION_SECONDS = 30 * DAY
#: Repeat hold, and the timeout a confirmed repeat scam gets.
REPEAT_TIMEOUT_SECONDS = DAY
#: The timeout a confirmed high-signal scam from an established account
#: gets when it is no repeat (Zech, Oct 25, #376: a hacked account's one
#: burst).
HIGH_SIGNAL_TIMEOUT_SECONDS = 3600
#: Burst: a same-looking post in another channel within this long.
BURST_SECONDS = 10.0
#: Under this account age a confirmed scam is a ban.
BAN_ACCOUNT_AGE = timedelta(days=7)
#: How far back the history scam-banner reads reaches (its 3650 days).
HISTORY_SECONDS = 3650 * DAY
SANCTION_ACTIONS = ("warn", "timeout", "kick", "ban")
#: Zech, Oct 24: how long an earlier action leaves its author high risk, by
#: its type. A warning (a moderator's, or the mass-mention one) for a day;
#: anything bigger for 30 days (a ban counts after an unban too). A review
#: hold is no action at all: the history reader leaves holds and their
#: releases out (:func:`~.shadow.BotReads.author_history`).
RISK_SECONDS = {
    "warn": DAY,
    "timeout": 30 * DAY,
    "kick": 30 * DAY,
    "ban": 30 * DAY,
}
RECENTLY_MODERATED = (
    "moderated recently (a warning: 24 h; a timeout, kick or ban: 30 days)"
)


@dataclass(frozen=True, slots=True)
class RiskRules:
    """Who counts as high risk (the policy's ``risk``; these defaults are
    Zech's, Oct 24)."""

    windows: Mapping[str, int] = field(default_factory=lambda: dict(RISK_SECONDS))
    #: Joined less than this long ago; 0 is off.
    joined_within_seconds: int = DAY
    first_message: bool = True
    #: This many days without a message; 0 is off.
    silent_days: int = 30

    @classmethod
    def from_policy(cls, document: mp.PolicyDocument) -> RiskRules:
        risk = document.risk
        return cls(
            windows=risk.windows.model_dump(),
            joined_within_seconds=risk.joined_within_seconds,
            first_message=risk.first_message,
            silent_days=risk.silent_days,
        )


@dataclass(frozen=True, slots=True)
class ScamLadder:
    """What a confirmed scam gets (the policy's ``sanctions``)."""

    ban_account_age: timedelta = BAN_ACCOUNT_AGE
    timeout_seconds: int = REPEAT_TIMEOUT_SECONDS
    repeat_window_seconds: float = RECENT_ACTION_SECONDS
    high_signal_timeout_seconds: int = HIGH_SIGNAL_TIMEOUT_SECONDS

    @classmethod
    def from_policy(cls, document: mp.PolicyDocument) -> ScamLadder:
        sanctions = document.sanctions
        return cls(
            ban_account_age=timedelta(days=sanctions.scam_ban_account_age_days),
            timeout_seconds=sanctions.scam_timeout_seconds,
            repeat_window_seconds=sanctions.repeat_window_seconds,
            high_signal_timeout_seconds=sanctions.scam_high_signal_timeout_seconds,
        )


DEFAULT_RISK = RiskRules()
DEFAULT_LADDER = ScamLadder()


def scam_gate_content(facts: MessageFacts) -> bool:
    """scam-banner's first gate: a link, a risky word, a get-rich or
    off-platform-contact lure (:func:`scam_lure`), or any attachment."""
    return bool(
        _SCAM_GATE_LINK.search(facts.content)
        or _RISKY_WORDS.search(facts.content)
        or scam_lure(facts.content)
        or facts.attachments
    )


def burst_copies(
    facts: MessageFacts, mine: str, recent: Sequence[RecentPost]
) -> tuple[list[RecentPost], bool]:
    """The author's other posts that look the same, and whether they burst.

    ``mine`` is this message's content hash. A burst is a copy in another
    channel posted within :data:`BURST_SECONDS` of this one.
    """
    copies = [
        post
        for post in recent
        if post.content_hash == mine and post.message_id != facts.message_id
    ]
    burst = any(
        post.channel_id != facts.channel_id
        and abs(post.posted_at - facts.posted_at) <= BURST_SECONDS
        for post in copies
    )
    return copies, burst


def actions_within(history: AuthorHistory, seconds: float, now: datetime) -> list:
    return [
        action
        for action in history.actions
        if action.action_type in SANCTION_ACTIONS
        and 0 <= (now - action.created_at).total_seconds() < seconds
    ]


def recent_moderation(
    history: AuthorHistory, now: datetime, windows: Mapping[str, int] = RISK_SECONDS
) -> list:
    """The earlier actions that still make the author high risk: each within
    its type's window (:data:`RISK_SECONDS` unless the policy says)."""
    return [
        action
        for action in history.actions
        if action.action_type in windows
        and 0 <= (now - action.created_at).total_seconds() < windows[action.action_type]
    ]


def scam_suspect_reasons(facts: MessageFacts, burst: bool) -> tuple[str, ...]:
    reasons = []
    if len(facts.images) >= 4:
        reasons.append(HIGH_SIGNAL_IMAGES)
    if burst:
        reasons.append(HIGH_SIGNAL_BURST)
    return tuple(reasons)


def hold_reasons(suspect: Sequence[str], risky: Sequence[str]) -> tuple[str, ...]:
    """Which suspect reasons hold the author while the post is judged.

    Zech, Oct 23: four or more images hold only a high-risk author (new,
    first-time, silent 30 days, or moderated in the last 30 days:
    :func:`scam_risky_author`); an established member's image post is still
    reviewed, without a hold. A cross-channel burst always holds.
    """
    return tuple(reason for reason in suspect if reason != HIGH_SIGNAL_IMAGES or risky)


def scam_risky_author(
    facts: MessageFacts,
    history: AuthorHistory,
    now: datetime,
    risk: RiskRules = DEFAULT_RISK,
) -> tuple[str, ...]:
    """scam-banner's author gate: new, first-time, long-silent, recently
    moderated (by the action's type: :func:`recent_moderation`)."""
    reasons = []
    if (
        risk.joined_within_seconds
        and facts.joined_at is not None
        and (now - facts.joined_at).total_seconds() < risk.joined_within_seconds
    ):
        reasons.append(
            "joined in the last day"
            if risk.joined_within_seconds == DAY
            else f"joined in the last {_span(risk.joined_within_seconds)}"
        )
    if risk.first_message and history.is_first_message:
        reasons.append("first message")
    if risk.silent_days and (history.days_since_last_message or 0) >= risk.silent_days:
        reasons.append(f"silent for {risk.silent_days} days or more")
    if recent_moderation(history, now, risk.windows):
        reasons.append(
            RECENTLY_MODERATED
            if dict(risk.windows) == RISK_SECONDS
            else "moderated recently"
        )
    return tuple(reasons)


def _span(seconds: int) -> str:
    if seconds % DAY == 0:
        days = seconds // DAY
        return "day" if days == 1 else f"{days} days"
    if seconds % 3600 == 0:
        return f"{seconds // 3600} h"
    return f"{max(1, seconds // 60)} min"


def duration_text(seconds: int) -> str:
    """A sanction's length as a member reads it: "1 hour", "3 days"."""
    for size, unit in ((DAY, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size and seconds % size == 0:
            count = seconds // size
            return f"{count} {unit}" if count == 1 else f"{count} {unit}s"
    return f"{max(1, seconds)} seconds"


#: How long a message the classifier refused to read holds its author.
REFUSAL_HOLD_SECONDS = DAY

#: How a copy's reason says the post it copies was already judged.
COPY_JUDGED = ", copy of a post already judged"


def scam_claim(key: str) -> str:
    """The one timeout claim a post and its copies share."""
    return f"scam:{key}"


#: How a copy's scam reasons say the post's sanction went elsewhere. The
#: incident's report leaves it out: the sanction's own line gives the reason.
ALREADY_SANCTIONED = ", already sanctioned for this post"


def without_sanction(hits: Sequence[RuleHit], why: str) -> list[RuleHit]:
    """The scam gate's hits as cleanup only: the post's sanction is owed once,
    and the decision that carries it tells the member."""
    return [
        replace(
            hit,
            reason=hit.reason + why,
            sanction=None,
            notice=NOTICE_COPY,
            high_signal=False,
        )
        if hit.rule == SCAM_GATE and hit.sanction is not None
        else hit
        for hit in hits
    ]


@dataclass(frozen=True, slots=True)
class ScamReview:
    """A message the scam gate wants judged (labels ``scam`` and ``abuse``).

    Its copies (the same post elsewhere in the last two minutes) are judged
    with it: a verdict removes every copy, and a later copy reuses the
    verdict instead of asking again.
    """

    facts: MessageFacts
    key: str
    copies: tuple[RecentPost, ...]
    suspect: tuple[str, ...]
    risky_author: tuple[str, ...]
    high_signal: tuple[str, ...]
    account_age: timedelta
    repeat: bool
    #: The same author's same post was judged (or is being judged) lately:
    #: this message only reuses that verdict.
    copy: bool = False
    ladder: ScamLadder = DEFAULT_LADDER

    labels: frozenset[str] = frozenset({SCAM, ABUSE})

    def resolve(self, verdicts: Verdicts) -> tuple[list[RuleHit], str, list[str]]:
        """The hits, the verdict (``violation``/``clean``/``unknown``) and review lines.

        A violation is a confident yes on either label; clean is a confident
        no on both; anything else is unknown, which proposes nothing (no
        punishment only the model would justify).
        """
        scam, abuse = verdicts[SCAM], verdicts[ABUSE]
        if scam.yes or abuse.yes:
            return self._violation(scam.yes), "violation", []
        if REFUSED in (scam.outcome, abuse.outcome):
            return (
                self._refused(scam if scam.outcome == REFUSED else abuse),
                "refused",
                [],
            )
        if scam.no and abuse.no:
            return [], "clean", []
        unknown = [v for v in (scam, abuse) if not v.known]
        why = ", ".join(f"{v.label}: {v.describe()}" for v in unknown) or "unsure"
        return (
            [],
            "unknown",
            [f"Scam check on <@{self.facts.author_id}> came back unknown ({why})."],
        )

    def _refused(self, verdict: LabelVerdict) -> list[RuleHit]:
        """The classifier declined to read the message (often what it should
        not be shown): never judged clean. It is removed and its author held
        for :data:`REFUSAL_HOLD_SECONDS`, so a moderator decides; releasing
        the hold ends it. A copy is removed only: the post carries the hold."""
        facts = self.facts
        # The reason reaches the member (their DM): no classifier internals.
        # The category is in the moderators' alert (``verdict.detail``).
        reason = "held for moderator review"
        if self.copy:
            reason += COPY_JUDGED
        return [
            RuleHit(
                rule=SCAM_GATE,
                reason=reason,
                target_user_id=facts.author_id,
                target_name=facts.author_name,
                sanction=None
                if self.copy
                else Sanction(
                    gw.TIMEOUT,
                    duration_seconds=REFUSAL_HOLD_SECONDS,
                    claim=scam_claim(self.key),
                    review_hold=True,
                ),
                cleanup=(Cleanup(facts.channel_id, facts.message_id),)
                + tuple(
                    Cleanup(post.channel_id, post.message_id) for post in self.copies
                ),
            )
        ]

    def _violation(self, is_scam: bool) -> list[RuleHit]:
        facts = self.facts
        reason = "confirmed scam" if is_scam else "confirmed abusive content"
        cleanup = (Cleanup(facts.channel_id, facts.message_id),) + tuple(
            Cleanup(post.channel_id, post.message_id) for post in self.copies
        )
        compromised = bool(self.suspect)
        if self.copy:
            # The post it copies carries the sanction; a copy is removed only,
            # as scam-banner's ``bad:`` claim removed a copy unreviewed. A
            # second warn (or a repeat timeout) for one post is not owed.
            sanction = None
            reason += ", copy of a post already judged"
            notice = NOTICE_COPY
        elif self.account_age < self.ladder.ban_account_age:
            sanction = Sanction(gw.BAN)
            reason += (
                ", account under a week old"
                if self.ladder.ban_account_age == BAN_ACCOUNT_AGE
                else f", account under {self.ladder.ban_account_age.days} days old"
            )
            notice = None
        elif self.high_signal or self.repeat:
            # Zech: a high-signal scam held while it was judged ends in a
            # timeout plus cleanup when the account is not new: an hour, a
            # hacked account's one burst (Oct 25, #376). A repeat keeps the
            # repeat timeout, high-signal or not.
            sanction = Sanction(
                gw.TIMEOUT,
                duration_seconds=(
                    self.ladder.timeout_seconds
                    if self.repeat
                    else self.ladder.high_signal_timeout_seconds
                ),
                claim=scam_claim(self.key),
            )
            if self.repeat:
                window = self.ladder.repeat_window_seconds
                reason += (
                    ", repeat within 30 days"
                    if window == RECENT_ACTION_SECONDS
                    else f", repeat within {_span(int(window))}"
                )
            notice = (
                NOTICE_SECURE_ACCOUNT
                if self.high_signal or compromised
                else NOTICE_SCAM_REMOVED
            )
        else:
            sanction = Sanction(gw.WARN)
            notice = NOTICE_SECURE_ACCOUNT if compromised else NOTICE_SCAM_REMOVED
        return [
            RuleHit(
                rule=SCAM_GATE,
                reason=reason,
                target_user_id=facts.author_id,
                target_name=facts.author_name,
                sanction=sanction,
                cleanup=cleanup,
                notice=notice,
                model_justified=True,
                high_signal=bool(self.high_signal) and not self.copy,
            )
        ]


def scam_gate_review(
    facts: MessageFacts,
    *,
    key: str,
    history: AuthorHistory,
    recent: Sequence[RecentPost],
    high_signal: Sequence[str],
    now: datetime,
    known_copy: bool = False,
    risk: RiskRules = DEFAULT_RISK,
    ladder: ScamLadder = DEFAULT_LADDER,
) -> ScamReview | None:
    """Whether scam-banner would have reviewed this message, and with what.

    A review needs the content gate and one of: a suspect post (four or more
    images, or a cross-channel burst), a risky author, or a high-signal
    event. The last is new: a scam lure from an established account (a
    compromised one) is judged instead of only being muted.

    ``known_copy``: the same author's same post was judged (or is being
    judged) within the last two minutes. The copy reuses that verdict, so a
    confirmed scam's later copy is removed even when its own gates no longer
    fire (the author's second post is no longer a first message), as
    scam-banner's ``bad:`` claim removed it unreviewed; the copy is removed
    only, never sanctioned again. A copy that escalates (a burst its post
    was not judged under) is not passed as one: it is judged afresh.
    """
    if facts.is_edit or not scam_gate_content(facts):
        return None
    copies, burst = burst_copies(facts, key, recent)
    suspect = scam_suspect_reasons(facts, burst)
    risky = scam_risky_author(facts, history, now, risk)
    if not (suspect or risky or high_signal or known_copy):
        return None
    return ScamReview(
        facts=facts,
        key=key,
        copies=tuple(copies),
        suspect=suspect,
        risky_author=risky,
        high_signal=tuple(high_signal),
        account_age=now - facts.account_created_at,
        repeat=bool(actions_within(history, ladder.repeat_window_seconds, now)),
        copy=known_copy,
        ladder=ladder,
    )


# ---------------------------------------------------------------------------
# Promotional spam burst (#407)
# ---------------------------------------------------------------------------

#: A member who joined less than this long ago is newer.
PROMO_NEW_MEMBER = timedelta(days=7)
#: Copies count within this long of each other (the spam engine's duplicate
#: window).
PROMO_WINDOW_SECONDS = 60.0
#: Text this short or shorter is never a promotion check (the engine's
#: duplicate minimum): "thanks!" twice is not an ad.
PROMO_MIN_LENGTH = 15
#: How close ``member_activity.first_message_at`` may be to the burst's first
#: copy and still be that copy (the dispatch records it as it fires).
PROMO_ACTIVITY_MARGIN_SECONDS = 2.0
#: When ``member_activity`` began recording messages (its migration, never
#: backfilled). A member who joined before this and has posted nothing since
#: has no row, or a row this burst just made, though they may have posted
#: for years: that is not "no messages before this burst" (#408).
ACTIVITY_TRACKED_SINCE = datetime(2026, 7, 2, tzinfo=UTC)


#: How the rating's report line begins (the executor reports it even when
#: nothing is done).
PROMO_LINE = "Promotional spam check"


def promo_claim(key: str) -> str:
    """The one timeout claim a promotional post and its copies share; also
    its verdict cache key."""
    return f"promo:{key}"


def promo_copies(
    facts: MessageFacts,
    key: str,
    digest: str,
    recent: Sequence[RecentPost],
    window: float = PROMO_WINDOW_SECONDS,
    text: str = "",
) -> list[RecentPost]:
    """The author's other posts of the same (or near-same: case and the
    ends' whitespace folded) text within ``window`` of this one, and, given
    this post's :func:`similarity.comparable` ``text``, the ones it is
    similar to (#561: ``you!`` and ``you!+`` are one pitch)."""
    return [
        post
        for post in recent
        if post.message_id != facts.message_id
        and (
            post.content_hash == key
            or (digest and post.digest == digest)
            or (text and post.text and similar(text, post.text))
        )
        and abs(post.posted_at - facts.posted_at) <= window
    ]


def promo_group_key(key: str, copies: Sequence[RecentPost]) -> str:
    """The content hash a post and its copies share a verdict and a timeout
    claim under: that of the first copy the coordinator saw, so a near copy
    asks nothing of its own (#561). A post with no copy is its own."""
    return copies[0].content_hash if copies else key


def near_copies(
    facts: MessageFacts,
    text: str,
    recent: Sequence[RecentPost],
    window: float = PROMO_WINDOW_SECONDS,
) -> list[RecentPost]:
    """The author's other posts, within ``window``, that are the same post as
    this one by similarity (#561): the copies a rule's action takes with it
    into one incident."""
    return [
        post
        for post in recent
        if post.message_id != facts.message_id
        and text
        and post.text
        and similar(text, post.text)
        and abs(post.posted_at - facts.posted_at) <= window
    ]


def _ago(span: timedelta) -> str:
    seconds = max(0, int(span.total_seconds()))
    if seconds >= DAY:
        days = seconds // DAY
        return "1 day" if days == 1 else f"{days} days"
    if seconds >= 3600:
        return f"{seconds // 3600} h"
    return f"{max(1, seconds // 60)} min"


@dataclass(frozen=True, slots=True)
class PromoReview:
    """A newer member's same post in two or more channels, to be rated
    ``promotional_spam``: a confident yes times the author out and removes
    every copy; anything else leaves the spam engine's warning alone, and
    the rating goes on the report either way.

    ``copy``: another copy of the post already asked (or is asking); this
    one reuses that answer and is removed only, never sanctioned again.
    """

    facts: MessageFacts
    key: str
    copies: tuple[RecentPost, ...]
    #: Why the author counts as newer ("joined 3 days ago", "no messages
    #: before this burst").
    newer: tuple[str, ...]
    #: What the model and the moderators are told about the author and the
    #: copies.
    evidence: tuple[str, ...]
    timeout_seconds: int = HIGH_SIGNAL_TIMEOUT_SECONDS
    copy: bool = False
    #: Some copy is the same text (as the spam engine's duplicate check sees
    #: it), so that check warned the author. A rating that only found near
    #: copies has no such warning behind it (#561): a "no" then says nothing
    #: and opens no incident.
    exact: bool = True
    #: The author's account age, and the age under which a confirmed scam is
    #: banned (the scam ladder's, so one setting governs both paths).
    account_age: timedelta = timedelta.max
    ban_account_age: timedelta = BAN_ACCOUNT_AGE

    labels: frozenset[str] = frozenset({PROMOTIONAL_SPAM})

    @property
    def asks_intent(self) -> bool:
        """Only an account under the ban age is asked about bad faith."""
        return not self.copy and self.account_age < self.ban_account_age

    def bans(self, verdicts: Verdicts) -> bool:
        """A ban needs a confident promotional-spam yes, an account under the
        ban age and a confident bad-faith yes. Good faith, unsure or unknown
        intent keeps the timeout (#478)."""
        return (
            self.asks_intent
            and verdicts[PROMOTIONAL_SPAM].yes
            and verdicts[BAD_FAITH].yes
        )

    def resolve(
        self, verdicts: Verdicts, *, rater: str = "Jev"
    ) -> tuple[list[RuleHit], list[str]]:
        """The hits and the report's line, whatever the answer."""
        facts = self.facts
        verdict = verdicts[PROMOTIONAL_SPAM]
        evidence = "; ".join(self.evidence)
        who = f"<@{facts.author_id}>"
        if not verdict.yes:
            # A copy's rating is the post's, which its decision reported. A
            # "no" on near copies alone acted on nothing and no warning was
            # given: there is nothing to tell staff.
            if self.copy or not self.exact:
                return [], []
            return [], [
                f"{PROMO_LINE} on {who}: warned, {_promo_rating(verdict, rater)}; "
                f"not timed out. {evidence}."
            ]
        bans = self.bans(verdicts)
        outcome = "banned" if bans else "timed out"
        intent = _intent_rating(verdicts[BAD_FAITH]) if self.asks_intent else ""
        line = (
            f"{PROMO_LINE} on {who}: {_promo_rating(verdict, rater)}"
            f"{'; ' + intent if intent else ''}; "
            f"{outcome} and every copy removed. {evidence}."
        )
        cleanup = (Cleanup(facts.channel_id, facts.message_id),) + tuple(
            Cleanup(post.channel_id, post.message_id) for post in self.copies
        )
        channels = len({facts.channel_id, *(post.channel_id for post in self.copies)})
        reason = (
            f"{_promo_rating(verdict, rater)}, the same post in {channels} channels"
        )
        # The reason reaches the member (their DM): the intent rating is for
        # the moderators' report line only.
        if bans:
            reason += (
                ", account under a week old"
                if self.ban_account_age == BAN_ACCOUNT_AGE
                else f", account under {self.ban_account_age.days} days old"
            )
            sanction = Sanction(gw.BAN)
        else:
            sanction = Sanction(
                gw.TIMEOUT,
                duration_seconds=self.timeout_seconds,
                claim=promo_claim(self.key),
            )
        if self.copy:
            reason += ", copy of a post already judged"
            sanction = None
        return [
            RuleHit(
                rule=SCAM_GATE,
                reason=reason,
                target_user_id=facts.author_id,
                target_name=facts.author_name,
                sanction=sanction,
                cleanup=cleanup,
                notice=NOTICE_COPY if self.copy else None,
                model_justified=True,
            )
        ], [] if self.copy else [line]


def _intent_rating(verdict: LabelVerdict) -> str:
    """The intent verdict as a moderator reads it: "bad faith 95%",
    "good faith 90%", "intent unclear"."""
    if verdict.yes:
        return f"bad faith {percent(verdict.confidence or 0)}"
    if verdict.no:
        return f"good faith {percent(verdict.confidence or 0)}"
    return f"intent unclear ({verdict.describe()})"


def _promo_rating(verdict: LabelVerdict, rater: str) -> str:
    """The rating as a moderator reads it: "Jev: 94% promotional spam",
    "Jev said not spam (88% sure)"; a percentage, never a decimal."""
    sure = (
        f" ({percent(verdict.confidence)} sure)"
        if verdict.confidence is not None
        else ""
    )
    if verdict.yes:
        return f"{rater}: {percent(verdict.confidence or 0)} promotional spam"
    if verdict.no:
        return f"{rater} said not spam{sure}"
    if verdict.answer is not None:
        said = "spam" if verdict.answer else "not spam"
        return f"{rater} said {said} but was too unsure{sure}"
    return f"{rater} gave no rating ({verdict.describe()})"


def promo_review(
    facts: MessageFacts,
    *,
    key: str,
    copies: Sequence[RecentPost],
    history: AuthorHistory | None,
    now: datetime,
    known_copy: bool = False,
    timeout_seconds: int = HIGH_SIGNAL_TIMEOUT_SECONDS,
    min_length: int = PROMO_MIN_LENGTH,
    ban_account_age: timedelta = BAN_ACCOUNT_AGE,
    exact: bool = True,
) -> PromoReview | None:
    """Whether a newer member's post asks for the promotional-spam rating.

    It does when the same text is in two or more channels within
    :data:`PROMO_WINDOW_SECONDS` (``copies`` from :func:`promo_copies`) and
    the author joined within :data:`PROMO_NEW_MEMBER` or had posted nothing
    in the server before the burst. No link or risky word is needed: the
    model judges the text (Zech, Oct 27: dannieloficial's two-channel ad
    was only warned).
    """
    if facts.is_edit or facts.is_webhook or facts.author_is_bot:
        return None
    if len(facts.content.strip()) <= min_length:
        return None
    if not any(post.channel_id != facts.channel_id for post in copies):
        return None
    first_posted = min([facts.posted_at, *(post.posted_at for post in copies)])
    burst_start = datetime.fromtimestamp(first_posted, now.tzinfo)
    newer: list[str] = []
    joined = (
        f"joined {_ago(now - facts.joined_at)} ago"
        if facts.joined_at is not None
        else "join date unknown"
    )
    if facts.joined_at is not None and now - facts.joined_at < PROMO_NEW_MEMBER:
        newer.append(joined)
    first_at = history.first_message_at if history is not None else None
    if history is None or history.is_first_message is None:
        posted_before = "earlier messages unknown"
    elif first_at is None and not history.is_first_message:
        # Posted before, when not recorded: not a newer member on this.
        posted_before = "has posted before"
    elif first_at is None or first_at >= burst_start - timedelta(
        seconds=PROMO_ACTIVITY_MARGIN_SECONDS
    ):
        if facts.joined_at is not None and facts.joined_at >= ACTIVITY_TRACKED_SINCE:
            posted_before = "no messages before this burst"
            newer.append(posted_before)
        else:
            # Joined before messages were recorded: silence since then says
            # nothing about whether they posted before.
            posted_before = "no messages recorded since 2026-07-02"
    else:
        posted_before = (
            f"first message {_ago(burst_start - first_at)} before this burst"
        )
    if not newer:
        return None
    channels = {facts.channel_id, *(post.channel_id for post in copies)}
    span = max([facts.posted_at, *(post.posted_at for post in copies)]) - first_posted
    evidence = (
        f"account created {_ago(now - facts.account_created_at)} ago",
        joined,
        posted_before,
        f"{len(copies) + 1} copies in {len(channels)} channels within {span:.0f} s",
    )
    return PromoReview(
        facts=facts,
        key=key,
        copies=tuple(copies),
        newer=tuple(newer),
        evidence=evidence,
        timeout_seconds=timeout_seconds,
        copy=known_copy,
        exact=exact,
        account_age=now - facts.account_created_at,
        ban_account_age=ban_account_age,
    )


# ---------------------------------------------------------------------------
# Spam ring
# ---------------------------------------------------------------------------


def ring_may_start(
    facts: MessageFacts, *, new_member_window: timedelta, now: datetime
) -> bool:
    """The ring's trigger: a new member's message with event wording or a link."""
    if facts.is_edit or facts.is_webhook or facts.author_is_bot:
        return False
    return passes_prefilter(facts.content) and is_new_member(
        facts.joined_at, now, new_member_window
    )


@dataclass(frozen=True, slots=True)
class RingCandidate:
    user_id: str
    username: str
    messages: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RingSweep:
    """A possible ring ad, with the conversation around it already read.

    One request asks whether the ad promotes an event and, for each other
    candidate, whether it took part; the participant answers count only when
    the ad does.
    """

    facts: MessageFacts
    messages: tuple[TranscriptMessage, ...]
    candidates: tuple[RingCandidate, ...]
    context: tuple[str, ...]
    joins: Mapping[str, datetime | None]
    timeout_seconds: int
    history_read: bool = True

    @property
    def labels(self) -> frozenset[str]:
        return frozenset(
            {EVENT_PROMOTION}
            | {participant_label(candidate.user_id) for candidate in self.candidates}
        )

    def resolve(self, verdicts: Verdicts) -> tuple[list[RuleHit], list[str], list[str]]:
        """The hits, the participants and review lines."""
        facts = self.facts
        promotion = verdicts[EVENT_PROMOTION]
        if not promotion.yes:
            review = []
            if not promotion.known:
                review.append(
                    f"Ring check on <@{facts.author_id}>'s message came back "
                    f"unknown ({promotion.describe()})."
                )
            return [], [], review
        participants = [facts.author_id]
        review: list[str] = []
        unjudged = []
        for candidate in self.candidates:
            verdict = verdicts[participant_label(candidate.user_id)]
            if verdict.yes:
                participants.append(candidate.user_id)
            elif not verdict.known:
                unjudged.append(candidate.user_id)
        if unjudged:
            review.append(
                "Ring participant check unknown for "
                + ", ".join(f"<@{user_id}>" for user_id in unjudged)
                + "; not actioned."
            )
        if not self.history_read:
            review.append(
                "The channel history could not be read; only the ad was judged."
            )
        names = {candidate.user_id: candidate.username for candidate in self.candidates}
        names[facts.author_id] = facts.author_name
        hits = []
        for user_id in participants:
            theirs = tuple(
                Cleanup(facts.channel_id, message.message_id)
                for message in self.messages
                if message.author_id == user_id
            )
            if user_id == facts.author_id and not any(
                item.message_id == facts.message_id for item in theirs
            ):
                theirs += (Cleanup(facts.channel_id, facts.message_id),)
            hits.append(
                RuleHit(
                    rule=SPAM_RING,
                    reason="spam ring: staged event promotion",
                    target_user_id=user_id,
                    target_name=names.get(user_id),
                    sanction=Sanction(
                        gw.TIMEOUT, duration_seconds=self.timeout_seconds
                    ),
                    cleanup=theirs,
                    model_justified=True,
                )
            )
        return hits, participants, review


def ring_sweep(
    facts: MessageFacts,
    messages: Sequence[TranscriptMessage],
    authors: Mapping[str, AuthorFacts],
    *,
    new_member_window: timedelta,
    timeout_seconds: int,
    now: datetime,
    history_read: bool = True,
) -> RingSweep:
    """The candidates around a possible ad (``select_candidates``, unchanged)."""
    candidate_ids = select_candidates(
        messages,
        authors,
        ad_author_id=facts.author_id,
        ad_author_joined_at=facts.joined_at,
        now=now,
        new_member_window=new_member_window,
    )

    def name(user_id: str) -> str:
        known = authors.get(user_id)
        return known.username if known else user_id

    candidates = tuple(
        RingCandidate(
            user_id=user_id,
            username=name(user_id),
            messages=tuple(
                message.content or "(no text)"
                for message in messages
                if message.author_id == user_id
            ),
        )
        for user_id in candidate_ids
        if user_id != facts.author_id
    )
    context = tuple(
        f"[{name(message.author_id)}] {message.content or '(no text)'}"
        for message in messages
    )
    joins: dict[str, datetime | None] = {facts.author_id: facts.joined_at}
    for candidate in candidates:
        known = authors.get(candidate.user_id)
        joins[candidate.user_id] = known.effective_join() if known else None
    return RingSweep(
        facts=facts,
        messages=tuple(messages),
        candidates=candidates,
        context=context,
        joins=joins,
        timeout_seconds=timeout_seconds,
        history_read=history_read,
    )


@dataclass(slots=True)
class RingIncident:
    """A ring the coordinator found, kept for its follow-up window."""

    guild_id: str
    channel_id: str
    followup_until: float
    timeout_seconds: int
    participant_joins: list[datetime]
    participants: set[str]
    ad_text: str
    context: list[str]
    spared: set[str] = field(default_factory=set)
    handled_message_ids: set[str] = field(default_factory=set)
    #: The ad's message: its follow-ups join the ad's gateway incident.
    ad_message_id: str = ""


def ring_followup_applies(
    facts: MessageFacts,
    incident: RingIncident,
    *,
    new_member_window: timedelta,
    now: datetime,
) -> bool:
    """A newcomer near a participant's join posting during the follow-up."""
    if facts.is_edit or facts.is_webhook or facts.author_is_bot:
        return False
    if facts.message_id in incident.handled_message_ids:
        return False
    if facts.author_id in incident.spared:
        return False
    if not is_new_member(facts.joined_at, now, new_member_window):
        return False
    if facts.author_id in incident.participants:
        return True
    return joined_near_participant(
        facts.joined_at, incident.participant_joins, JOIN_PROXIMITY
    )


@dataclass(frozen=True, slots=True)
class RingFollowup:
    """One follow-up author. A participant already timed out needs no label."""

    facts: MessageFacts
    incident: RingIncident
    known_participant: bool

    @property
    def labels(self) -> frozenset[str]:
        if self.known_participant:
            return frozenset()
        return frozenset({participant_label(self.facts.author_id)})

    def resolve(self, verdicts: Verdicts) -> tuple[list[RuleHit], bool, list[str]]:
        """The hits, whether the author is a participant, review lines."""
        facts = self.facts
        if not self.known_participant:
            verdict = verdicts[participant_label(facts.author_id)]
            if not verdict.yes:
                return (
                    [],
                    False,
                    [
                        f"Ring follow-up by <@{facts.author_id}> not actioned "
                        f"(participant check: {verdict.describe()}); review."
                    ],
                )
        return (
            [
                RuleHit(
                    rule=SPAM_RING,
                    reason="spam ring follow-up",
                    target_user_id=facts.author_id,
                    target_name=facts.author_name,
                    sanction=Sanction(
                        gw.TIMEOUT, duration_seconds=self.incident.timeout_seconds
                    ),
                    cleanup=(Cleanup(facts.channel_id, facts.message_id),),
                    model_justified=not self.known_participant,
                )
            ],
            True,
            [],
        )
