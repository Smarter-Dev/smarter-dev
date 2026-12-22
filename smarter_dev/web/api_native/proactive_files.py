"""Bot-only virtual files. Keep paths and text out of URLs and errors."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from itertools import groupby

from litestar import Controller
from litestar import post
from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from smarter_dev.web.api_native.errors import BOT_API_EXCEPTION_HANDLERS
from smarter_dev.web.api_native.errors import plain_error
from smarter_dev.web.api_native.proactive_settings import BOT_API_GUARDS
from smarter_dev.web.crud import get_guild_memory_blob
from smarter_dev.web.crud import lock_guild_memory
from smarter_dev.web.models import ProactiveFile
from smarter_dev.web.privacy_gate import OptOutGate
from smarter_dev.web.proactive_files import MAX_CONTENT
from smarter_dev.web.proactive_files import MAX_FILES
from smarter_dev.web.proactive_files import UNAVAILABLE
from smarter_dev.web.proactive_files import InvalidFile
from smarter_dev.web.proactive_files import file_gate
from smarter_dev.web.proactive_files import guild_files
from smarter_dev.web.proactive_files import hidden_lines
from smarter_dev.web.proactive_files import normalize_path
from smarter_dev.web.proactive_files import validate_content
from smarter_dev.web.proactive_files import validate_paths


class RequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Listing(RequestBody):
    directory: str | None = None


class FilePath(RequestBody):
    path: str


class Page(FilePath):
    start_line: int = Field(default=1, ge=1, le=MAX_CONTENT + 1)
    limit: int = Field(default=100, ge=1, le=200)


class Create(FilePath):
    content: str


class Edit(FilePath):
    old_text: str
    new_text: str
    replace_all: bool = False


class Rename(FilePath):
    new_path: str


def path_of(value: str) -> str:
    try:
        return normalize_path(value)
    except InvalidFile as error:
        raise plain_error(400, str(error)) from None


def check_size(content: str) -> None:
    try:
        validate_content(content)
    except InvalidFile as error:
        raise plain_error(400, str(error)) from None


@dataclass
class Files:
    rows: dict[str, ProactiveFile]
    gate: OptOutGate
    names: frozenset[str]

    def hidden(self, text: str) -> bool:
        return self.gate.carries_blocked_member(text, self.names)

    def get(self, path: str) -> ProactiveFile:
        if path not in self.rows or self.hidden(path):
            raise plain_error(404, "No such file.")
        return self.rows[path]

    def visible(self, row: ProactiveFile) -> list[str]:
        return [
            line
            for line in row.content.splitlines(keepends=True)
            if not self.hidden(line)
        ]

    def replace(self, row: ProactiveFile, data: Edit) -> str:
        # A match can cross visible newlines, never a gap left by filtering.
        if not data.old_text:
            raise plain_error(400, "old_text must be nonempty.")
        lines = row.content.splitlines(keepends=True)
        runs = [
            (hidden, "".join(group)) for hidden, group in groupby(lines, self.hidden)
        ]
        count = sum(text.count(data.old_text) for hidden, text in runs if not hidden)
        if not count:
            raise plain_error(409, "No match for old_text.")
        if count > 1 and not data.replace_all:
            raise plain_error(
                409, "Multiple matches. Specify more text or set replace_all."
            )
        # Bound the allocation even for a one-character match repeated 20,000 times.
        if (
            len(row.content) + count * (len(data.new_text) - len(data.old_text))
            > MAX_CONTENT
        ):
            raise plain_error(
                400,
                "That change can't be saved because the file would be too large. Use another file.",
            )
        pieces = []
        for hidden, text in runs:
            if not hidden:
                text = text.replace(data.old_text, data.new_text)
                if self.hidden(text):
                    raise plain_error(403, "Cannot save this text.")
            pieces.append(text)
        result = "".join(pieces)
        check_size(result)
        # Re-split the WHOLE result. In particular, deleting a newline must
        # never append visible prose to a protected line (including CRLF).
        before = hidden_lines(row.content, self.gate, self.names)
        after = hidden_lines(result, self.gate, self.names)
        if before != after:
            raise plain_error(403, "Cannot save this text.")
        return result

    def check_destinations(
        self, targets: list[str], sources: tuple[str, ...] = ()
    ) -> None:
        try:
            validate_paths([*(self.rows.keys() - set(sources)), *targets])
        except InvalidFile as error:
            raise plain_error(409, str(error)) from None


async def load(session: AsyncSession, guild_id: str, *, write: bool = False) -> Files:
    if not guild_id.isascii() or not guild_id.isdigit() or len(guild_id) > 20:
        raise plain_error(400, "Invalid guild id.")
    if write:
        await lock_guild_memory(session, guild_id)
    memory = await get_guild_memory_blob(session, guild_id)
    if memory is not None and not memory.memory_enabled:
        raise plain_error(403, "Guild memory is paused.")
    rows = await guild_files(session, guild_id)
    gate, names = await file_gate(session, guild_id, memory, rows)
    return Files({row.path: row for row in rows}, gate, names)


async def save(session: AsyncSession) -> dict:
    try:
        await session.commit()
    except SQLAlchemyError:
        # SQLAlchemy exceptions may include bind parameters.
        await session.rollback()
        raise plain_error(503, "Could not confirm the file operation.") from None
    return {"ok": True}


class ProactiveFilesController(Controller):
    path = "/api/proactive-files/v1/guilds/{guild_id:str}"
    exception_handlers = BOT_API_EXCEPTION_HANDLERS

    @post("/list", guards=BOT_API_GUARDS, status_code=200)
    async def list_files(
        self, db_session: AsyncSession, guild_id: str, data: Listing
    ) -> dict:
        prefix = (
            path_of(data.directory.removesuffix("/")) + "/" if data.directory else ""
        )
        files = await load(db_session, guild_id)
        entries = {}
        for path, row in files.rows.items():
            if not path.startswith(prefix) or files.hidden(path):
                continue
            name, slash, _ = path[len(prefix) :].partition("/")
            if slash:
                entries[name] = {"name": name, "directory": True}
            else:
                entries[name] = {
                    "name": name,
                    "directory": False,
                    "size": sum(map(len, files.visible(row))),
                    "updated_at": row.updated_at,
                }
        return {"entries": [entries[name] for name in sorted(entries)]}

    @post("/open", guards=BOT_API_GUARDS, status_code=200)
    async def open_file(
        self, db_session: AsyncSession, guild_id: str, data: Page
    ) -> dict:
        files = await load(db_session, guild_id)
        lines = files.visible(files.get(path_of(data.path)))
        start = data.start_line - 1
        end = start + data.limit
        return {
            "content": "".join(lines[start:end]),
            "next_line": end + 1 if end < len(lines) else None,
        }

    @post("/create", guards=BOT_API_GUARDS, status_code=200)
    async def create_file(
        self, db_session: AsyncSession, guild_id: str, data: Create
    ) -> dict:
        path = path_of(data.path)
        check_size(data.content)
        files = await load(db_session, guild_id, write=True)
        if files.hidden(path) or path in files.rows:
            raise plain_error(409, UNAVAILABLE)
        if files.hidden(data.content):
            raise plain_error(403, "Cannot save this text.")
        if len(files.rows) >= MAX_FILES:
            raise plain_error(409, f"At most {MAX_FILES} files per guild.")
        files.check_destinations([path])
        db_session.add(
            ProactiveFile(guild_id=guild_id, path=path, content=data.content)
        )
        return await save(db_session)

    @post("/edit", guards=BOT_API_GUARDS, status_code=200)
    async def edit_file(
        self, db_session: AsyncSession, guild_id: str, data: Edit
    ) -> dict:
        files = await load(db_session, guild_id, write=True)
        row = files.get(path_of(data.path))
        row.content = files.replace(row, data)
        row.revision += 1
        row.updated_at = datetime.now(UTC)
        return await save(db_session)

    @post("/rename", guards=BOT_API_GUARDS, status_code=200)
    async def rename_file(
        self, db_session: AsyncSession, guild_id: str, data: Rename
    ) -> dict:
        path = path_of(data.path)
        files = await load(db_session, guild_id, write=True)
        sources = [p for p in files.rows if p == path or p.startswith(path + "/")]
        if files.hidden(path) or not any(not files.hidden(p) for p in sources):
            raise plain_error(404, "No such file.")
        dest = path_of(data.new_path)
        if (
            files.hidden(dest)
            or dest.startswith(path + "/")
            or any(p == dest or p.startswith(dest + "/") for p in files.rows)
        ):
            raise plain_error(409, UNAVAILABLE)
        moves = {}
        for source in sources:
            try:
                target = normalize_path(dest + source[len(path) :])
            except InvalidFile as error:
                raise plain_error(
                    409, UNAVAILABLE if files.hidden(source) else str(error)
                ) from None
            if files.hidden(target) != files.hidden(source):
                raise plain_error(409, UNAVAILABLE)
            moves[source] = target
        files.check_destinations(list(moves.values()), tuple(moves))
        now = datetime.now(UTC)
        for source, target in moves.items():
            row = files.rows[source]
            row.path = target
            row.revision += 1
            row.updated_at = now
        return await save(db_session)

    @post("/delete", guards=BOT_API_GUARDS, status_code=200)
    async def delete_file(
        self, db_session: AsyncSession, guild_id: str, data: FilePath
    ) -> dict:
        files = await load(db_session, guild_id, write=True)
        await db_session.delete(files.get(path_of(data.path)))
        return await save(db_session)
