"""Viewer-independent checks for the public guild's virtual files."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from uuid import UUID

from sqlalchemy import Row
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from smarter_dev.shared.member_tags import referenced_members
from smarter_dev.web.chat_agent_public import BLOCKS_CACHE_SECONDS
from smarter_dev.web.chat_agent_public import MIN_NAME_CHARS
from smarter_dev.web.chat_agent_public import PLACEHOLDER_WORDS
from smarter_dev.web.chat_agent_public import PublicBlock
from smarter_dev.web.chat_agent_public import blocked_member_names
from smarter_dev.web.chat_agent_public import page_member_names
from smarter_dev.web.chat_agent_public import public_block
from smarter_dev.web.chat_agent_public import public_guild_memory
from smarter_dev.web.models import ChatBotBlockedUsersRevision
from smarter_dev.web.models import ProactiveFile
from smarter_dev.web.privacy_gate import OptOutGate
from smarter_dev.web.privacy_gate import load_gate
from smarter_dev.web.proactive_files import InvalidFile
from smarter_dev.web.proactive_files import normalize_path


@dataclass(frozen=True, repr=False)
class PublicPath:
    id: UUID
    revision: int
    updated_at: datetime
    path: PublicBlock


@dataclass(frozen=True, repr=False)
class Snapshot:
    guild: str
    blocks: tuple[str, ...]
    gate_revision: int
    versions: tuple[tuple[UUID, int], ...]


async def _snapshot(session: AsyncSession) -> Snapshot | None:
    memory = await public_guild_memory(session)
    if memory is None:
        return None
    versions = await session.execute(
        select(ProactiveFile.id, ProactiveFile.revision)
        .where(ProactiveFile.guild_id == memory.guild_id)
        .order_by(ProactiveFile.id)
    )
    revision = await session.scalar(
        select(ChatBotBlockedUsersRevision.revision).where(
            ChatBotBlockedUsersRevision.id == 1
        )
    )
    return Snapshot(
        memory.guild_id,
        (
            memory.personality or "",
            memory.behavior or "",
            memory.facts or "",
            memory.content or "",
        ),
        revision or 0,
        tuple((file_id, rev) for file_id, rev in versions),
    )


@dataclass(frozen=True, repr=False)
class PublicFiles:
    state: Snapshot
    paths: dict[str, PublicPath]
    gate: OptOutGate
    blocked: frozenset[str]
    names: frozenset[str]

    # Bound retained parts even for a guild full of 20,000-character bodies.
    # This cache lives only as long as this checked directory snapshot.
    bodies: dict[UUID, PublicBlock] = field(default_factory=dict, compare=False)

    def check_body(self, text: str) -> PublicBlock:
        checked = public_block(text, self.names, self.gate, self.blocked)
        # No raw text, omitted lines, admin diagnostics or rendered viewer names.
        if checked.problem:
            return PublicBlock(problem=checked.problem)
        return PublicBlock(parts=checked.parts)

    async def read(
        self, session: AsyncSession, entry: PublicPath, *, retry: bool = True
    ) -> tuple[PublicPath, PublicBlock] | None:
        # public_files has just validated the directory on this request.
        if entry.id in self.bodies:
            return entry, self.bodies[entry.id]
        text = await session.scalar(
            select(ProactiveFile.content).where(
                ProactiveFile.guild_id == self.state.guild,
                ProactiveFile.id == entry.id,
                ProactiveFile.revision == entry.revision,
            )
        )
        if text is None:
            return None
        body = await asyncio.to_thread(self.check_body, text)
        current = await _snapshot(session)
        if current == self.state:
            if len(self.bodies) >= 8:
                self.bodies.pop(next(iter(self.bodies)))
            self.bodies[entry.id] = body
            return entry, body

        # A move, purge or switch can revoke the original lookup. A sibling
        # edit can change the name set too, so retry *both* fields together.
        if (
            current is None
            or current.guild != self.state.guild
            or (entry.id, entry.revision) not in current.versions
        ):
            return None
        if not retry:
            raise RuntimeError("Public files changed during read")
        fresh = await public_files(session)
        if fresh is None or fresh.state.guild != current.guild:
            return None
        updated = fresh.paths.get(str(entry.id))
        if updated is None or updated.revision != entry.revision:
            return None
        return await fresh.read(session, updated, retry=False)


def _scan(
    state: Snapshot,
    rows: Sequence[Row[tuple[UUID, int, datetime, str, str]]],
    gate: OptOutGate,
    blocked: frozenset[str],
    names: frozenset[str],
) -> PublicFiles:
    # A tag anywhere in the guild can change masking elsewhere. Resolve both
    # name sets in one pass, including tags in hidden paths and lines.
    known = set(names)
    opted_out = set(blocked)
    for _, _, _, path, content in rows:
        for ref in referenced_members(path, content):
            if not ref.username:
                continue
            name = ref.username.casefold()
            if ref.user_id and gate.is_opted_out(ref.user_id):
                opted_out.add(name)
            name = name.strip(".-")
            if len(name) >= MIN_NAME_CHARS:
                known.add(name)
    names = frozenset(known - PLACEHOLDER_WORDS)
    blocked = frozenset(opted_out)
    paths = {}
    for file_id, revision, updated_at, text, _ in rows:
        try:
            normalize_path(text)
        except InvalidFile:
            continue
        path = public_block(text, names, gate, blocked, path=True)
        if path.lines_left_out or not path.shown():
            continue
        paths[str(file_id)] = PublicPath(file_id, revision, updated_at, path)
    return PublicFiles(state, paths, gate, blocked, names)


async def _build(session: AsyncSession, state: Snapshot) -> PublicFiles:
    gate = await load_gate(session)
    if not state.versions:
        return PublicFiles(state, {}, gate, frozenset(), frozenset())
    blocked = await blocked_member_names(session, gate, state.guild, *state.blocks)
    names = await page_member_names(session, state.guild, *state.blocks)
    rows = await session.execute(
        select(
            ProactiveFile.id,
            ProactiveFile.revision,
            ProactiveFile.updated_at,
            ProactiveFile.path,
            ProactiveFile.content,
        )
        .where(ProactiveFile.guild_id == state.guild)
        .order_by(ProactiveFile.id)
    )
    return await asyncio.to_thread(_scan, state, rows.all(), gate, blocked, names)


_cache: dict[Snapshot, tuple[float, PublicFiles]] = {}
_refresh = asyncio.Lock()


async def public_files(session: AsyncSession) -> PublicFiles | None:
    """One cold scan per process. Waiters always re-read the public switch,
    gate revision, memory texts and directory revisions before using its result.
    Edits, moves, retags and purge rewrites all bump the affected row's revision.
    """
    async with _refresh:
        for _ in range(2):
            state = await _snapshot(session)
            if state is None:
                _cache.clear()
                return None
            now = time.monotonic()
            hit = _cache.get(state)
            if hit is not None and now - hit[0] < BLOCKS_CACHE_SECONDS:
                return hit[1]
            _cache.clear()
            files = await _build(session, state)
            if (
                files.gate.revision == state.gate_revision
                and await _snapshot(session) == state
            ):
                _cache[state] = (now, files)
                return files
        # Continuous changes: fail closed instead of looping or publishing stale data.
        raise RuntimeError("Public files changed during refresh")
