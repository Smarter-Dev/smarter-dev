"""One classifier request per message revision, for every label at once.

The rules say which labels they need; this module asks for all of them in
one request on one backend (:func:`choose_backend`):

* **Claude Haiku 5.5** (``claude-haiku-5-5``) when any label only it answers
  is needed (``scam``, ``abuse``), or when the message has an image: Jev
  cannot see images. It then answers every label, the ring's included, in one
  JSON reply, with the message's images (:func:`load_images`) in view.
* **Jev** (``typesafe:jev-1.13.0``) when only the ring's validated yes/no
  questions and the DM-request question are needed. The promotion question,
  the participant questions and the DM question go in one request; with no
  candidates and no DM question it is exactly the ring's own ad check.

Never Jev then Haiku for the same labels, and one request for the same
revision, with two exceptions. When the other labels go to Haiku, the
``dm_request`` question (Jev's, #540) is a second request of its own: the
Haiku request is unchanged, and the coordinator asks both at once, charging
the Haiku request first. And when Haiku refuses a request that carried other
members' messages, the author's own labels are asked once more without them
(:meth:`ModerationClassifier._ask_again_alone`). All within the budget:

* no tools, no web search, no tool loop (``UsageLimits(request_limit=1)``);
* no retries at any layer: pydantic-ai ``retries=0``, the Anthropic SDK and
  the TypeSafe SDK both built with ``max_retries=0``;
* one deadline (:data:`DEADLINE_SECONDS`, the brief's 10 s) for each request;
* bounded input (message and context truncated, at most :data:`MAX_IMAGES`
  images of at most :data:`MAX_IMAGE_BYTES` each) and output (``max_tokens``);
* a per-author, per-guild-minute and per-guild-day budget
  (:class:`ClassifierBudget`), checked before the request is made.

Whatever cannot be answered is *unknown*, with the reason kept per label: a
timeout, an error, output that is not the agreed shape, a spent budget, an
answer below :data:`~.model.MIN_CONFIDENCE`, or a "no" on ``scam`` or
``abuse`` given while one of the message's images could not be seen.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time
from collections import deque
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel
from pydantic import Field
from pydantic import create_model
from pydantic_ai import Agent
from pydantic_ai import BinaryContent
from pydantic_ai.exceptions import ContentFilterError
from pydantic_ai.models import Model
from pydantic_ai.usage import UsageLimits

from smarter_dev.bot.moderation_coordinator.model import ABUSE
from smarter_dev.bot.moderation_coordinator.model import ANSWERED
from smarter_dev.bot.moderation_coordinator.model import BAD_FAITH
from smarter_dev.bot.moderation_coordinator.model import BUDGET
from smarter_dev.bot.moderation_coordinator.model import DM_REQUEST
from smarter_dev.bot.moderation_coordinator.model import ERROR
from smarter_dev.bot.moderation_coordinator.model import EVENT_PROMOTION
from smarter_dev.bot.moderation_coordinator.model import HAIKU_LABELS
from smarter_dev.bot.moderation_coordinator.model import INVALID_OUTPUT
from smarter_dev.bot.moderation_coordinator.model import PROMOTIONAL_SPAM
from smarter_dev.bot.moderation_coordinator.model import REFUSED
from smarter_dev.bot.moderation_coordinator.model import SCAM
from smarter_dev.bot.moderation_coordinator.model import TIMEOUT
from smarter_dev.bot.moderation_coordinator.model import UNSEEN_IMAGES
from smarter_dev.bot.moderation_coordinator.model import Attachment
from smarter_dev.bot.moderation_coordinator.model import LabelVerdict
from smarter_dev.bot.moderation_coordinator.model import participant_label
from smarter_dev.bot.moderation_coordinator.model import participant_of
from smarter_dev.bot.moderation_coordinator.model import settle
from smarter_dev.bot.moderation_coordinator.rules import RingCandidate
from smarter_dev.bot.services.usage_reporter import metered
from smarter_dev.bot.spam_ring import AD_FIELD
from smarter_dev.bot.spam_ring import AD_POLICY
from smarter_dev.bot.spam_ring import JEV_BOOLEAN_THRESHOLD
from smarter_dev.bot.spam_ring import JEV_MODEL_ID
from smarter_dev.bot.spam_ring import PARTICIPANT_POLICY
from smarter_dev.bot.spam_ring import ParticipantCandidate
from smarter_dev.bot.spam_ring import build_ad_verdict_model
from smarter_dev.bot.spam_ring import build_participant_material
from smarter_dev.bot.spam_ring import participant_field_name
from smarter_dev.bot.spam_ring import participant_question
from smarter_dev.shared.exception_logging import log_exception
from smarter_dev.web.llm_pricing import calc_cost_by_request

logger = logging.getLogger(__name__)

HAIKU_MODEL_ID = "claude-haiku-5-5"
HAIKU = "haiku"
JEV = "jev"

#: The brief's bounded deadline for a decision, spent on the one request.
DEADLINE_SECONDS = 10.0
#: Room for a short JSON reply after low-effort adaptive thinking.
HAIKU_MAX_TOKENS = 2048
#: Bounds on what one request carries, in UTF-8 bytes: a token is at least
#: one byte, so bytes bound the input tokens whatever the script of the text.
MAX_MESSAGE_CHARS = 4000
MAX_CONTEXT_LINE_CHARS = 300
MAX_ATTACHMENTS = 10
#: The images one request shows Haiku, the message's first ones, and the size
#: of each. One of those the model cannot see (too big, not loaded, not really
#: an image) makes a "no" on ``scam`` or ``abuse`` unknown. Images past the
#: count are listed by name only, as every attachment was before.
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 3 * 1024 * 1024
#: Of the deadline, what loading the images may spend; the rest is the model's.
IMAGE_FETCH_SECONDS = 4.0
#: Where a message's attachments live. Nothing else is fetched.
IMAGE_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})
#: Each image costs at most this many input tokens: Anthropic scales an image
#: down to fit its pixel limit before counting it.
MAX_IMAGE_TOKENS = 5_000
#: All the untrusted material of one Haiku request together. The message, its
#: attachments, the ad and each candidate's name come first; candidates' lines
#: and then the channel context (newest first) fill what is left.
MAX_MATERIAL_BYTES = 16_000

#: Budget defaults: the ring's caps per author and per guild minute, and a
#: per-guild daily ceiling for the shadow. The worst Haiku 5.5 request
#: ($0.10/$0.50 per million tokens) is :data:`MAX_MATERIAL_BYTES` plus the
#: instructions (under 18k tokens) and :data:`MAX_IMAGES` images (at most
#: 20k tokens) in and 2048 out, about $0.0048, so the default ceiling bounds
#: a day at about $1.45; a typical request (1-2k tokens in, a few hundred
#: out) costs a tenth of that, and an image adds at most $0.0005. The day's count is
#: read back from the shadow's own rows at startup (:meth:`ClassifierBudget.
#: restore_day`), so a restart does not reset it.
#:
#: A guild the coordinator acts for has its own, larger ceiling (#310 item 5):
#: there the classifier is the scam check itself, and an empty budget leaves
#: every scam check unknown for the rest of the day. 1500 requests bound a
#: day at about $7.20 worst case.
PER_AUTHOR = 5
AUTHOR_WINDOW_SECONDS = 600.0
PER_GUILD_MINUTE = 20
DAILY_REQUESTS_ENV_VAR = "MODERATION_SHADOW_DAILY_REQUESTS"
DEFAULT_DAILY_REQUESTS = 300
ACTING_DAILY_REQUESTS_ENV_VAR = "MODERATION_ACTING_DAILY_REQUESTS"
DEFAULT_ACTING_DAILY_REQUESTS = 1500
MAX_TRACKED_AUTHORS = 4096

METER_OPERATION = "moderation_shadow_classifier"
#: The acting coordinator's requests: moderation spend, not a trial's.
ACTING_METER_OPERATION = "moderation_classifier"


#: A refusal category is a short snake_case word (``cyber``, ``bio``,
#: ``reasoning_extraction``…); anything else is not repeated.
_CATEGORY = re.compile(r"[a-z][a-z_]{0,39}")


def refusal_category(error: BaseException) -> str | None:
    """The refusal's category from a ``ContentFilterError``'s body (the
    response's ``provider_details``), or None. Reads nothing else from it."""
    body = getattr(error, "body", None)
    try:
        messages = json.loads(body) if isinstance(body, str | bytes) else body
        for message in messages if isinstance(messages, list) else ():
            details = message.get("provider_details") or {}
            category = details.get("refusal_category")
            if isinstance(category, str) and _CATEGORY.fullmatch(category):
                return category
    except (ValueError, AttributeError, TypeError):
        pass
    return None


def raise_if_refused(run) -> None:
    """A refusal that came after some text still ends the answer: pydantic-ai
    raises only for a reply with no text, so the finish reason is checked."""
    response = run.response
    if response.finish_reason == "content_filter":
        details = response.provider_details or {}
        raise ContentFilterError(
            "Content filter triggered.",
            body=json.dumps(
                [
                    {
                        "provider_details": {
                            "refusal_category": details.get("refusal_category")
                        }
                    }
                ]
            ),
        )


def _is_timeout(error: BaseException) -> bool:
    """The deadline, or a provider's own HTTP timeout (still no retry)."""
    if isinstance(error, TimeoutError):
        return True
    return type(error).__name__ in ("APITimeoutError", "TypeSafeAPITimeoutError")


def choose_backend(
    labels: frozenset[str], *, images: bool = False, ring_only: str = JEV
) -> str | None:
    """One backend for the union: Haiku when it alone can answer one of them,
    or when there is an image to look at; otherwise ``ring_only`` (the
    policy's ``classifier.ring_only_backend``, Jev by default)."""
    if not labels:
        return None
    return HAIKU if images or labels & HAIKU_LABELS else ring_only


# ---------------------------------------------------------------------------
# Budget
# ---------------------------------------------------------------------------


def _cap(env_var: str, default: int) -> int:
    raw = os.getenv(env_var, "").strip()
    try:
        return max(0, int(raw)) if raw else default
    except ValueError:
        return default


def daily_request_cap() -> int:
    return _cap(DAILY_REQUESTS_ENV_VAR, DEFAULT_DAILY_REQUESTS)


def acting_daily_request_cap() -> int:
    return _cap(ACTING_DAILY_REQUESTS_ENV_VAR, DEFAULT_ACTING_DAILY_REQUESTS)


@dataclass(frozen=True, slots=True)
class BudgetLimits:
    """A guild's own caps (its policy's ``classifier``), in place of the
    process-wide ones."""

    per_author: int
    author_window: float
    per_guild_minute: int
    per_guild_day: int


class ClassifierBudget:
    """Requests per author, per guild minute and per guild day; skip, never queue.

    A follow-up check (one ring author) is charged to the guild only, as the
    ring charges it today.
    """

    def __init__(
        self,
        *,
        per_author: int = PER_AUTHOR,
        author_window: float = AUTHOR_WINDOW_SECONDS,
        per_guild_minute: int = PER_GUILD_MINUTE,
        per_guild_day: int | None = None,
        acting_per_guild_day: int | None = None,
        restored: bool = True,
    ) -> None:
        self.per_author = per_author
        self.author_window = author_window
        self.per_guild_minute = per_guild_minute
        self.per_guild_day = (
            daily_request_cap() if per_guild_day is None else per_guild_day
        )
        self.acting_per_guild_day = (
            acting_daily_request_cap()
            if acting_per_guild_day is None
            else acting_per_guild_day
        )
        self._authors: dict[tuple[str, str], deque[float]] = {}
        self._minutes: dict[str, deque[float]] = {}
        self._days: dict[tuple[str, int], int] = {}
        #: False until :meth:`restore` has read today's spend back: until
        #: then every request is refused, so a restart never resets the day.
        self.restored = restored
        #: The read failed and the day was opened on a fresh count instead
        #: (:meth:`open_fresh`); the read is tried again and merged.
        self.restore_pending = False

    @staticmethod
    def _trim(calls: deque[float], horizon: float) -> None:
        while calls and calls[0] <= horizon:
            calls.popleft()

    def day_cap(self, acting: bool, limits: BudgetLimits | None = None) -> int:
        """The guild's daily ceiling: its policy's while the coordinator acts
        for it, the shadow's otherwise (a policy never raises the shadow's)."""
        if not acting:
            return self.per_guild_day
        if limits is not None:
            return limits.per_guild_day
        return self.acting_per_guild_day

    def refusal(
        self,
        guild_id: str,
        author_id: str | None,
        now: float,
        *,
        acting: bool = False,
        limits: BudgetLimits | None = None,
    ) -> str | None:
        """The cap that would refuse a request now, or None; charges nothing.

        Asked before work that only a request would use (the ring's history
        read), so a raid past the budget does not spend Discord's rate limit
        on reads whose results would be thrown away.
        """
        if not self.restored:
            return "not_restored"
        if self._days.get((guild_id, int(now // 86400)), 0) >= self.day_cap(
            acting, limits
        ):
            return "guild_day"
        per_author = self.per_author if limits is None else limits.per_author
        window = self.author_window if limits is None else limits.author_window
        per_minute = (
            self.per_guild_minute if limits is None else limits.per_guild_minute
        )
        if author_id is not None:
            if per_author <= 0:
                return "author"
            author_calls = self._authors.get((guild_id, author_id))
            if author_calls is not None:
                self._trim(author_calls, now - window)
                if len(author_calls) >= per_author:
                    return "author"
        if per_minute <= 0:
            return "guild_minute"
        minute = self._minutes.get(guild_id)
        if minute is not None:
            self._trim(minute, now - 60)
            if len(minute) >= per_minute:
                return "guild_minute"
        return None

    def try_spend(
        self,
        guild_id: str,
        author_id: str | None,
        now: float,
        *,
        acting: bool = False,
        limits: BudgetLimits | None = None,
    ) -> str | None:
        """Charge one request and return None, or name the cap that refused it."""
        refused = self.refusal(guild_id, author_id, now, acting=acting, limits=limits)
        if refused is not None:
            return refused
        day = (guild_id, int(now // 86400))
        self._minutes.setdefault(guild_id, deque()).append(now)
        if author_id is not None:
            self._authors.setdefault((guild_id, author_id), deque()).append(now)
        self._days[day] = self._days.get(day, 0) + 1
        for key in [key for key in self._days if key[1] < day[1]]:
            del self._days[key]
        if len(self._authors) > MAX_TRACKED_AUTHORS:
            for key, calls in list(self._authors.items()):
                self._trim(calls, now - self.author_window)
                if not calls:
                    del self._authors[key]
        return None

    def restore(self, spent: Mapping[str, int], now: float) -> None:
        """Count what each guild already spent today (UTC), as recorded."""
        day = int(now // 86400)
        for guild_id, requests in spent.items():
            key = (guild_id, day)
            self._days[key] = max(self._days.get(key, 0), int(requests))
        self.restored = True
        self.restore_pending = False

    def open_fresh(self) -> None:
        """The day's spend could not be read: open on what this process
        counted (fail open, #310 item 5); a later read is merged in."""
        if not self.restored:
            self.restored = True
            self.restore_pending = True

    def spent_today(self, guild_id: str, now: float) -> int:
        return self._days.get((guild_id, int(now // 86400)), 0)


# ---------------------------------------------------------------------------
# Requests and results
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ClassifierRequest:
    """Everything one request carries, for every label the rules asked for.

    ``ring_ad`` is the ad the participant questions are about: the message
    itself for a sweep, the stored ad for a follow-up. ``charge_author`` is
    False for a follow-up, which the guild alone pays for.
    """

    guild_id: str
    channel_id: str
    author_id: str
    labels: frozenset[str]
    content: str
    attachments: tuple[Attachment, ...] = ()
    ring_context: tuple[str, ...] = ()
    ring_ad: str | None = None
    ring_candidates: tuple[RingCandidate, ...] = ()
    #: What the promotional-spam question is told about the author and the
    #: post's copies (#407): account and join age, earlier messages.
    promo_context: tuple[str, ...] = ()
    charge_author: bool = True
    #: The coordinator acts for the guild: its daily ceiling and its meter.
    acting: bool = False
    #: Show the model this many of the images, chosen at random, instead of
    #: the first :data:`MAX_IMAGES` (Zech, Oct 23: an established member's
    #: image post is checked on one image). The rest are named, not unseen.
    sampled_images: int | None = None
    #: Images loaded before the message was deleted (:func:`preload_images`),
    #: by attachment index: the CDN no longer serves a deleted message's files.
    preloaded_images: Mapping[int, bytes | None] | None = None
    #: The guild's policy (#241): its budget caps, its deadline and where a
    #: ring-only request goes. None: the classifier's own.
    limits: BudgetLimits | None = None
    deadline: float | None = None
    ring_only_backend: str = JEV
    #: Ask Haiku for the message's one-line description too (#378), in the
    #: same request: the report's line for a deletion. Jev is never asked.
    summarize: bool = False
    #: What the DM-request question is shown beside the message (#540): the
    #: message it replies to and where it was posted.
    dm_context: tuple[str, ...] = ()

    @property
    def others_material(self) -> bool:
        """The request carries other members' messages (a ring's context,
        candidates or stored ad): a refusal of it is not the author's."""
        return bool(
            self.ring_context
            or self.ring_candidates
            or (self.ring_ad is not None and self.ring_ad != self.content)
        )


@dataclass(slots=True)
class ClassifierResult:
    verdicts: dict[str, LabelVerdict] = field(default_factory=dict)
    backend: str | None = None
    model: str | None = None
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Decimal = Decimal("0")
    latency_ms: int | None = None
    #: How the request as a whole went: ``answered``, ``timeout``, ``error``,
    #: ``invalid_output``, ``budget``; ``not_needed`` when no label was.
    outcome: str = "not_needed"
    refused_by: str | None = None
    images: ImageCounts | None = None
    #: The message described in one line (:data:`SUMMARY_RULES`), cleaned by
    #: :func:`clean_summary`; None when not asked or not given. Never recorded
    #: with the decision: it goes to the incident only if the message is
    #: deleted.
    summary: str | None = None
    #: The images' bytes as loaded for the request, by attachment index, so a
    #: description can still be written once the message is gone. Kept in
    #: memory only.
    images_loaded: Mapping[int, bytes | None] | None = None

    def as_record(self) -> dict:
        return {
            "images": None if self.images is None else self.images.as_record(),
            "backend": self.backend,
            "model": self.model,
            "requests": self.requests,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": float(self.cost_usd),
            "latency_ms": self.latency_ms,
            "outcome": self.outcome,
            "refused_by": self.refused_by,
        }


def unknown_result(labels: Sequence[str], outcome: str, **values) -> ClassifierResult:
    return ClassifierResult(
        verdicts={label: LabelVerdict(label, outcome) for label in labels},
        outcome=outcome,
        **values,
    )


# ---------------------------------------------------------------------------
# Images: what Haiku sees of the message's attachments
# ---------------------------------------------------------------------------

_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def image_type(data: bytes) -> str | None:
    """The media type ``data`` really is, of the four the model reads, or None."""
    for magic, media_type in _MAGIC:
        if data.startswith(magic):
            return media_type
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class ImageTooLarge(Exception):
    """The image is over :data:`MAX_IMAGE_BYTES`; not loaded any further."""


#: ``(url, limit) -> the bytes``, raising when they cannot be had in full.
ImageFetcher = Callable[[str, int], Awaitable[bytes]]


async def fetch_image(url: str, limit: int) -> bytes:
    """The image at a Discord attachment URL, stopping past ``limit`` bytes.

    Only :data:`IMAGE_HOSTS` over https; no redirects, no retries.
    """
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in IMAGE_HOSTS:
        raise ValueError("not a Discord attachment URL")
    async with (
        httpx.AsyncClient(timeout=IMAGE_FETCH_SECONDS) as client,
        client.stream("GET", url) as response,
    ):
        response.raise_for_status()
        data = bytearray()
        async for chunk in response.aiter_bytes():
            data += chunk
            if len(data) > limit:
                raise ImageTooLarge
        return bytes(data)


@dataclass(frozen=True, slots=True)
class ImageCounts:
    """How many of the message's images Haiku saw; recorded with the result."""

    #: Shown to the model.
    sent: int = 0
    #: Of the first :data:`MAX_IMAGES`, those it could not see: too big, not
    #: loaded, or not an image after all. Any of these makes a "no" unknown.
    unseen: int = 0
    #: Images past :data:`MAX_IMAGES`, listed by name only.
    over_limit: int = 0
    #: Attachments that are not images (listed by name only).
    other_files: int = 0
    #: Shown a random sample; the images not chosen are named and are not
    #: unseen (a "no" stays a no).
    sampled: bool = False
    not_sampled: int = 0

    def as_record(self) -> dict:
        return {
            "sent": self.sent,
            "unseen": self.unseen,
            "over_limit": self.over_limit,
            "other_files": self.other_files,
            "sampled": self.sampled,
            "not_sampled": self.not_sampled,
        }


@dataclass(frozen=True, slots=True)
class LoadedImages:
    """The images to show the model, and a note for each image attachment."""

    contents: tuple[BinaryContent, ...] = ()
    #: Attachment index -> how the prompt describes it.
    notes: Mapping[int, str] = field(default_factory=dict)
    counts: ImageCounts = ImageCounts()
    #: Attachment index -> the bytes loaded for it (None: not loaded).
    loaded: Mapping[int, bytes | None] = field(default_factory=dict)


async def _load_one(item: Attachment, fetch: ImageFetcher) -> bytes | None:
    """One image's bytes, or None when it cannot be had in time."""
    if item.size is not None and item.size > MAX_IMAGE_BYTES:
        return None
    try:
        async with asyncio.timeout(IMAGE_FETCH_SECONDS):
            return await fetch(item.url or "", MAX_IMAGE_BYTES)
    except Exception as error:  # noqa: BLE001 — unseen, never a retry
        # The URL names the file; log only what went wrong.
        logger.info("Moderation classifier image not loaded: %s", type(error).__name__)
        return None


async def preload_images(
    attachments: Sequence[Attachment], fetch: ImageFetcher
) -> dict[int, bytes | None]:
    """The first :data:`MAX_IMAGES` images' bytes, by attachment index, for a
    message about to be deleted before its check (#310 re-review item 1)."""
    images = [(index, item) for index, item in enumerate(attachments) if item.is_image][
        :MAX_IMAGES
    ]
    loaded = await asyncio.gather(*(_load_one(item, fetch) for _, item in images))
    return {index: data for (index, _), data in zip(images, loaded, strict=True)}


async def load_images(
    attachments: Sequence[Attachment],
    fetch: ImageFetcher,
    *,
    sample: int | None = None,
    choose: Callable[[list, int], list] = random.sample,
    preloaded: Mapping[int, bytes | None] | None = None,
) -> LoadedImages:
    """The first :data:`MAX_IMAGES` images (or ``sample`` of them chosen at
    random), loaded in parallel and checked.

    An image is what its bytes say, not its name or declared type; one that
    cannot be loaded within :data:`IMAGE_FETCH_SECONDS` is unseen. An image
    left out of a sample is only named: not seen, and not unseen either.
    ``preloaded`` images (the message is gone) are not fetched again, and a
    sample is drawn from them only.
    """
    images = [(index, item) for index, item in enumerate(attachments) if item.is_image]
    notes: dict[int, str] = {}
    not_sampled = 0
    if sample is not None and len(images) > sample:
        pool = (
            images
            if preloaded is None
            else [(index, item) for index, item in images if index in preloaded]
        )
        chosen = {index for index, _ in choose(pool, min(sample, len(pool)))}
        shown = [(index, item) for index, item in images if index in chosen]
        for index, _ in images:
            if index not in chosen:
                notes[index] = "not shown: not sampled"
        not_sampled = len(images) - len(shown)
    else:
        shown = images[:MAX_IMAGES]
        notes = {
            index: "not shown: over the image limit" for index, _ in images[MAX_IMAGES:]
        }
    unseen = 0

    async def one(index: int, item: Attachment) -> bytes | None:
        if preloaded is not None and index in preloaded:
            return preloaded[index]
        return await _load_one(item, fetch)

    loaded = await asyncio.gather(*(one(index, item) for index, item in shown))
    by_index = {index: data for (index, _), data in zip(shown, loaded, strict=True)}
    contents = []
    for (index, _), data in zip(shown, loaded, strict=True):
        media_type = image_type(data) if data else None
        if media_type is None:
            notes[index] = "not shown: could not be loaded"
            unseen += 1
            continue
        contents.append(BinaryContent(data, media_type=media_type))
        notes[index] = f"shown as image {len(contents)}"
    return LoadedImages(
        contents=tuple(contents),
        notes=notes,
        counts=ImageCounts(
            sent=len(contents),
            unseen=unseen,
            over_limit=len(images) - len(shown) - not_sampled,
            other_files=len(attachments) - len(images),
            sampled=sample is not None,
            not_sampled=not_sampled,
        ),
        loaded=by_index,
    )


def unseen_is_unknown(
    verdicts: dict[str, LabelVerdict], counts: ImageCounts
) -> dict[str, LabelVerdict]:
    """A "no" on a Haiku label (``scam``, ``abuse``, ``bad_faith``) with an
    image unseen is unknown, not clean.

    A "yes" stands: what was seen is enough to act on.
    """
    if not counts.unseen:
        return verdicts
    return {
        label: LabelVerdict(label, UNSEEN_IMAGES, False, verdict.confidence)
        if label in HAIKU_LABELS and verdict.no
        else verdict
        for label, verdict in verdicts.items()
    }


# ---------------------------------------------------------------------------
# Haiku: one JSON reply for every label
# ---------------------------------------------------------------------------

HAIKU_INSTRUCTIONS = (
    Path(__file__).parent / "prompts" / "classifier_haiku_instructions.md"
).read_text(encoding="utf-8")

_QUESTION_TEXT = {
    SCAM: (
        "Is the MESSAGE a clear scam, phishing attempt, or malicious "
        "crypto/giveaway/nitro lure?"
    ),
    ABUSE: "Is the MESSAGE clearly targeted abusive or slur content?",
    EVENT_PROMOTION: (
        "Does the MESSAGE promote a specific hackathon, competition, bootcamp "
        "or similar event? It does when it names or links an event, pushes "
        "people to register or team up, or mentions prizes or a hosting "
        "university, even in a casual or friendly tone. Asking about "
        "hackathons, saying you went to one, or discussing events in general "
        "is not promotion."
    ),
}

_QUESTION_TEXT[PROMOTIONAL_SPAM] = (
    "Is the MESSAGE promotional spam: unsolicited advertising of a product, "
    "service, server, channel, job offer or the author's own work, posted "
    "to reach people rather than to take part? AUTHOR says who posted it "
    "and where else it was posted. A question, a bug report or a help "
    "request posted in two channels is not spam, however new the author."
)

_QUESTION_TEXT[BAD_FAITH] = (
    "Is the MESSAGE posted in bad faith, meaning it exists to extract "
    "something from its readers rather than to take part? Count it as bad "
    'faith when it has a money or profit pitch ("earn $X", "pay me a '
    'cut", investment returns), a hidden offer or an off-platform lure '
    'that only works because the details are withheld, MLM or "work from '
    'home" recruiting, phishing, or impersonation. A request to DM the '
    "author is not bad faith by itself, and neither is recruitment by itself. "
    "Count it as good faith when it is a genuine job post, a freelancer or "
    "developer advertising their own services, someone sharing their own "
    "project, server or tool, a misplaced cross-post, or a person asking for "
    "help. Weigh both readings, and when the intent is unclear answer no "
    "with a low confidence."
)

#: A server rule (#540): an unsolicited request to take things to DMs is not
#: allowed. The text gate only picks candidates; the model decides.
_QUESTION_TEXT[DM_REQUEST] = (
    "Is the DM_MESSAGE an unsolicited or unwanted request to take things to "
    "DMs? Answer yes when its author, unasked, tells the channel or people who "
    'did not ask to contact them to DM, PM or message them privately ("DM me '
    'if interested", "my DMs are open", recruiting, advertising, pitching '
    "services or a project). Answer no when the DM is solicited or plainly "
    "welcome in context: it answers someone who asked for help or asked to be "
    "contacted, arranges something with one person already in the "
    "conversation, or is teammates coordinating in their own thread; or when "
    "the message only talks about DMs, tells someone not to DM the author, or "
    "points to staff or modmail. CONTEXT says whether it is a reply and "
    "whether it is in a thread. When it is unclear, answer no."
)

_PARTICIPANT_TEXT = (
    Path(__file__).parent / "prompts" / "classifier_participant_text.md"
).read_text(encoding="utf-8")

#: How a deleted message is described for the report (#378), in the
#: classifier's request and in the separate one (:mod:`.summary`) alike.
SUMMARY_RULES = (
    Path(__file__).parent / "prompts" / "classifier_summary_rules.md"
).read_text(encoding="utf-8")
#: The longest description kept, in characters.
SUMMARY_CHARS = 240

_SUMMARY_TEXT = (
    "a string (not an answer object): one line of at most 200 characters "
    "describing the MESSAGE for a moderator who cannot see it. " + SUMMARY_RULES
)

_FENCE = re.compile(r"</?untrusted>", re.IGNORECASE)
#: A link, or anything shaped like a domain (``steamcommunnity.ru``,
#: ``discord.gg/abc``), in a description: defanged whatever the model did.
_LINKISH = re.compile(
    r"(?i)\b(?:[a-z][a-z0-9+.-]*://\S+|www\.\S+|(?:[a-z0-9-]+\.)+[a-z]{2,}\b\S*)"
)
_MASS_PING = re.compile(r"@(everyone|here)", re.IGNORECASE)


def defang(text: str) -> str:
    """Links and domains made unclickable (``a[.]b``), ``://`` broken, mass
    mentions broken: a description never re-broadcasts what it describes."""

    def inert(match: re.Match) -> str:
        return match.group(0).replace("://", "[://]").replace(".", "[.]")

    text = _LINKISH.sub(inert, text)
    # A dot the model already wrote as [.] stays as it is, never [[.]].
    text = text.replace("[[.]]", "[.]")
    return _MASS_PING.sub(lambda m: "@\u200b" + m.group(1), text)


def clean_summary(text) -> str | None:
    """A model's description as the report may show it: one line, bounded,
    defanged; None when there is nothing usable."""
    if not isinstance(text, str):
        return None
    line = " ".join(_FENCE.sub("", text).split())
    if not line:
        return None
    line = defang(line)
    if len(line) > SUMMARY_CHARS:
        line = line[: SUMMARY_CHARS - 1].rstrip() + "\u2026"
    return line


def _clip(text: str, limit: int) -> str:
    """``text`` in at most ``limit`` UTF-8 bytes, with the fence tags removed."""
    text = _FENCE.sub("", text or "")
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[: limit - 3].decode("utf-8", errors="ignore") + "…"


def _size(lines: Iterable[str]) -> int:
    return sum(len(line.encode("utf-8")) + 1 for line in lines)


#: The section titles :func:`haiku_prompt` may add after the budget is set.
_TITLE_BYTES = 200


def haiku_prompt(
    request: ClassifierRequest, notes: Mapping[int, str] | None = None
) -> str:
    """The user turn: the questions, then the untrusted material.

    ``notes`` say, per attachment index, whether the image is shown
    (:func:`load_images`).
    """
    lines = ["Questions (JSON key: question):"]
    for label in sorted(label for label in request.labels if label in _QUESTION_TEXT):
        lines.append(f'- "{label}": {_QUESTION_TEXT[label]}')
    participants = sorted(
        user_id for label in request.labels if (user_id := participant_of(label))
    )
    if participants:
        lines.append(
            '- "participants": an object with one entry per CANDIDATE id below, '
            "each answering: " + _PARTICIPANT_TEXT
        )
    summary_line = '- "summary": ' + _SUMMARY_TEXT
    if request.summarize:
        lines.append(summary_line)
    if PROMOTIONAL_SPAM in request.labels:
        # Haiku rates a new account's promo too (#478), so it gets the rules
        # Jev gets: a shared project or a greeting is a no.
        lines.append("\nThe promotional_spam question:\n\n" + PROMO_POLICY)
    if DM_REQUEST in request.labels:
        lines.append("\nThe dm_request question:\n\n" + DM_POLICY)
    # The MESSAGE is always the revision being judged; a follow-up's ring
    # questions are about the earlier AD, which gets its own block.
    material = ["MESSAGE:", _clip(request.content, MAX_MESSAGE_CHARS)]
    for index, item in enumerate(request.attachments[:MAX_ATTACHMENTS]):
        note = (notes or {}).get(index)
        material.append(
            f"Attachment {_clip(item.filename, 100)} "
            f"({_clip(item.content_type or 'unknown type', 100)}): "
            f"{_clip(item.url or '', 300)}" + (f" [{note}]" if note else "")
        )
    if PROMOTIONAL_SPAM in request.labels and request.promo_context:
        material.append("\n" + _promo_block(request))
    if DM_REQUEST in request.labels:
        material.append("\n" + _dm_block(request))
    if request.ring_ad is not None:
        material.append("\nAD (the event post the CANDIDATES may be promoting):")
        material.append(_clip(request.ring_ad, MAX_MESSAGE_CHARS))
    # What is left, in order: each candidate's name, their lines, then the
    # channel context, newest first. A candidate left out gets no answer,
    # which is unknown: never acted on.
    room = MAX_MATERIAL_BYTES - _size(material) - _TITLE_BYTES
    if request.summarize:
        # The description's question comes out of the context's share, so
        # the worst request stays as bounded as before (#378).
        room -= _size([summary_line])
    candidates = {c.user_id: c for c in request.ring_candidates}
    said: dict[str, list[str]] = {}
    for user_id in participants:
        candidate = candidates.get(user_id)
        header = (
            f"[{user_id}] {_clip(candidate.username if candidate else user_id, 100)}:"
        )
        if _size([header]) > room:
            break
        said[header] = []
        room -= _size([header])
    for header, user_id in zip(said, participants, strict=False):
        candidate = candidates.get(user_id)
        for line in candidate.messages if candidate else ():
            clipped = "  " + _clip(line, MAX_CONTEXT_LINE_CHARS)
            if _size([clipped]) > room:
                break
            said[header].append(clipped)
            room -= _size([clipped])
    context: list[str] = []
    for line in reversed(request.ring_context):
        clipped = _clip(line, MAX_CONTEXT_LINE_CHARS)
        if _size([clipped]) > room:
            break
        context.append(clipped)
        room -= _size([clipped])
    if context:
        material.append("\nCONTEXT (the channel, oldest first, for reference only):")
        material.extend(reversed(context))
    if said:
        material.append("\nCANDIDATES:")
        for header, lines_said in said.items():
            material.append(header)
            material.extend(lines_said)
    return (
        "\n".join(lines) + "\n\n<untrusted>\n" + "\n".join(material) + "\n</untrusted>"
    )


def _verdict_from(label: str, entry) -> LabelVerdict:
    if not isinstance(entry, dict):
        return LabelVerdict(label, INVALID_OUTPUT)
    answer = entry.get("answer")
    confidence = entry.get("confidence")
    if not isinstance(answer, bool):
        return LabelVerdict(label, INVALID_OUTPUT)
    if isinstance(confidence, bool) or not isinstance(confidence, int | float):
        return LabelVerdict(label, INVALID_OUTPUT)
    return settle(label, answer, max(0.0, min(1.0, float(confidence))))


_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)


def parse_haiku_reply(text: str, labels: frozenset[str]) -> dict[str, LabelVerdict]:
    """Every label's verdict from the reply; anything off-shape is invalid."""
    match = _JSON_OBJECT.search(text or "")
    try:
        data = json.loads(match.group(0)) if match else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return {label: LabelVerdict(label, INVALID_OUTPUT) for label in labels}
    participants = data.get("participants")
    verdicts = {}
    for label in labels:
        user_id = participant_of(label)
        if user_id is not None:
            entry = (
                participants.get(user_id) if isinstance(participants, dict) else None
            )
        else:
            entry = data.get(label)
        verdicts[label] = _verdict_from(label, entry)
    return verdicts


def parse_haiku_summary(text: str) -> str | None:
    """The reply's ``summary``, cleaned; None when absent or not a string."""
    match = _JSON_OBJECT.search(text or "")
    try:
        data = json.loads(match.group(0)) if match else None
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    return clean_summary(data.get("summary"))


def build_haiku_model() -> Model:
    """Claude Haiku 5.5 with no retries and the deadline as the HTTP timeout."""
    from anthropic import AsyncAnthropic
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.providers.anthropic import AnthropicProvider

    from smarter_dev.shared.model_router import anthropic_api_key

    client = AsyncAnthropic(
        api_key=anthropic_api_key(), max_retries=0, timeout=DEADLINE_SECONDS
    )
    return AnthropicModel(
        HAIKU_MODEL_ID, provider=AnthropicProvider(anthropic_client=client)
    )


HAIKU_SETTINGS = {
    "max_tokens": HAIKU_MAX_TOKENS,
    "timeout": DEADLINE_SECONDS,
    "anthropic_thinking": {"type": "adaptive"},
    "anthropic_effort": "low",
}


# ---------------------------------------------------------------------------
# Jev: the ring's yes/no questions in one request
# ---------------------------------------------------------------------------


class _RingVerdictsBase(BaseModel):
    """Whether the AD promotes an event, and which CANDIDATE accounts take part."""


#: The ad question when it is asked together with the participant questions:
#: the material then calls the message the AD.
COMBINED_POLICY = (
    AD_POLICY.replace("one Discord message", "one Discord message (the AD)").replace(
        "inside the MESSAGE", "inside the AD"
    )
    + "\n\nThe other questions are about CANDIDATE accounts.\n\n"
    + PARTICIPANT_POLICY
)


def build_combined_ring_model(
    candidates: Sequence[ParticipantCandidate],
) -> type[BaseModel]:
    fields = {
        AD_FIELD: (
            bool,
            Field(
                description=(
                    "Does the AD promote a specific hackathon, competition, "
                    "bootcamp or similar event?"
                )
            ),
        )
    }
    for index, candidate in enumerate(candidates):
        fields[participant_field_name(index)] = (
            bool,
            Field(description=participant_question(candidate)),
        )
    return create_model("RingVerdicts", __base__=_RingVerdictsBase, **fields)


def build_participants_model(
    candidates: Sequence[ParticipantCandidate],
) -> type[BaseModel]:
    from smarter_dev.bot.spam_ring import build_participant_verdict_model

    return build_participant_verdict_model(candidates)


#: The promotional-spam question as Jev is asked it (#407).
PROMO_POLICY = (
    Path(__file__).parent / "prompts" / "classifier_promo_policy.md"
).read_text(encoding="utf-8")

PROMO_FIELD = PROMOTIONAL_SPAM


def _promo_block(request: ClassifierRequest) -> str:
    lines = [_clip(line, MAX_CONTEXT_LINE_CHARS) for line in request.promo_context]
    return "AUTHOR (from the server's records):\n" + "\n".join(
        f"- {line}" for line in lines
    )


def _with_promo(
    shape: tuple[type[BaseModel], str, str, dict[str, str]],
    request: ClassifierRequest,
) -> tuple[type[BaseModel], str, str, dict[str, str]]:
    """The ring's request with the promotional-spam question added."""
    model, material, instructions, fields = shape
    return (
        create_model(
            "PromoVerdicts",
            __base__=model,
            **{
                PROMO_FIELD: (bool, Field(description=_QUESTION_TEXT[PROMOTIONAL_SPAM]))
            },
        ),
        material + "\n\n" + _promo_block(request),
        instructions + "\n\nThe promotional_spam question:\n\n" + PROMO_POLICY,
        {**fields, PROMO_FIELD: PROMOTIONAL_SPAM},
    )


class _PromoVerdictBase(BaseModel):
    """Whether one Discord MESSAGE is promotional spam."""


#: The DM-request question as Jev is asked it (#540).
DM_POLICY = (Path(__file__).parent / "prompts" / "classifier_dm_policy.md").read_text(
    encoding="utf-8"
)

DM_FIELD = DM_REQUEST


def _dm_block(request: ClassifierRequest, *, fenced: bool = False) -> str:
    """The message the DM question is about, and what it replies to. The
    replied-to text is another member's, so it is clipped like every other
    line (and, in Jev's request, fenced as untrusted)."""
    lines = [_clip(line, MAX_CONTEXT_LINE_CHARS) for line in request.dm_context]
    block = (
        "DM_MESSAGE:\n"
        + _clip(request.content, MAX_MESSAGE_CHARS)
        + "\n\nCONTEXT:\n"
        + "\n".join(f"- {line}" for line in lines)
    )
    return f"<untrusted>\n{block}\n</untrusted>" if fenced else block


class _DmVerdictBase(BaseModel):
    """Whether one Discord DM_MESSAGE is an unsolicited request to take things to DMs."""


def jev_request(
    request: ClassifierRequest,
) -> tuple[type[BaseModel], str, str, dict[str, str]]:
    """``(output type, material, instructions, field → label)`` for Jev: the
    ring's and the promotional-spam questions (#407), and the DM-request one
    (#540), alone or together."""
    if DM_REQUEST not in request.labels:
        return _jev_ring_and_promo(request)
    rest = replace(request, labels=request.labels - {DM_REQUEST})
    field = {
        DM_FIELD: (bool, Field(description=_QUESTION_TEXT[DM_REQUEST])),
    }
    if not rest.labels:
        return (
            create_model("DmVerdict", __base__=_DmVerdictBase, **field),
            _dm_block(request, fenced=True),
            DM_POLICY,
            {DM_FIELD: DM_REQUEST},
        )
    model, material, instructions, fields = _jev_ring_and_promo(rest)
    return (
        create_model("DmVerdicts", __base__=model, **field),
        material + "\n\n" + _dm_block(request, fenced=True),
        instructions + "\n\nThe dm_request question:\n\n" + DM_POLICY,
        {**fields, DM_FIELD: DM_REQUEST},
    )


def _jev_ring_and_promo(
    request: ClassifierRequest,
) -> tuple[type[BaseModel], str, str, dict[str, str]]:
    if PROMOTIONAL_SPAM not in request.labels:
        return _ring_jev_request(request)
    if not request.labels - {PROMOTIONAL_SPAM}:
        return (
            create_model(
                "PromoVerdict",
                __base__=_PromoVerdictBase,
                **{
                    PROMO_FIELD: (
                        bool,
                        Field(description=_QUESTION_TEXT[PROMOTIONAL_SPAM]),
                    )
                },
            ),
            "MESSAGE:\n"
            + _clip(request.content, MAX_MESSAGE_CHARS)
            + ("\n\n" + _promo_block(request) if request.promo_context else ""),
            PROMO_POLICY,
            {PROMO_FIELD: PROMOTIONAL_SPAM},
        )
    return _with_promo(_ring_jev_request(request), request)


def _ring_jev_request(
    request: ClassifierRequest,
) -> tuple[type[BaseModel], str, str, dict[str, str]]:
    """``(output type, material, instructions, field → label)`` for Jev.

    Three shapes: the ring's ad check alone (exactly the deployed one), the
    ad check with the participant questions, or participant questions alone
    (a follow-up).
    """
    candidates = [
        ParticipantCandidate(
            user_id=candidate.user_id,
            username=candidate.username,
            messages=tuple(
                _clip(line, MAX_CONTEXT_LINE_CHARS) for line in candidate.messages
            ),
        )
        for candidate in request.ring_candidates
        if participant_label(candidate.user_id) in request.labels
    ]
    fields = {
        participant_field_name(index): participant_label(candidate.user_id)
        for index, candidate in enumerate(candidates)
    }
    context = [_clip(line, MAX_CONTEXT_LINE_CHARS) for line in request.ring_context]
    ad = _clip(request.ring_ad or request.content, MAX_MESSAGE_CHARS)
    if EVENT_PROMOTION in request.labels and not candidates:
        return (
            build_ad_verdict_model(),
            "MESSAGE:\n" + ad,
            AD_POLICY,
            {AD_FIELD: EVENT_PROMOTION},
        )
    material = build_participant_material(context, ad, candidates)
    if EVENT_PROMOTION in request.labels:
        return (
            build_combined_ring_model(candidates),
            material,
            COMBINED_POLICY,
            {AD_FIELD: EVENT_PROMOTION, **fields},
        )
    return build_participants_model(candidates), material, PARTICIPANT_POLICY, fields


def build_jev_model() -> Model:
    """Jev with the TypeSafe SDK's own retries off."""
    import httpx2
    from pydantic_ai.models.typesafe import TypeSafeModel
    from pydantic_ai.providers.typesafe import TypeSafeProvider
    from typesafe_sdk import AsyncTypeSafeClient
    from typesafe_sdk._core.retry import RetryPolicy

    from smarter_dev.shared.credentials import require_credential

    client = AsyncTypeSafeClient(
        api_key=require_credential("typesafe"),
        retry=RetryPolicy(max_retries=0),
        timeout=DEADLINE_SECONDS,
        # Same as build_twopass_model: no brotli from this client.
        http_client=httpx2.AsyncClient(headers={"Accept-Encoding": "gzip, deflate"}),
    )
    return TypeSafeModel(
        JEV_MODEL_ID.removeprefix("typesafe:"),
        provider=TypeSafeProvider(typesafe_client=client),
    )


# ---------------------------------------------------------------------------
# The classifier
# ---------------------------------------------------------------------------


class ModerationClassifier:
    """Answers one :class:`ClassifierRequest` with at most one model request.

    ``haiku_model`` / ``jev_model`` are built on first use; tests pass
    stand-ins, and a stand-in for ``fetch_image``. Usage is metered into the
    ledger as ``moderation_shadow_classifier``, or ``moderation_classifier``
    for a guild the coordinator acts for.
    """

    def __init__(
        self,
        *,
        budget: ClassifierBudget | None = None,
        haiku_model: Model | Callable[[], Model] | None = None,
        jev_model: Model | Callable[[], Model] | None = None,
        deadline: float = DEADLINE_SECONDS,
        operation_type: str = METER_OPERATION,
        clock: Callable[[], float] = time.time,
        fetch_image: ImageFetcher = fetch_image,
        choose_images: Callable[[list, int], list] = random.sample,
    ) -> None:
        self.budget = budget or ClassifierBudget()
        self.fetch_image = fetch_image
        self.choose_images = choose_images
        self._haiku = haiku_model or build_haiku_model
        self._jev = jev_model or build_jev_model
        self.deadline = deadline
        self.operation_type = operation_type
        self._clock = clock

    def _model(self, backend: str) -> Model:
        attr = "_haiku" if backend == HAIKU else "_jev"
        model = getattr(self, attr)
        if not isinstance(model, Model):
            model = model()
            setattr(self, attr, model)
        return model

    def haiku_model(self) -> Model:
        """The Haiku this classifier asks: the deletion summaries use the same
        one (#378), never a second model id."""
        return self._model(HAIKU)

    async def preload(
        self, attachments: Sequence[Attachment]
    ) -> dict[int, bytes | None]:
        """:func:`preload_images` with this classifier's fetcher."""
        return await preload_images(attachments, self.fetch_image)

    def budget_refusal(
        self,
        guild_id: str,
        author_id: str | None,
        *,
        acting: bool = False,
        limits: BudgetLimits | None = None,
    ) -> str | None:
        """The budget cap a request would meet now (:meth:`ClassifierBudget.refusal`)."""
        return self.budget.refusal(
            guild_id, author_id, self._clock(), acting=acting, limits=limits
        )

    async def classify(self, request: ClassifierRequest) -> ClassifierResult:
        labels = sorted(request.labels)
        has_images = any(item.is_image for item in request.attachments)
        backend = choose_backend(
            request.labels, images=has_images, ring_only=request.ring_only_backend
        )
        if backend is None:
            return ClassifierResult()
        refused = self.budget.try_spend(
            request.guild_id,
            request.author_id if request.charge_author else None,
            self._clock(),
            acting=request.acting,
            limits=request.limits,
        )
        deadline = request.deadline or self.deadline
        if refused is not None:
            return unknown_result(labels, BUDGET, backend=backend, refused_by=refused)
        model_name = HAIKU_MODEL_ID if backend == HAIKU else JEV_MODEL_ID
        started = time.monotonic()
        result = ClassifierResult(backend=backend, model=model_name, requests=1)
        refused_with_others = False
        async with metered(
            ACTING_METER_OPERATION if request.acting else self.operation_type,
            guild_id=request.guild_id,
            channel_id=request.channel_id,
        ) as meter:
            try:
                model = meter.wrap(self._model(backend), model_name=model_name)
                async with asyncio.timeout(deadline):
                    if backend == HAIKU:
                        images = await load_images(
                            request.attachments,
                            self.fetch_image,
                            sample=request.sampled_images,
                            choose=self.choose_images,
                            preloaded=request.preloaded_images,
                        )
                        result.images = images.counts
                        result.images_loaded = images.loaded
                        verdicts, result.summary = await self._ask_haiku(
                            model, request, images, deadline
                        )
                    else:
                        verdicts = await self._ask_jev(model, request, deadline)
                result.verdicts = verdicts
                result.outcome = (
                    ANSWERED
                    if any(v.outcome != INVALID_OUTPUT for v in verdicts.values())
                    else INVALID_OUTPUT
                )
            except ContentFilterError as error:
                # The model declined to read the message: kept apart from an
                # error so moderators decide (the text is never logged).
                category = refusal_category(error)
                logger.warning(
                    "Moderation classifier (%s) refused a message (%s)",
                    backend,
                    category or "no category",
                )
                result.verdicts = {
                    label: LabelVerdict(label, REFUSED, detail=category)
                    for label in labels
                }
                result.outcome = REFUSED
                refused_with_others = request.others_material
            except Exception as error:  # noqa: BLE001 — unknown, never a retry
                outcome = TIMEOUT if _is_timeout(error) else ERROR
                if outcome == ERROR:
                    # The error can quote the message; log its type and frames.
                    log_exception(
                        logger,
                        "Moderation classifier (%s) failed",
                        backend,
                        level=logging.WARNING,
                    )
                result.verdicts = {
                    label: LabelVerdict(label, outcome) for label in labels
                }
                result.outcome = outcome
        result.latency_ms = int((time.monotonic() - started) * 1000)
        self._account(result, meter, model_name)
        if refused_with_others:
            await self._ask_again_alone(request, result)
        return result

    async def _ask_again_alone(
        self, request: ClassifierRequest, result: ClassifierResult
    ) -> None:
        """A refusal of a request that carried other members' messages is not
        the author's: the author's own labels are asked again without them.
        Only a refusal of that is theirs to answer for."""
        own = frozenset(
            label
            for label in request.labels
            if label != EVENT_PROMOTION and participant_of(label) is None
        )
        if not own:
            return
        again = await self.classify(
            replace(
                request,
                labels=own,
                ring_context=(),
                ring_ad=None,
                ring_candidates=(),
            )
        )
        result.verdicts.update(again.verdicts)
        result.outcome = again.outcome
        result.requests += again.requests
        result.input_tokens += again.input_tokens
        result.output_tokens += again.output_tokens
        result.cost_usd += again.cost_usd
        result.latency_ms = (result.latency_ms or 0) + (again.latency_ms or 0)
        if again.outcome == BUDGET:
            # Nothing was asked: the first request's images stay the record.
            result.refused_by = again.refused_by
            return
        result.images = again.images
        result.images_loaded = again.images_loaded
        result.summary = again.summary

    @staticmethod
    def _account(result: ClassifierResult, meter, model_name: str) -> None:
        cost = Decimal("0")
        for name, totals, requests in meter.stages():
            result.input_tokens += totals.input_tokens
            result.output_tokens += totals.output_tokens
            try:
                cost += calc_cost_by_request(name or model_name, totals, requests)
            except Exception:  # noqa: BLE001 — a missing price is not a failure
                log_exception(logger, "Could not price %s", name, level=logging.DEBUG)
        result.cost_usd = cost

    async def _ask_haiku(
        self,
        model: Model,
        request: ClassifierRequest,
        images: LoadedImages,
        deadline: float | None = None,
    ) -> tuple[dict[str, LabelVerdict], str | None]:
        """Every label's verdict, and the description when it was asked for."""
        agent = Agent(
            model, output_type=str, instructions=HAIKU_INSTRUCTIONS, retries=0
        )
        prompt = haiku_prompt(request, images.notes)
        run = await agent.run(
            [prompt, *images.contents] if images.contents else prompt,
            model_settings={**HAIKU_SETTINGS, "timeout": deadline or self.deadline},
            usage_limits=UsageLimits(request_limit=1),
        )
        raise_if_refused(run)
        verdicts = parse_haiku_reply(run.output, request.labels)
        summary = parse_haiku_summary(run.output) if request.summarize else None
        return unseen_is_unknown(verdicts, images.counts), summary

    async def _ask_jev(
        self, model: Model, request: ClassifierRequest, deadline: float | None = None
    ) -> dict[str, LabelVerdict]:
        output_type, material, instructions, fields = jev_request(request)
        agent = Agent(model, output_type=output_type, retries=0)
        run = await agent.run(
            material,
            instructions=instructions,
            model_settings={
                "timeout": deadline or self.deadline,
                "typesafe_boolean_threshold": JEV_BOOLEAN_THRESHOLD,
            },
            usage_limits=UsageLimits(request_limit=1),
        )
        raise_if_refused(run)
        answers = run.output.model_dump()
        details = run.response.provider_details or {}
        confidence = details.get("confidence") or {}
        verdicts = {}
        for name, label in fields.items():
            value = answers.get(name)
            conf = confidence.get(name)
            verdicts[label] = settle(
                label,
                value if isinstance(value, bool) else None,
                # A missing confidence is no confidence: not acted on.
                float(conf) if conf is not None else 0.0,
            )
        for label in request.labels - set(fields.values()):
            verdicts[label] = LabelVerdict(label, INVALID_OUTPUT)
        return verdicts
