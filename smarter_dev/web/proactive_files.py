"""Shared invariants for worker, purge and member-tag rewrites."""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from smarter_dev.web.chat_agent_public import blocked_member_names
from smarter_dev.web.models import ChatAgentGuildMemory
from smarter_dev.web.models import ProactiveFile
from smarter_dev.web.privacy_gate import OptOutGate
from smarter_dev.web.privacy_gate import load_gate

MAX_FILES = 200
MAX_PATH = 200
MAX_CONTENT = 20_000
# Bidi_Control excludes formatting characters such as the emoji joiner.
_BIDI_CONTROLS = frozenset(
    "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)
UNAVAILABLE = "That path isn't available."


class InvalidFile(ValueError):
    """Safe to return to the caller. Never include supplied data."""


def normalize_path(path: str) -> str:
    path = unicodedata.normalize("NFC", path)
    if len(path) > MAX_PATH:
        raise InvalidFile(f"Paths are limited to {MAX_PATH} characters.")
    if any(part.strip() in {"", ".", ".."} for part in path.split("/")) or any(
        unicodedata.category(c) in {"Cc", "Cs", "Zl", "Zp"} or c in _BIDI_CONTROLS
        for c in path
    ):
        raise InvalidFile(
            "Use relative paths without empty, . or .. segments or control characters."
        )
    return path


def validate_content(text: str) -> None:
    if len(text) > MAX_CONTENT:
        raise InvalidFile("File contents are limited to 20,000 characters.")
    if "\0" in text:
        raise InvalidFile("File contents cannot contain NUL.")


def validate_paths(paths: Iterable[str]) -> None:
    files: set[str] = set()
    directories: set[str] = set()
    for path in paths:
        if path != normalize_path(path) or path in files or path in directories:
            raise InvalidFile(UNAVAILABLE)
        files.add(path)
        while "/" in path:
            path = path.rsplit("/", 1)[0]
            if path in files:
                raise InvalidFile(UNAVAILABLE)
            directories.add(path)


def hidden_lines(text: str, gate: OptOutGate, names: frozenset[str]) -> list[str]:
    """Include line endings so rewrites must preserve the exact hidden lines."""
    return [
        line
        for line in text.splitlines(keepends=True)
        if gate.carries_blocked_member(line, names)
    ]


async def guild_files(session: AsyncSession, guild_id: str) -> list[ProactiveFile]:
    rows = await session.scalars(
        select(ProactiveFile)
        .where(ProactiveFile.guild_id == guild_id)
        .order_by(ProactiveFile.id)
    )
    return list(rows)


async def file_gate(
    session: AsyncSession,
    guild_id: str,
    memory: ChatAgentGuildMemory | None,
    rows: list[ProactiveFile],
) -> tuple[OptOutGate, frozenset[str]]:
    """Resolve id-less tags using both guild memory and file references."""
    gate = await load_gate(session)
    blocks = (
        ()
        if memory is None
        else (
            memory.content or "",
            memory.behavior or "",
            memory.personality or "",
            memory.facts or "",
        )
    )
    names = await blocked_member_names(
        session,
        gate,
        guild_id,
        *blocks,
        *(text for row in rows for text in (row.path, row.content)),
    )
    return gate, names
