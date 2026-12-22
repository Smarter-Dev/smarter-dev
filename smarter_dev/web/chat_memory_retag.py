"""Rewrite stored chat-agent memory into the member tag form, once (#104).

Before #104 the agent named people as ``username (id N)``; now it writes
``<N:username>`` so the public page can mask them. This converts what is
already stored, for every guild: the memory, behavior, personality and facts blocks
plus every pending note, file path and file body. A ``<@N>`` mention becomes a tag too when its name is
known, from an old-form or tagged reference to the same id in the same text or
from the username that id started a conversation under in the guild; one
whose name is not known is left as it is. Tags already there, id-less ones
included, are never touched and none is invented, so a second run converts
nothing. Plain text rewrite, no model call.

A rewrite can change a column's length. When any column of a guild would go
over its cap, the guild is refused whole and left as it was, never truncated.

Applying writes each guild in its own transaction, under the lock the dream
and the admin purge share, and records a memory revision as the dream does,
so the admin page's history shows the rewrite. ``last_dream_at`` is left as
it was. Only counts are reported, never the text.

The admin chat-memory page tags one name by hand the same way
(:func:`tag_name_in_blocks`, #105): a bare name the agent wrote that the page
hides a block for becomes a tag in the blocks and files. Each changed file
advances its own revision. A path conflict or overflow refuses the whole guild.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from smarter_dev.shared.member_tags import MAX_TAG_NAME_CHARS
from smarter_dev.shared.member_tags import names_outside_tags
from smarter_dev.shared.member_tags import referenced_members
from smarter_dev.shared.member_tags import retag
from smarter_dev.shared.member_tags import tag_name
from smarter_dev.web.chat_agent_public import member_names
from smarter_dev.web.crud import lock_guild_memory
from smarter_dev.web.crud import prune_memory_revisions
from smarter_dev.web.crud import record_memory_revision
from smarter_dev.web.models import MAX_BEHAVIOR_CHARS
from smarter_dev.web.models import MAX_FACTS_CHARS
from smarter_dev.web.models import MAX_MEMORY_BLOB_CHARS
from smarter_dev.web.models import MAX_MEMORY_NOTE_CHARS
from smarter_dev.web.models import MAX_PERSONALITY_CHARS
from smarter_dev.web.models import ChatAgentEngagement
from smarter_dev.web.models import ChatAgentGuildMemory
from smarter_dev.web.models import ChatAgentMemoryNote
from smarter_dev.web.models import ProactiveFile
from smarter_dev.web.privacy_gate import OptOutGate
from smarter_dev.web.proactive_files import InvalidFile
from smarter_dev.web.proactive_files import file_gate
from smarter_dev.web.proactive_files import guild_files
from smarter_dev.web.proactive_files import normalize_path
from smarter_dev.web.proactive_files import validate_content
from smarter_dev.web.proactive_files import validate_paths

RETAG_MODEL_NAME = "retag (#104)"
# Each memory column and its cap; notes share one cap.
BLOCK_LIMITS = {
    "content": MAX_MEMORY_BLOB_CHARS,
    "behavior": MAX_BEHAVIOR_CHARS,
    "personality": MAX_PERSONALITY_CHARS,
    "facts": MAX_FACTS_CHARS,
}
NOTES = "notes"


def retag_text(text: str, engagement_names: dict[str, str]) -> tuple[str, int]:
    """:func:`retag` with mentions resolved from ``text`` itself first, then
    from the guild's engagement usernames."""
    names = dict(engagement_names)
    names.update(
        (ref.user_id, ref.username)
        for ref in referenced_members(text)
        if ref.user_id and ref.username
    )
    return retag(text, names)


@dataclass
class GuildRetag:
    """One guild's rewrite: counts per column, and whether it may be written."""

    guild_id: str
    converted: dict[str, int] = field(default_factory=dict)
    # Known members still named outside a tag after the rewrite, per column.
    untagged: dict[str, int] = field(default_factory=dict)
    # Columns that would go over their cap; any refuses the guild.
    over_cap: list[str] = field(default_factory=list)
    blocks: dict[str, str] = field(default_factory=dict)
    notes: dict[object, str] = field(default_factory=dict)
    files: dict[object, tuple[str, str]] = field(default_factory=dict, repr=False)
    file_refused: bool = False

    @property
    def total(self) -> int:
        return sum(self.converted.values())

    @property
    def refused(self) -> bool:
        return bool(self.over_cap) or self.file_refused


async def _engagement_names(session: AsyncSession, guild_id: str) -> dict[str, str]:
    result = await session.execute(
        select(
            ChatAgentEngagement.activation_user_id,
            ChatAgentEngagement.activation_username,
        )
        .where(ChatAgentEngagement.guild_id == guild_id)
        .order_by(ChatAgentEngagement.started_at)
    )
    # The latest username an id went by wins.
    return {user_id: name for user_id, name in result if user_id and name}


def _retag_preserves_privacy(
    before: str, after: str, gate: OptOutGate, names: frozenset[str]
) -> bool:
    """Compare one path or corresponding file lines, allowing tag syntax to change."""

    def members(text: str) -> set[str]:
        # A whole digit run covers bare IDs, mentions, old references and tags.
        # Keep id-less names separate from IDs, including numeric usernames.
        hits = {uid for uid in re.findall(r"[0-9]+", text) if gate.is_opted_out(uid)}
        for ref in referenced_members(text):
            if (
                ref.user_id is None
                and ref.username
                and ref.username.casefold() in names
            ):
                hits.add("name:" + ref.username.casefold())
        return hits

    original = before.splitlines(keepends=True)
    rewritten = after.splitlines(keepends=True)
    if len(original) != len(rewritten):
        return False
    for old, new in zip(original, rewritten, strict=True):
        if old == new:
            continue
        # Neither reveal a protected line nor add a person to an already
        # protected one. References elsewhere in the file cannot authorize it.
        if gate.carries_blocked_member(old, names) != gate.carries_blocked_member(
            new, names
        ):
            return False
        if not members(new) <= members(old):
            return False
    return True


async def _retag_files(
    session: AsyncSession,
    guild_id: str,
    memory: ChatAgentGuildMemory | None,
    rows: list[ProactiveFile],
    rewrite: Callable[[str], tuple[str, int]],
    changes: dict[object, tuple[str, str]],
    counts: dict[str, int],
) -> bool:
    """Plan both fields together. A collision or new opt-out hit refuses the guild."""
    if not rows:
        return True
    gate, names = await file_gate(session, guild_id, memory, rows)
    paths = []
    originals = {row.path for row in rows}
    counts["files"] = 0
    try:
        for row in rows:
            path, path_count = rewrite(row.path)
            content, content_count = rewrite(row.content)
            path = normalize_path(path)
            validate_content(content)
            paths.append(path)
            if path_count or content_count:
                if path != row.path and (
                    path in originals
                    or path.count("/") != row.path.count("/")
                    or not _retag_preserves_privacy(row.path, path, gate, names)
                ):
                    return False
                if content != row.content and not _retag_preserves_privacy(
                    row.content, content, gate, names
                ):
                    return False
                counts["files"] += path_count + content_count
                changes[row.id] = (path, content)
        validate_paths(paths)
    except InvalidFile:
        return False
    return True


def _apply_files(
    rows: list[ProactiveFile], changes: dict[object, tuple[str, str]]
) -> None:
    for row in rows:
        if row.id in changes:
            row.path, row.content = changes[row.id]
            row.revision += 1


async def plan_guild(session: AsyncSession, guild_id: str) -> GuildRetag:
    """What rewriting ``guild_id`` would change; writes nothing."""
    plan = GuildRetag(guild_id=guild_id)
    memory = (
        await session.execute(
            select(ChatAgentGuildMemory).where(
                ChatAgentGuildMemory.guild_id == guild_id
            )
        )
    ).scalar_one_or_none()
    notes = (
        await session.scalars(
            select(ChatAgentMemoryNote).where(ChatAgentMemoryNote.guild_id == guild_id)
        )
    ).all()
    engagement_names = await _engagement_names(session, guild_id)

    stored = {
        column: (getattr(memory, column) or "") if memory is not None else ""
        for column in BLOCK_LIMITS
    }
    rewritten: dict[str, str] = {}
    for column, text in stored.items():
        new, count = retag_text(text, engagement_names)
        plan.converted[column] = count
        rewritten[column] = new
        if count:
            plan.blocks[column] = new
        if len(new) > BLOCK_LIMITS[column]:
            plan.over_cap.append(column)
    plan.converted[NOTES] = 0
    for note in notes:
        new, count = retag_text(note.content, engagement_names)
        plan.converted[NOTES] += count
        if count:
            plan.notes[note.id] = new
        if len(new) > MAX_MEMORY_NOTE_CHARS and NOTES not in plan.over_cap:
            plan.over_cap.append(NOTES)

    files = await guild_files(session, guild_id)
    plan.file_refused = not await _retag_files(
        session, guild_id, memory, files, lambda text: retag_text(text, engagement_names),
        plan.files, plan.converted,
    )
    known = member_names(
        *rewritten.values(),
        *(plan.notes.get(note.id, note.content) for note in notes),
        usernames=engagement_names.values(),
    )
    for column, text in rewritten.items():
        plan.untagged[column] = len(names_outside_tags(text, known))
    plan.untagged[NOTES] = sum(
        len(names_outside_tags(plan.notes.get(note.id, note.content), known))
        for note in notes
    )
    if files:
        plan.untagged["files"] = sum(
            len(names_outside_tags(text, known))
            for row in files for text in plan.files.get(row.id, (row.path, row.content))
        )
    return plan


async def apply_guild(session: AsyncSession, guild_id: str) -> GuildRetag:
    """Rewrite ``guild_id`` and commit, unless it is refused or unchanged.

    Planned under the guild's memory lock, so a dream or purge cannot change
    the blocks between the read and the write. The caller's session must have
    no transaction open on another guild.
    """
    await lock_guild_memory(session, guild_id)
    plan = await plan_guild(session, guild_id)
    if plan.refused or plan.total == 0:
        await session.rollback()
        return plan
    if plan.blocks:
        memory = (
            await session.execute(
                select(ChatAgentGuildMemory).where(
                    ChatAgentGuildMemory.guild_id == guild_id
                )
            )
        ).scalar_one()
        for column, text in plan.blocks.items():
            setattr(memory, column, text)
        memory.revision += 1
        await record_memory_revision(
            session,
            guild_id=guild_id,
            content=memory.content,
            behavior=memory.behavior or "",
            personality=memory.personality or "",
            facts=memory.facts or "",
            revision=memory.revision,
            notes_consumed=0,
            model_name=RETAG_MODEL_NAME,
        )
        await prune_memory_revisions(session, guild_id)
    if plan.notes:
        for note in (
            await session.scalars(
                select(ChatAgentMemoryNote).where(
                    ChatAgentMemoryNote.id.in_(list(plan.notes))
                )
            )
        ).all():
            note.content = plan.notes[note.id]
    if plan.files:
        _apply_files(await guild_files(session, guild_id), plan.files)
    await session.commit()
    return plan


async def guild_ids(session: AsyncSession) -> list[str]:
    """Every guild with a memory row, a file or a pending note."""
    with_memory = (await session.scalars(select(ChatAgentGuildMemory.guild_id))).all()
    with_notes = (
        await session.scalars(select(ChatAgentMemoryNote.guild_id).distinct())
    ).all()
    with_files = (await session.scalars(select(ProactiveFile.guild_id).distinct())).all()
    return sorted({*with_memory, *with_notes, *with_files})


# -- tagging one name by hand (#105) -------------------------------------------

ADMIN_TAG_MODEL_NAME = "admin tag (#105)"
# A Discord id, as the purge contract spells it.
_SNOWFLAKE = re.compile(r"[0-9]{15,22}")
# What may not sit in a tag's name; an id-less tag cannot hold a colon either.
_NOT_IN_TAG = re.compile(r"[<>\n\r]")
MIN_TAG_NAME_CHARS = 2


def tag_request_problem(username: str, user_id: str) -> str | None:
    """Why the admin's "tag this name" form cannot be applied, or ``None``."""
    if len(username) < MIN_TAG_NAME_CHARS:
        return f"Enter a name of at least {MIN_TAG_NAME_CHARS} characters."
    if len(username) > MAX_TAG_NAME_CHARS:
        return f"A name can be at most {MAX_TAG_NAME_CHARS} characters."
    if _NOT_IN_TAG.search(username):
        return "A name cannot hold < or > or a line break."
    if user_id and not _SNOWFLAKE.fullmatch(user_id):
        return "A Discord id is 15 to 22 digits."
    if not user_id and ":" in username:
        return "A name with a colon needs a Discord id."
    return None


@dataclass
class NameTagging:
    """What tagging one name in a guild's three blocks did."""

    tagged: dict[str, int] = field(default_factory=dict)
    # Columns that would go over their cap; any refuses the whole change.
    over_cap: list[str] = field(default_factory=list)
    found: bool = True
    file_refused: bool = False

    @property
    def total(self) -> int:
        return sum(self.tagged.values())


async def tag_name_in_blocks(
    session: AsyncSession, guild_id: str, username: str, user_id: str | None
) -> NameTagging:
    """Tag every whole-word ``username`` in the guild's memory, behavior,
    personality, facts and files. Record a memory revision for changed blocks.

    Under the guild's memory lock, so a dream or purge cannot write between
    the read and the write. Notes are left alone. A change that would put any
    block or file over its cap is refused whole, and nothing is written when there is
    nothing to tag.
    """
    result = NameTagging()
    await lock_guild_memory(session, guild_id)
    memory = (
        await session.execute(
            select(ChatAgentGuildMemory).where(
                ChatAgentGuildMemory.guild_id == guild_id
            )
        )
    ).scalar_one_or_none()
    files = await guild_files(session, guild_id)
    if memory is None and not files:
        result.found = False
        await session.rollback()
        return result
    file_changes = {}
    result.file_refused = not await _retag_files(
        session, guild_id, memory, files, lambda text: tag_name(text, username, user_id),
        file_changes, result.tagged,
    )
    rewritten: dict[str, str] = {}
    for column, limit in BLOCK_LIMITS.items():
        new, count = tag_name(getattr(memory, column, "") or "", username, user_id)
        result.tagged[column] = count
        if count:
            rewritten[column] = new
            if len(new) > limit:
                result.over_cap.append(column)
    if result.file_refused or result.over_cap or not (rewritten or file_changes):
        await session.rollback()
        return result
    _apply_files(files, file_changes)
    if not rewritten:
        await session.commit()
        return result
    for column, text in rewritten.items():
        setattr(memory, column, text)
    memory.revision += 1
    await record_memory_revision(
        session,
        guild_id=guild_id,
        content=memory.content,
        behavior=memory.behavior or "",
        personality=memory.personality or "",
        facts=memory.facts or "",
        revision=memory.revision,
        notes_consumed=0,
        model_name=ADMIN_TAG_MODEL_NAME,
    )
    await prune_memory_revisions(session, guild_id)
    await session.commit()
    return result
