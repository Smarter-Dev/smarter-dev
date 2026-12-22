"""What the public ``/chat-agent`` page may show of the agent's memory (#103, #104).

The page shows the real personality, behavior, facts and memory blocks with every
person masked: each ``<userid:username>`` tag (and the old ``username (id N)``
form, and any ``<@N>`` mention) becomes "a member". A line about someone who
opted out is left out first, as it is for every agent. A name of a member the
agent knows that is left outside a tag, a bare "Zech" or "Zech's", is masked
too, matched as a whole word with the same rule the check below uses (#108).
What is left is held to one check: no Discord id, no mention, no raw HTML and
no name of a member the agent knows. A block that still fails is hidden, not
edited.

Masking only removes references and names it knows. A description that
identifies someone without a name ("the person who runs the Rust meetup") is
not caught; the dream is asked not to write those, and the admin reads the
preview before switching the page on.

A signed-in visitor whose account has linked Discord ids sees their own tags
by name; everyone else stays "a member". A masked bare name has no id, so it
stays "a member" for everyone. The masked blocks are the same for
every visitor, so they are what is cached, and the visitor's own names are put
back per request (:meth:`PublicBlock.shown`).

The names are the ones in reach without asking Discord: everyone the stored
blocks and the day's notes name in a tag or the old form, including the lines
about opted-out people that the dream carries over unread, and everyone who has
started a conversation with the agent in the guild. The page and its admin
preview reach further (#105), since a bare first name or display name the agent
picked up in conversation is not in any tag: every tag in every guild's notes
and memory revisions, the usernames and display names the guild's moderation,
forum and help records keep, and the Discord username and global name of every
site account linked to Discord.
"""

from __future__ import annotations

import re
import string
import time
from collections.abc import Iterable
from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import field
from functools import lru_cache
from heapq import merge
from uuid import UUID

from skrift.db.models.oauth_account import OAuthAccount
from sqlalchemy import select
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from smarter_dev.shared.member_tags import MemberRef
from smarter_dev.shared.member_tags import split_members
from smarter_dev.shared.member_tags import tagged_names
from smarter_dev.web.account_signups import account_contacts
from smarter_dev.web.models import ChatAgentEngagement
from smarter_dev.web.models import ChatAgentGuildMemory
from smarter_dev.web.models import ChatAgentMemoryNote
from smarter_dev.web.models import ChatAgentMemoryRevision
from smarter_dev.web.models import ForumAgentResponse
from smarter_dev.web.models import HelpConversation
from smarter_dev.web.models import ModerationAction
from smarter_dev.web.privacy_gate import OptOutGate
from smarter_dev.web.privacy_gate import load_gate

# What a masked person reads as.
MEMBER_PLACEHOLDER = "a member"
# A visitor's own mention, which carries no name.
VIEWER_PLACEHOLDER = "you"
# A snowflake, as the purge contract spells it (15-22 digits).
_SNOWFLAKE = re.compile(r"(?<!\d)\d{15,22}(?!\d)")
# The old way of naming a person, whatever the id's length.
_ID_TAG = re.compile(r"\(\s*id\s*\d+\s*\)", re.IGNORECASE)
_MENTION = "<@"
# Raw HTML: a tag opening or closing. The page's markdown renderer escapes it
# anyway; refusing it here means it is never shown at all.
_HTML_TAG = re.compile(r"<[A-Za-z/!]")
# Shorter than this a name is a letter, not a person.
MIN_NAME_CHARS = 2
# The blocks the page shows, in order.
PUBLIC_BLOCKS = ("personality", "behavior", "facts", "memory")


def member_names(*texts: str, usernames: Iterable[str] = ()) -> frozenset[str]:
    """Every name ``texts`` give a person (``<id:name>`` or ``name (id N)``),
    plus ``usernames``, casefolded."""
    names = {name.strip(".-") for name in tagged_names(*texts)}
    names.update(name.strip().casefold() for name in usernames if name)
    return frozenset(name for name in names if len(name) >= MIN_NAME_CHARS)


# Factor both boundary checks out of the name alternatives. In particular,
# compiling a regex with 10,000 names can pause *all* threads during GC.
_WORD_START = re.compile(r"(?<![^\W_])")
_WORD_END = re.compile(r"(?![^\W_])")
_MARKDOWN_ESCAPE = re.compile(r"\\([" + re.escape(string.punctuation) + "])")


def _fold_name(text: str) -> str:
    """Preserve the old case-insensitive match for I, i, İ and ı.

    Casefolding İ produces i plus a combining dot, also used in stored names.
    """
    return text.casefold().replace("i\u0307", "i").replace("ı", "i")


@lru_cache(maxsize=4)
def _bare_names(
    names: frozenset[str],
) -> tuple[dict[str, list[int]], dict[str, list[str]]]:
    """Candidate lengths at each initial, longest first. A lookup then costs
    one set probe per distinct length, regardless of the guild's size."""
    lengths: dict[str, set[int]] = {}
    aliases: dict[str, list[str]] = {}
    for name in names:
        if name:
            key = _fold_name(name)
            lengths.setdefault(key[0], set()).add(len(key))
            if key != name:
                aliases.setdefault(key, []).append(name)
    return {
        char: sorted(sizes, reverse=True) for char, sizes in lengths.items()
    }, aliases


def _path_edges(text: str) -> set[int]:
    """Keep the original case for camelCase and letter/digit boundaries."""
    edges = {0, len(text)}
    for i, (left, right) in enumerate(zip(text, text[1:]), 1):
        if (
            not left.isalnum()
            or not right.isalnum()
            or left.isdigit() != right.isdigit()
            or (left.islower() and right.isupper())
        ):
            edges.add(i)
    return edges


def _matches(
    text: str, names: frozenset[str], path: bool, *, unescape: bool = False
) -> Iterator[tuple[int, int, str]]:
    """All matches, including overlaps, longest first at each starting point."""
    # Map folded boundaries back to the original so masking removes the
    # whole Markdown escape and preserves adjacent text even when ß folds to ss.
    offsets = None
    folded = _fold_name(text)
    # An expansion elsewhere can cancel the length change from i + dot.
    if unescape or len(folded) != len(text) or "\u0307" in text:
        skip = (
            {m.start() for m in _MARKDOWN_ESCAPE.finditer(text)} if unescape else set()
        )
        offsets = {0: 0}
        chars = []
        size = 0
        for i, char in enumerate(text):
            if i in skip:
                continue
            if char == "\u0307" and i and text[i - 1].casefold().endswith("i"):
                # Include the combining dot even when the name ends here.
                offsets[size] = i + 1
                continue
            chars.append(_fold_name(char))
            size += len(chars[-1])
            offsets[size] = i + 1
        folded = "".join(chars)
    edges = _path_edges(text) if path else None
    lengths, aliases = _bare_names(names)
    for start, initial in enumerate(folded):
        sizes = lengths.get(initial)
        if not sizes:
            continue
        left = offsets.get(start) if offsets is not None else start
        if left is None or not (
            left in edges if edges is not None else _WORD_START.match(text, left)
        ):
            continue
        for size in sizes:
            end = start + size
            if end > len(folded):
                continue
            name = folded[start:end]
            if name not in names and name not in aliases:
                continue
            right = offsets.get(end) if offsets is not None else end
            if right is not None and (
                right in edges if edges is not None else _WORD_END.match(text, right)
            ):
                if name in names:
                    yield left, right, name
                for alias in aliases.get(name, ()):
                    yield left, right, alias


def _name_matches(
    text: str, names: frozenset[str], path: bool = False
) -> Iterator[tuple[int, int, str]]:
    if not names:
        return
    matches = _matches(text, names, path)
    if _MARKDOWN_ESCAPE.search(text):
        # Keep literal backslash names as well as Markdown-escaped names.
        matches = merge(
            matches,
            _matches(text, names, path, unescape=True),
            key=lambda match: (match[0], -match[1]),
        )
    yield from matches


def names_in(text: str, names: frozenset[str]) -> list[str]:
    """Which of the names the text carries as a whole word, sorted."""
    return sorted({name for _, _, name in _name_matches(text, names)})


def names_someone(text: str, names: frozenset[str], *, path: bool = False) -> bool:
    return next(_name_matches(text, names, path), None) is not None


def _mask_bare_names(
    text: str, names: frozenset[str], path: bool
) -> tuple[list[str | MemberRef], set[str]]:
    parts: list[str | MemberRef] = []
    masked: set[str] = set()
    last = 0
    for start, end, name in _name_matches(text, names, path):
        if start < last:
            continue
        if start > last:
            parts.append(text[last:start])
        parts.append(MemberRef(None, None))
        masked.add(name)
        last = end
    if last < len(text):
        parts.append(text[last:])
    return parts, masked


def public_text_problem(text: str, names: frozenset[str]) -> str | None:
    """Why ``text`` may not be shown publicly, or ``None`` if it may."""
    if _SNOWFLAKE.search(text) or _ID_TAG.search(text):
        return "it carries a Discord id"
    if _MENTION in text:
        return "it carries a mention"
    if _HTML_TAG.search(text):
        return "it carries raw HTML"
    if names_someone(text, names):
        return "it names a member"
    return None


async def engagement_usernames(session: AsyncSession, guild_id: str) -> list[str]:
    """Everyone who has started a conversation with the agent in the guild."""
    result = await session.execute(
        select(ChatAgentEngagement.activation_username)
        .where(ChatAgentEngagement.guild_id == guild_id)
        .distinct()
    )
    return [name for name in result.scalars() if name]


async def blocked_member_names(
    session: AsyncSession, gate: OptOutGate, guild_id: str, *texts: str
) -> frozenset[str]:
    """The names of the people on the opt-out list as far as they are in
    reach: what ``texts`` call them in a tag or the old form, and the username
    each started a conversation in the guild under. Matches a tag with no id,
    ``<:name>``, to someone who opted out (#104)."""
    names = gate.blocked_names_in(*texts)
    result = await session.execute(
        select(
            ChatAgentEngagement.activation_user_id,
            ChatAgentEngagement.activation_username,
        )
        .where(ChatAgentEngagement.guild_id == guild_id)
        .distinct()
    )
    names.update(
        username.strip().casefold()
        for user_id, username in result
        if username and gate.is_opted_out(user_id)
    )
    return frozenset(name for name in names if name)


async def known_member_names(
    session: AsyncSession, guild_id: str, *texts: str
) -> frozenset[str]:
    """:func:`member_names` over ``texts`` and the guild's engagement usernames."""
    return member_names(*texts, usernames=await engagement_usernames(session, guild_id))


# Moderation sources whose moderator is a person, not the bot's own account.
_HUMAN_MODERATION_SOURCES = ("manual", "audit_log")
# What the masked text itself says for a person: never a name to look for in it.
PLACEHOLDER_WORDS = frozenset(
    {MEMBER_PLACEHOLDER, MEMBER_PLACEHOLDER.split()[-1], VIEWER_PLACEHOLDER}
)


async def stored_tagged_names(session: AsyncSession) -> set[str]:
    """Every name a tag or the old form gives a person in any guild's notes or
    memory revisions, casefolded."""
    names: set[str] = set()
    for content in await session.scalars(select(ChatAgentMemoryNote.content)):
        names |= tagged_names(content or "")
    revisions = await session.execute(
        select(
            ChatAgentMemoryRevision.content,
            ChatAgentMemoryRevision.behavior,
            ChatAgentMemoryRevision.personality,
            ChatAgentMemoryRevision.facts,
        )
    )
    for row in revisions:
        names |= tagged_names(*(text or "" for text in row))
    return names


async def recorded_member_names(session: AsyncSession, guild_id: str) -> list[str]:
    """The names the guild's own records keep for its members: moderation
    targets and moderators, forum post authors' display names, help-agent
    users, and the Discord username and global name of every site account
    linked to Discord. Nothing here asks Discord."""
    names: list[str] = []
    moderation = await session.execute(
        select(
            ModerationAction.target_username,
            ModerationAction.moderator_username,
            ModerationAction.source,
        )
        .where(ModerationAction.guild_id == guild_id)
        .distinct()
    )
    for target, moderator, source in moderation:
        names.append(target)
        if source in _HUMAN_MODERATION_SOURCES:
            names.append(moderator)
    names.extend(
        await session.scalars(
            select(ForumAgentResponse.author_display_name)
            .where(ForumAgentResponse.guild_id == guild_id)
            .distinct()
        )
    )
    names.extend(
        await session.scalars(
            select(HelpConversation.user_username)
            .where(HelpConversation.guild_id == guild_id)
            .distinct()
        )
    )
    for metadata in await session.scalars(
        select(OAuthAccount.provider_metadata).where(OAuthAccount.provider == "discord")
    ):
        if isinstance(metadata, dict):
            names.extend(
                value
                for value in (metadata.get("username"), metadata.get("global_name"))
                if isinstance(value, str)
            )
    return [name for name in names if name]


async def page_member_names(
    session: AsyncSession, guild_id: str, *texts: str
) -> frozenset[str]:
    """Every name the public page masks and checks a block for: :func:`known_member_names`
    and the wider reach of :func:`stored_tagged_names` and
    :func:`recorded_member_names` (#105)."""
    known = await known_member_names(session, guild_id, *texts)
    wider = member_names(
        usernames=[
            *await stored_tagged_names(session),
            *await recorded_member_names(session, guild_id),
        ]
    )
    return frozenset((known | wider) - PLACEHOLDER_WORDS)


async def public_guild_memory(session: AsyncSession) -> ChatAgentGuildMemory | None:
    """The guild the page is switched on for, if any."""
    result = await session.execute(
        select(ChatAgentGuildMemory)
        .where(ChatAgentGuildMemory.public_page_enabled.is_(True))
        .execution_options(populate_existing=True)
        .order_by(ChatAgentGuildMemory.guild_id)
        .limit(1)
    )
    return result.scalar_one_or_none()


async def set_public_page(
    session: AsyncSession, memory: ChatAgentGuildMemory, *, enabled: bool
) -> None:
    """Switch the page on for ``memory``'s guild (and off for every other), or off.

    The page shows one guild, so switching one on switches the rest off.
    The caller commits.
    """
    if enabled:
        await session.execute(
            update(ChatAgentGuildMemory)
            .where(ChatAgentGuildMemory.guild_id != memory.guild_id)
            .values(public_page_enabled=False)
        )
    memory.public_page_enabled = enabled


async def viewer_discord_ids(
    session: AsyncSession, user_id: UUID | None
) -> frozenset[str]:
    """The Discord ids a signed-in account has linked; none signed out."""
    if user_id is None:
        return frozenset()
    return (await account_contacts(session, user_id)).discord_ids


@dataclass(frozen=True)
class PublicBlock:
    """One block as the public page would show it: ``problem`` hides it.

    ``parts`` is the block with the opted-out lines left out, as plain text
    and the people it references, a bare known name among them as a reference
    with no id; :attr:`masked` is it with every person as "a member", and the
    text every check ran on.
    """

    parts: tuple[str | MemberRef, ...] = ()
    problem: str | None = None
    # Lines left out because they name someone who opted out.
    lines_left_out: int = 0
    # The bare names masked in it, for the admin preview only; never on the page.
    names_masked: tuple[str, ...] = ()
    raw: str = field(default="", repr=False)

    def render(self, viewer_ids: frozenset[str] = frozenset()) -> str:
        """The block with everyone masked but the people ``viewer_ids`` are."""
        out = []
        for part in self.parts:
            if isinstance(part, str):
                out.append(part)
            elif part.user_id in viewer_ids:
                out.append(part.username or VIEWER_PLACEHOLDER)
            else:
                out.append(MEMBER_PLACEHOLDER)
        return "".join(out).strip()

    @property
    def masked(self) -> str:
        return self.render()

    def shown(self, viewer_ids: frozenset[str] = frozenset()) -> str:
        """What the page shows a visitor: nothing if the block fails."""
        return "" if self.problem is not None else self.render(viewer_ids)


def public_block(
    text: str,
    names: frozenset[str],
    gate: OptOutGate,
    blocked_names: frozenset[str] = frozenset(),
    *,
    path: bool = False,
) -> PublicBlock:
    """``text`` checked for the page: opted-out lines out, people masked,
    tagged or bare."""
    text = (text or "").strip()
    lines = text.splitlines()
    kept = [
        line
        for line in lines
        if not gate.carries_blocked_member(line, blocked_names)
        and not names_someone(line, blocked_names, path=path)
    ]
    parts: list[str | MemberRef] = []
    names_masked: set[str] = set()
    for part in split_members("\n".join(kept)):
        if isinstance(part, str) and names:
            plain, found = _mask_bare_names(part, names, path)
            parts.extend(plain)
            names_masked |= found
        else:
            parts.append(part)
    masked = PublicBlock(parts=tuple(parts)).masked
    problem = public_text_problem(masked, names) if masked else None
    if problem is None and gate.carries_blocked_id(masked):
        problem = "it carries a blocked id"
    return PublicBlock(
        parts=tuple(parts),
        problem=problem,
        lines_left_out=len(lines) - len(kept),
        names_masked=tuple(sorted(names_masked)),
        raw=text,
    )


async def check_public_blocks(
    session: AsyncSession, memory: ChatAgentGuildMemory
) -> dict[str, PublicBlock]:
    """Personality, behavior, facts and memory, each masked and checked against every
    name :func:`page_member_names` knows, and the opt-out gate."""
    gate = await load_gate(session)
    texts = {
        "personality": memory.personality or "",
        "behavior": memory.behavior or "",
        "facts": memory.facts or "",
        "memory": memory.content or "",
    }
    names = await page_member_names(session, memory.guild_id, *texts.values())
    blocked = await blocked_member_names(
        session, gate, memory.guild_id, *texts.values()
    )
    return {
        name: public_block(texts[name], names, gate, blocked) for name in PUBLIC_BLOCKS
    }


# The checked, masked blocks, kept briefly so a crawler cannot turn every hit
# into the engagement-name query and a gate load. Keyed on the blocks' own
# text, so a dream or a purge that changes one is seen on the next hit; the
# switch is read on every hit, so turning the page off is immediate. They are
# the same for every visitor: a visitor's own names go back on per request.
BLOCKS_CACHE_SECONDS = 300
_blocks_cache: dict[tuple, tuple[float, dict[str, PublicBlock]]] = {}


async def cached_public_blocks(db_session, memory) -> dict[str, PublicBlock]:
    key = (
        memory.guild_id,
        memory.personality or "",
        memory.behavior or "",
        memory.facts or "",
        memory.content or "",
    )
    now = time.monotonic()
    hit = _blocks_cache.get(key)
    if hit is not None and now - hit[0] < BLOCKS_CACHE_SECONDS:
        return hit[1]
    blocks = await check_public_blocks(db_session, memory)
    _blocks_cache.clear()
    _blocks_cache[key] = (now, blocks)
    return blocks
