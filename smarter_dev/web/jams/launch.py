"""Run Discord setup, and launch a jam when it starts.

There are two sets of Discord pieces. The shared set (category, channels,
role) is made when an administrator presses the button on the Code Jams page.
A jam's own pieces, its two showcase tags, are made when the jam starts: that
is its launch. A shared piece still missing then is made too.

The bot asks for due launches every half minute (:func:`launch_due_jams`). A
launch that fails keeps its reason on the jam and is tried again a minute
later, for as long as the jam is on. "Finish setup" on the jam's page runs the
same step by hand (:func:`set_up_jam`); once the jam has started, a run that
works is the launch.

A jam may have one launch message: a ``JamMessage`` with ``kind`` ``launch``,
written on the jam's form (:func:`save_launch_message`). It is a row like any
scheduled message, so it is claimed, posted, retried and shown the same way.
Two things differ. It is not claimed until ``launched_at`` is set
(:func:`smarter_dev.web.jams.store.claim_due_messages`), so it is never posted
before the jam's pieces exist. And its send time is the jam's start until the
launch, then the launch itself, so a launch that took hours of retries still
posts it instead of finding it too late to send.

The launch opens the showcase forum for new posts. The same poll closes it
again (:func:`close_idle_showcases`) once no jam in the guild is taking
entries: see "Closing the showcase forum" below.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from uuid import UUID

from sqlalchemy import delete
from sqlalchemy import exists
from sqlalchemy import func
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy import update
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from smarter_dev.web.discord_admin_client import DiscordAdminError
from smarter_dev.web.discord_admin_client import get_admin_discord_client
from smarter_dev.web.jams import store
from smarter_dev.web.jams.discord_setup import JamDiscordClient
from smarter_dev.web.jams.discord_setup import JamSetupReport
from smarter_dev.web.jams.discord_setup import ShowcaseClose
from smarter_dev.web.jams.discord_setup import close_showcase
from smarter_dev.web.jams.discord_setup import run_jam_setup
from smarter_dev.web.models import JAM_MESSAGE_LAUNCH
from smarter_dev.web.models import Jam
from smarter_dev.web.models import JamDiscordSetup
from smarter_dev.web.models import JamMessage

logger = logging.getLogger(__name__)

# A failed launch is tried again this long after the last try.
RETRY_EVERY = timedelta(minutes=1)

_ERROR_MAX = 500
_NO_TOKEN = "The Discord bot token is not configured."
_UNEXPECTED = "Setup stopped on an unexpected error. The web app's log has it."

# Where a jam is with its launch.
WAITING = "waiting"
DUE = "due"
FAILED = "failed"
LAUNCHED = "launched"
# Not launched, and over: nothing launches it now but "Finish setup".
MISSED = "missed"


class JamGone(Exception):
    """The jam was deleted before its setup could run."""


@dataclass(frozen=True)
class LaunchOutcome:
    """What one automatic launch try did."""

    jam_id: UUID
    guild_id: str
    error: str | None

    @property
    def ok(self) -> bool:
        return self.error is None


def has_started(jam: Jam, now: datetime) -> bool:
    return now >= store.as_utc(jam.starts_at)


def is_taking_entries(jam: Jam, now: datetime) -> bool:
    """Whether members can enter the jam now: started, and not yet closed."""
    return has_started(jam, now) and now <= store.as_utc(jam.submissions_close_at)


def launch_state(jam: Jam, now: datetime | None = None) -> str:
    """Where the jam is with its launch, as one of the names above."""
    now = now or datetime.now(UTC)
    if jam.launched_at is not None:
        return LAUNCHED
    if not has_started(jam, now):
        return WAITING
    if now > store.as_utc(jam.ends_at):
        return MISSED
    return FAILED if jam.launch_error else DUE


def _client() -> JamDiscordClient | None:
    try:
        return get_admin_discord_client()
    except DiscordAdminError:
        return None


def _no_token_report() -> JamSetupReport:
    report = JamSetupReport()
    report.errors.append(_NO_TOKEN)
    return report


def _error_text(report: JamSetupReport) -> str:
    return " ".join(error.rstrip(".") + "." for error in report.errors)[:_ERROR_MAX]


def _record_try(jam: Jam, report: JamSetupReport, now: datetime) -> bool:
    """Keep the result of a setup run on a jam that has started.

    Returns whether this run launched the jam.
    """
    if jam.launched_at is not None or not has_started(jam, now):
        return False
    jam.launch_tried_at = now
    if not report.ok:
        jam.launch_error = _error_text(report)
        return False
    jam.launched_at = now
    jam.launch_error = None
    return True


async def _release_launch_message(
    session: AsyncSession, jam: Jam, now: datetime
) -> None:
    """Make the launch message due from the launch, not from the start.

    A message more than ``MAX_SEND_DELAY`` past its send time is not posted.
    Counted from the start, a launch that failed for that long would lose its
    message. A jam that is already over keeps the old send time, so a launch
    made by hand long afterwards does not announce a jam that has ended.
    """
    if now > store.as_utc(jam.ends_at):
        return
    await session.execute(
        update(JamMessage)
        .where(
            JamMessage.jam_id == jam.id,
            JamMessage.kind == JAM_MESSAGE_LAUNCH,
            JamMessage.status == "pending",
        )
        .values(send_at=now)
        .execution_options(synchronize_session=False)
    )


async def set_up_shared(session: AsyncSession, guild_id: str) -> JamSetupReport:
    """Make whichever shared pieces the guild is missing, and save their ids."""
    client = _client()
    if client is None:
        return _no_token_report()
    # One setup run per guild at a time. A second run waits, then reads what
    # the first one made and finds nothing left to create.
    async with store.guild_lock(session, guild_id):
        setup = await store.get_or_create_setup(session, guild_id)
        try:
            report = await run_jam_setup(client, setup)
        finally:
            # Ids recorded before a failure are kept, so the next run does
            # not create those pieces a second time.
            await session.commit()
    return report


async def set_up_jam(
    session: AsyncSession,
    jam: Jam,
    now: datetime | None = None,
    *,
    only_if_due: bool = False,
) -> JamSetupReport | None:
    """Make the jam's tags and any shared piece still missing.

    Once the jam has started, the result is kept as its launch: a run with
    nothing left to do sets ``launched_at``, and a run with errors leaves the
    reason in ``launch_error``. ``only_if_due`` is for the automatic launch:
    the jam is read again under the guild's lock, and ``None`` is returned
    without touching Discord if another request launched or tried it first.
    Raises :class:`JamGone` if the jam was deleted meanwhile.
    """
    client = _client()
    async with store.guild_lock(session, jam.guild_id):
        try:
            await session.refresh(jam)
        except InvalidRequestError:
            # Deleted since it was loaded. The rollback also frees the lock.
            await session.rollback()
            raise JamGone from None
        now = now or datetime.now(UTC)
        if only_if_due and not _is_due(jam, now):
            await session.commit()
            return None
        if client is None:
            report = _no_token_report()
            _record_try(jam, report, now)
            await session.commit()
            return report
        setup = await store.get_or_create_setup(session, jam.guild_id)
        try:
            report = await run_jam_setup(
                client, setup, jam, open_showcase=is_taking_entries(jam, now)
            )
            # In the same transaction as ``launched_at``: the message is
            # released once, by whichever run launched the jam.
            if _record_try(jam, report, now):
                await _release_launch_message(session, jam, now)
        finally:
            # Ids recorded before a failure are kept, so the next run does
            # not create those pieces a second time.
            await session.commit()
    return report


def _is_due(jam: Jam, now: datetime) -> bool:
    """Whether the automatic launch should try this jam now."""
    if launch_state(jam, now) not in (DUE, FAILED):
        return False
    tried = jam.launch_tried_at
    return tried is None or now - store.as_utc(tried) >= RETRY_EVERY


async def launch_due_jams(
    session: AsyncSession, now: datetime | None = None
) -> list[LaunchOutcome]:
    """Launch every jam that has started and is not launched yet.

    Safe to call as often as the bot likes: a jam is tried at most once per
    :data:`RETRY_EVERY`, and a launched jam is never tried again.
    """
    now = now or datetime.now(UTC)
    result = await session.execute(
        select(Jam.id)
        .where(
            Jam.launched_at.is_(None),
            Jam.starts_at <= now,
            # A jam that ended unlaunched is never launched from here, so it
            # is not read again on every poll. Same end as ``Jam.ends_at``.
            func.coalesce(Jam.winners_at, Jam.voting_ends_at, Jam.submissions_close_at)
            >= now,
            or_(
                Jam.launch_tried_at.is_(None),
                Jam.launch_tried_at <= now - RETRY_EVERY,
            ),
        )
        .order_by(Jam.starts_at, Jam.id)
    )
    outcomes: list[LaunchOutcome] = []
    for jam_id in list(result.scalars()):
        outcome = await _launch(session, jam_id, now)
        if outcome is not None:
            outcomes.append(outcome)
    return outcomes


async def _launch(
    session: AsyncSession, jam_id: UUID, now: datetime
) -> LaunchOutcome | None:
    jam = await session.get(Jam, jam_id, populate_existing=True)
    if jam is None or not _is_due(jam, now):
        return None
    guild_id = jam.guild_id
    try:
        report = await set_up_jam(session, jam, now, only_if_due=True)
    except JamGone:
        return None
    except Exception:  # noqa: BLE001 - one jam's failure never stops the others
        logger.exception("jam %s: launch stopped on an unexpected error", jam_id)
        await session.rollback()
        await _record_unexpected(session, jam_id, guild_id, now)
        return LaunchOutcome(jam_id=jam_id, guild_id=guild_id, error=_UNEXPECTED)
    if report is None:
        return None
    if report.ok:
        logger.info("jam %s launched", jam_id)
        return LaunchOutcome(jam_id=jam_id, guild_id=guild_id, error=None)
    error = _error_text(report)
    logger.warning("jam %s: launch failed: %s", jam_id, error)
    return LaunchOutcome(jam_id=jam_id, guild_id=guild_id, error=error)


async def _record_unexpected(
    session: AsyncSession, jam_id: UUID, guild_id: str, now: datetime
) -> None:
    """Note a try that raised, so it waits its turn like any failed try.

    Under the guild's lock, and never over the result of a later try: a
    Finish setup that ran since then knows more than this does.
    """
    try:
        async with store.guild_lock(session, guild_id):
            jam = await session.get(Jam, jam_id, populate_existing=True)
            if jam is not None and jam.launched_at is None:
                tried = jam.launch_tried_at
                if tried is None or store.as_utc(tried) <= now:
                    jam.launch_tried_at = now
                    jam.launch_error = _UNEXPECTED
            await session.commit()
    except Exception:  # noqa: BLE001 - the next poll tries the launch again anyway
        logger.exception("jam %s: could not record the failed launch", jam_id)
        await session.rollback()


# -- Closing the showcase forum -----------------------------------------------
#
# The launch opens the showcase forum for new posts; this closes it when the
# last jam taking entries in the guild passes its submission deadline. It
# denies @everyone "Create Posts" there and changes nothing else.
#
# It is done once per deadline. ``showcase_closed_at`` on each jam says it was
# done for that jam, so an administrator who opens the forum afterwards is not
# overruled on the next poll. Only a jam that launched counts, so nothing is
# closed in a guild this code never launched a jam in. A try that fails is
# logged and made again ``CLOSE_RETRY_EVERY`` later; it never touches the
# launches, the messages or the bot's other work.
#
# It runs here, in the web app, and not in the bot, so that it holds the same
# guild lock as a launch: a forum is never closed after another jam's launch
# has opened it.

# A failed try at closing the forum is made again this long after it.
CLOSE_RETRY_EVERY = timedelta(minutes=5)

_CLOSE_UNEXPECTED = (
    "Closing the showcase forum stopped on an unexpected error. "
    "The web app's log has it."
)


@dataclass(frozen=True)
class ShowcaseOutcome:
    """What one try at closing a guild's showcase forum did."""

    guild_id: str
    # Whether Discord was changed. False when the forum was already closed
    # or is not there, and when the try failed.
    changed: bool
    error: str | None

    @property
    def ok(self) -> bool:
        return self.error is None


def _awaits_close(jam: Jam, now: datetime) -> bool:
    """Whether the forum is still to be closed after this jam."""
    return (
        jam.launched_at is not None
        and jam.showcase_closed_at is None
        and now > store.as_utc(jam.submissions_close_at)
    )


def _close_is_due(jam: Jam, now: datetime) -> bool:
    tried = jam.showcase_close_tried_at
    return tried is None or now - store.as_utc(tried) >= CLOSE_RETRY_EVERY


async def close_idle_showcases(
    session: AsyncSession, now: datetime | None = None
) -> list[ShowcaseOutcome]:
    """Close the showcase forum of each guild whose jams all stopped taking entries.

    Safe to call as often as the bot likes, and never raises: closing is done
    once per deadline and a failed try at most once per
    :data:`CLOSE_RETRY_EVERY`. With ``now`` left out, each guild is judged by
    the clock as it is once its lock is held.
    """
    outcomes: list[ShowcaseOutcome] = []
    try:
        guild_ids = await _guilds_to_close(session, now or datetime.now(UTC))
    except Exception:  # noqa: BLE001 - tried again on the next poll
        logger.exception("could not look for showcase forums to close")
        await _roll_back(session)
        return outcomes
    for guild_id in guild_ids:
        try:
            outcome = await _close_showcase(session, guild_id, now)
        except Exception:  # noqa: BLE001 - one guild's failure never stops the others
            logger.exception("guild %s: closing the showcase forum failed", guild_id)
            await _roll_back(session)
            continue
        if outcome is None:
            continue
        outcomes.append(outcome)
        if outcome.error:
            logger.warning("guild %s: %s", guild_id, outcome.error)
        elif outcome.changed:
            logger.info("guild %s: showcase forum closed for new posts", guild_id)
    return outcomes


async def _roll_back(session: AsyncSession) -> None:
    try:
        await session.rollback()
    except Exception:  # noqa: BLE001 - the request is over either way
        logger.exception("could not roll back after a failed showcase close")


async def _guilds_to_close(session: AsyncSession, now: datetime) -> list[str]:
    """The guilds with a deadline passed, nothing taking entries, and a try due."""
    taking_entries = (Jam.starts_at <= now) & (Jam.submissions_close_at >= now)
    # A jam taking entries again, because its dates were moved, starts over:
    # the forum is closed when its new deadline passes.
    await session.execute(
        update(Jam)
        .where(
            taking_entries,
            or_(
                Jam.showcase_closed_at.is_not(None),
                Jam.showcase_close_tried_at.is_not(None),
            ),
        )
        .values(showcase_closed_at=None, showcase_close_tried_at=None)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    other = aliased(Jam)
    result = await session.execute(
        select(Jam.guild_id)
        .where(
            Jam.launched_at.is_not(None),
            Jam.showcase_closed_at.is_(None),
            Jam.submissions_close_at < now,
            or_(
                Jam.showcase_close_tried_at.is_(None),
                Jam.showcase_close_tried_at <= now - CLOSE_RETRY_EVERY,
            ),
            # Not read on every poll while another jam keeps the forum open.
            ~exists().where(
                other.guild_id == Jam.guild_id,
                other.starts_at <= now,
                other.submissions_close_at >= now,
            ),
        )
        .distinct()
        .order_by(Jam.guild_id)
    )
    return list(result.scalars())


async def _close_showcase(
    session: AsyncSession, guild_id: str, now: datetime | None
) -> ShowcaseOutcome | None:
    """Close one guild's forum if that is still due once its lock is held."""
    async with store.guild_lock(session, guild_id):
        try:
            # After the wait for the lock: a launch that held it may have
            # opened the forum for a jam that started meanwhile.
            now = now or datetime.now(UTC)
            result = await session.execute(
                select(Jam)
                .where(Jam.guild_id == guild_id)
                .execution_options(populate_existing=True)
            )
            jams = list(result.scalars())
            waiting = [jam for jam in jams if _awaits_close(jam, now)]
            if (
                not waiting
                # A started jam keeps the forum open whether or not it has
                # launched yet: its launch is about to open it.
                or any(is_taking_entries(jam, now) for jam in jams)
                or not any(_close_is_due(jam, now) for jam in waiting)
            ):
                return None
            closed = await _try_close(await store.get_setup(session, guild_id))
            for jam in waiting:
                jam.showcase_close_tried_at = now
                if closed.error is None:
                    jam.showcase_closed_at = now
        finally:
            await session.commit()
    return ShowcaseOutcome(
        guild_id=guild_id, changed=closed.changed, error=closed.error
    )


async def _try_close(setup: JamDiscordSetup | None) -> ShowcaseClose:
    if setup is None or not setup.showcase_channel_id:
        # No forum, so nothing to close and nothing to ask Discord.
        return ShowcaseClose()
    client = _client()
    if client is None:
        return ShowcaseClose(error=_NO_TOKEN)
    try:
        return await close_showcase(client, setup)
    except Exception:  # noqa: BLE001 - recorded as a failed try, made again later
        logger.exception("guild %s: closing the showcase forum", setup.guild_id)
        return ShowcaseClose(error=_CLOSE_UNEXPECTED)


# -- The launch message -------------------------------------------------------

LAUNCH_CHANNEL_KEY = "news"
_CREATED_BY = "admin"

# Why a launch message on the jam form was not saved.
ALREADY_SENT = "already_sent"
ALREADY_LAUNCHED = "already_launched"
CHANGED = "changed"


async def get_launch_message(session: AsyncSession, jam_id: UUID) -> JamMessage | None:
    result = await session.execute(
        select(JamMessage)
        .where(JamMessage.jam_id == jam_id, JamMessage.kind == JAM_MESSAGE_LAUNCH)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def delete_launch_message(session: AsyncSession, message: JamMessage) -> bool:
    """Delete a launch message that has not been posted. False if it has.

    Decided by the database on the state this request saw: one the bot
    claimed a moment ago is being posted and stays, so the jam's page never
    says it launched without a message it did post.
    """
    seen = message.status
    if seen not in ("pending", "failed"):
        return False
    result = await session.execute(
        delete(JamMessage)
        .where(JamMessage.id == message.id, JamMessage.status == seen)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return result.rowcount == 1


def launch_message_is_editable(jam: Jam, message: JamMessage | None) -> bool:
    """Whether the jam form may still write the launch message.

    Not once it is posted or being posted, and not once the jam has launched
    without one: a message added then would post at once, which is what a
    scheduled message is for.
    """
    if message is None:
        return jam.launched_at is None
    return message.status in ("pending", "failed")


async def save_launch_message(
    session: AsyncSession, jam: Jam, content: str, now: datetime | None = None
) -> str | None:
    """Write the jam form's launch message. Returns why not, or ``None``.

    Empty ``content`` means no message: one not yet posted is deleted. Until
    the jam launches the message's send time is the jam's start, so call this
    after every change to the start. Call it under the guild's lock; it
    commits.
    """
    now = now or datetime.now(UTC)
    message = await get_launch_message(session, jam.id)
    if message is None:
        if content and jam.launched_at is not None:
            await session.commit()
            return ALREADY_LAUNCHED
        if content:
            session.add(
                JamMessage(
                    jam_id=jam.id,
                    kind=JAM_MESSAGE_LAUNCH,
                    channel_key=LAUNCH_CHANNEL_KEY,
                    content=content,
                    send_at=jam.starts_at,
                    mention_role=True,
                    created_by=_CREATED_BY,
                )
            )
        await session.commit()
        return None

    seen = message.status
    if seen not in ("pending", "failed"):
        await session.commit()
        return None if content == message.content else ALREADY_SENT
    if not content:
        # Decided by the database, like an edit: a message the bot claimed a
        # moment ago is being posted and is not deleted from under it.
        result = await session.execute(
            delete(JamMessage)
            .where(JamMessage.id == message.id, JamMessage.status == seen)
            .execution_options(synchronize_session=False)
        )
        await session.commit()
        return None if result.rowcount == 1 else CHANGED

    changes: dict[str, object] = {}
    if content != message.content:
        changes["content"] = content
        if seen == "failed":
            # Saving a failed message queues it again; due now, or it would
            # fail again as too late.
            changes["send_at"] = now
    if jam.launched_at is None and seen == "pending":
        if store.as_utc(message.send_at) != store.as_utc(jam.starts_at):
            changes["send_at"] = jam.starts_at
    if not changes:
        await session.commit()
        return None
    saved = await store.save_message_edit(session, message, changes)
    return None if saved else CHANGED
