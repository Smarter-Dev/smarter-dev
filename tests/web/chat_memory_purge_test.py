"""Tests for the admin purge of one person from a guild's chat memory.

The model is always a stub or a scripted FunctionModel: these tests assert on
rows, on what the agent was given and on what the code refuses — never on
prose quality. Two synthetic members throughout: ``kai`` is being purged,
``nia`` is not, and an unrelated running bit must survive every purge.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest
from pydantic_ai import ModelRetry
from pydantic_ai.messages import ModelResponse
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.models.function import AgentInfo
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import select

from smarter_dev.shared.database import async_sessionmaker
from smarter_dev.shared.privacy_purge import PurgeTarget
from smarter_dev.web.chat_memory_purge import PurgeContext
from smarter_dev.web.chat_memory_purge import PurgeOutput
from smarter_dev.web.chat_memory_purge import PurgeRefused
from smarter_dev.web.chat_memory_purge import SegmentEdit
from smarter_dev.web.chat_memory_purge import UnresolvedItem
from smarter_dev.web.chat_memory_purge import build_purge_agent
from smarter_dev.web.chat_memory_purge import build_purge_user_message
from smarter_dev.web.chat_memory_purge import compose_purge
from smarter_dev.web.chat_memory_purge import purge_guild_memory
from smarter_dev.web.chat_memory_purge import segments
from smarter_dev.web.crud import create_memory_note
from smarter_dev.web.crud import get_guild_memory_blob
from smarter_dev.web.crud import record_memory_revision
from smarter_dev.web.crud import upsert_guild_memory_blob
from smarter_dev.web.models import ChatAgentMemoryNote
from smarter_dev.web.models import ChatAgentMemoryRevision

_GUILD = "123456789012345678"
_CHANNEL = "555000111222333444"
_KAI_ID = "111111111111111111"
_NIA_ID = "222222222222222222"
_NOW = datetime(2026, 10, 4, 12, 0, tzinfo=UTC)

KAI = PurgeTarget.build(_KAI_ID, ["kai", "Kai the Rustacean", " kai "])

IDENTITY = "## Identity & Voice\n- Dry, warm, direct."
LORE = "## Lore & Running Bits\n- The tabs-versus-spaces truce of August."
NIA_LINE = f"- nia (id {_NIA_ID}) opens with a wind-up every time."
KAI_LINE = f"- kai (id {_KAI_ID}) is deep in embedded rust."

MEMORY_WITH_KAI = f"{IDENTITY}\n\n## People & Relationships\n{NIA_LINE}\n{KAI_LINE}\n\n{LORE}"
MEMORY_WITHOUT_KAI = f"{IDENTITY}\n\n## People & Relationships\n{NIA_LINE}\n\n{LORE}"
BEHAVIOR = "Wait to be asked before explaining."
BEHAVIOR_WITH_KAI = "Wait to be asked before explaining. kai wants code, not prose."
PERSONALITY = "The one who remembered the thing nobody else did."

KAI_NOTE = "kai shipped the shader in #dev-help."
MIXED_NOTE = "kai and nia argued about cmake; nia won."
MIXED_NOTE_CLEAN = "nia argued about cmake; nia won."
NIA_NOTE = "nia is building a synth."


def _all_text(*parts: str) -> str:
    return "\n".join(parts)


# -- the scripted agent ----------------------------------------------------------


@dataclass
class _Result:
    output: PurgeOutput


def scripted_edits(deps: PurgeContext, *, keep_ids: bool = False) -> list[SegmentEdit]:
    """What a well-behaved model decides: a segment mixing kai with nia is
    rewritten to be only about nia, any other segment naming kai is removed."""
    edits = []
    for segs in deps.editable_by_location().values():
        for seg in segs:
            if keep_ids and deps.target.id_hits(seg.text):
                edits.append(SegmentEdit(id=seg.id, action="keep"))
            elif "nia" in seg.body:
                edits.append(
                    SegmentEdit(id=seg.id, action="rewrite", text=seg.body.replace("kai and ", ""))
                )
            else:
                edits.append(SegmentEdit(id=seg.id, action="remove"))
    return edits


@dataclass
class _ScriptedPurgeAgent:
    """Removes kai the way a well-behaved model would, from whatever it is given."""

    prompts: list[str] = field(default_factory=list)
    contexts: list[PurgeContext] = field(default_factory=list)
    leave_id_in_memory: bool = False
    raise_error: bool = False
    unresolved_for_revisions: bool = False
    before_answer: object = None

    async def run(self, user_prompt: str, *, deps: PurgeContext) -> _Result:
        self.prompts.append(user_prompt)
        self.contexts.append(deps)
        if self.before_answer is not None:
            await self.before_answer()
        if self.raise_error:
            raise RuntimeError("provider is down")
        unresolved = []
        if self.unresolved_for_revisions and not deps.notes and "memory" in deps.editable:
            unresolved.append(
                UnresolvedItem(location="memory", reason="a line may be about them unnamed")
            )
        return _Result(
            PurgeOutput(
                edits=scripted_edits(deps, keep_ids=self.leave_id_in_memory),
                unresolved=unresolved,
            )
        )


@pytest.fixture
def session_factory(test_engine):
    maker = async_sessionmaker(test_engine, expire_on_commit=False)

    @contextlib.asynccontextmanager
    async def factory():
        async with maker() as session:
            yield session

    return factory


# -- seeding --------------------------------------------------------------------


async def _seed(session, *, memory=MEMORY_WITH_KAI, behavior=BEHAVIOR_WITH_KAI):
    await upsert_guild_memory_blob(
        session,
        guild_id=_GUILD,
        content=memory,
        behavior=behavior,
        personality=PERSONALITY,
        notes_consumed=3,
        model_name="stub-model",
        dreamed_at=_NOW - timedelta(hours=12),
    )
    record = await get_guild_memory_blob(session, _GUILD)
    # Two retained revisions: the current blocks and an older night.
    await record_memory_revision(
        session,
        guild_id=_GUILD,
        content=f"{IDENTITY}\n\n## People & Relationships\n{KAI_LINE}",
        behavior=BEHAVIOR,
        personality=PERSONALITY,
        revision=record.revision - 1 if record.revision > 1 else 0,
        notes_consumed=2,
        model_name="stub-model",
    )
    await record_memory_revision(
        session,
        guild_id=_GUILD,
        content=memory,
        behavior=behavior,
        personality=PERSONALITY,
        revision=record.revision,
        notes_consumed=3,
        model_name="stub-model",
    )
    for content in (KAI_NOTE, MIXED_NOTE, NIA_NOTE):
        await create_memory_note(
            session,
            guild_id=_GUILD,
            channel_id=_CHANNEL,
            channel_name="dev-help",
            content=content,
            created_at=_NOW - timedelta(hours=1),
            day_start=_NOW.replace(hour=0),
        )
    await session.commit()


async def _snapshot(session) -> tuple:
    session.expire_all()
    memory = await get_guild_memory_blob(session, _GUILD)
    notes = sorted(
        note.content for note in (await session.scalars(select(ChatAgentMemoryNote))).all()
    )
    revisions = sorted(
        (r.revision, r.content, r.behavior, r.personality)
        for r in (await session.scalars(select(ChatAgentMemoryRevision))).all()
    )
    return (
        (memory.content, memory.behavior, memory.personality, memory.revision)
        if memory
        else None,
        tuple(notes),
        tuple(revisions),
    )


async def _everything_stored(session) -> str:
    session.expire_all()
    memory = await get_guild_memory_blob(session, _GUILD)
    notes = (await session.scalars(select(ChatAgentMemoryNote))).all()
    revisions = (await session.scalars(select(ChatAgentMemoryRevision))).all()
    return _all_text(
        memory.content,
        memory.behavior,
        memory.personality,
        *(n.content for n in notes),
        *(f"{r.content}\n{r.behavior}\n{r.personality}" for r in revisions),
    )


# -- the target ------------------------------------------------------------------


def test_target_matches_the_id_as_a_whole_number_and_names_as_whole_words():
    assert KAI.names == ("kai", "Kai the Rustacean")
    assert KAI.id_hits(f"kai (id {_KAI_ID})") == 1
    assert KAI.id_hits(f"id 9{_KAI_ID}") == 0
    assert KAI.name_hits("Kai said hi; KAI again") == 2
    assert KAI.name_hits("kaiser and makai") == 0


# -- one guild, end to end -------------------------------------------------------


async def test_purge_removes_the_person_from_every_layer_and_keeps_everyone_else(
    db_session, session_factory
):
    await _seed(db_session)
    before = await get_guild_memory_blob(db_session, _GUILD)
    revision_before = before.revision
    agent = _ScriptedPurgeAgent()

    result = await purge_guild_memory(
        session_factory, guild_id=_GUILD, target=KAI, now=_NOW, agent=agent
    )

    assert result.outcome == "purged"
    assert result.notes_dropped == 1
    assert result.notes_rewritten == 1
    assert result.revisions_rewritten >= 1
    stored = await _everything_stored(db_session)
    assert not KAI.id_hits(stored)
    assert not KAI.name_hits(stored)
    # Everyone and everything else survives, word for word.
    assert NIA_LINE in stored
    assert LORE in stored
    assert IDENTITY in stored
    assert NIA_NOTE in stored
    assert MIXED_NOTE_CLEAN in stored
    db_session.expire_all()
    memory = await get_guild_memory_blob(db_session, _GUILD)
    assert memory.content == MEMORY_WITHOUT_KAI
    assert memory.behavior == BEHAVIOR
    assert memory.personality == PERSONALITY
    assert memory.revision == revision_before + 1
    # The target reached the agent only through the purge prompt.
    assert all(_KAI_ID in prompt for prompt in agent.prompts)


async def test_purging_a_clean_guild_again_changes_nothing(db_session, session_factory):
    await _seed(db_session)
    await purge_guild_memory(
        session_factory, guild_id=_GUILD, target=KAI, now=_NOW, agent=_ScriptedPurgeAgent()
    )
    after_first = await _snapshot(db_session)
    agent = _ScriptedPurgeAgent()

    result = await purge_guild_memory(
        session_factory, guild_id=_GUILD, target=KAI, now=_NOW, agent=agent
    )

    assert result.outcome == "unchanged"
    assert await _snapshot(db_session) == after_first
    # Nothing mentions kai any more: only the notes batch went to the model,
    # with no block shown as editable.
    assert len(agent.contexts) == 1
    assert agent.contexts[0].editable == ()


async def test_a_guild_with_no_memory_never_calls_the_model(db_session, session_factory):
    agent = _ScriptedPurgeAgent()
    result = await purge_guild_memory(
        session_factory, guild_id=_GUILD, target=KAI, now=_NOW, agent=agent
    )
    assert result.outcome == "empty"
    assert agent.prompts == []


@pytest.mark.parametrize(
    "agent",
    [_ScriptedPurgeAgent(leave_id_in_memory=True), _ScriptedPurgeAgent(raise_error=True)],
    ids=["id-left-behind", "provider-error"],
)
async def test_a_failed_purge_leaves_every_row_as_it_was(db_session, session_factory, agent):
    await _seed(db_session)
    before = await _snapshot(db_session)

    with pytest.raises((PurgeRefused, RuntimeError)):
        await purge_guild_memory(
            session_factory, guild_id=_GUILD, target=KAI, now=_NOW, agent=agent
        )

    assert await _snapshot(db_session) == before


# -- what the validator refuses ---------------------------------------------------


def _context(**overrides) -> PurgeContext:
    values = {
        "target": KAI,
        "memory": MEMORY_WITH_KAI,
        "behavior": BEHAVIOR,
        "personality": PERSONALITY,
        "notes": (("n1", NIA_NOTE),),
    }
    values.update(overrides)
    return PurgeContext(**values)


def _ids(context: PurgeContext) -> list[str]:
    return [seg.id for segs in context.editable_by_location().values() for seg in segs]


def _output(context: PurgeContext | None = None, **overrides) -> PurgeOutput:
    context = context or _context()
    values = {"edits": scripted_edits(context)}
    values.update(overrides)
    return PurgeOutput(**values)


def test_a_clean_purge_is_accepted():
    blocks = compose_purge(_output(), _context(), retries_left=0)
    assert blocks.memory == MEMORY_WITHOUT_KAI
    assert blocks.changed_blocks == {"memory"}
    assert blocks.behavior == BEHAVIOR and blocks.personality == PERSONALITY


def _first_id() -> str:
    return _ids(_context())[0]


@pytest.mark.parametrize(
    "edits",
    [
        [SegmentEdit(id=_first_id(), action="keep")],
        [SegmentEdit(id=_first_id(), action="rewrite", text=f"someone ({_KAI_ID}) likes rust")],
        [SegmentEdit(id=_first_id(), action="rewrite", text="two\nlines")],
        [SegmentEdit(id=_first_id(), action="rewrite", text="")],
        [],
        [SegmentEdit(id=_first_id(), action="remove")] * 2,
        [SegmentEdit(id=_first_id(), action="remove"), SegmentEdit(id="memory:0", action="remove")],
        [SegmentEdit(id=_first_id(), action="remove"), SegmentEdit(id="behavior:0", action="remove")],
    ],
    ids=[
        "keeps-the-id",
        "rewrite-adds-the-id",
        "rewrite-adds-a-line",
        "empty-rewrite",
        "segment-missing",
        "segment-twice",
        "heading-not-editable",
        "unshown-block",
    ],
)
def test_unclean_output_is_retried_then_refused(edits):
    output = PurgeOutput(edits=edits)
    with pytest.raises(ModelRetry):
        compose_purge(output, _context(), retries_left=1)
    with pytest.raises(PurgeRefused):
        compose_purge(output, _context(), retries_left=0)


def test_unresolved_reasons_never_carry_the_id_or_a_name():
    for reason in (f"maybe {_KAI_ID}", "maybe Kai"):
        output = _output(unresolved=[UnresolvedItem(location="memory", reason=reason)])
        with pytest.raises(PurgeRefused):
            compose_purge(output, _context(), retries_left=0)


def test_a_surviving_name_is_retried_then_stored_and_reported():
    """Scope-cut rule 3: a listed name that survives the retries is kept and
    reported as unresolved (the request ends in review), never refused."""
    other = MEMORY_WITHOUT_KAI + "\n- kai from the other server runs the meetup."
    context = _context(memory=other)
    for edits in (
        [SegmentEdit(id=_ids(context)[0], action="keep")],
        [SegmentEdit(id=_ids(context)[0], action="rewrite", text="kai runs the meetup.")],
    ):
        with pytest.raises(ModelRetry):
            compose_purge(PurgeOutput(edits=edits), context, retries_left=1)
        blocks = compose_purge(PurgeOutput(edits=edits), context, retries_left=0)
        assert KAI.name_hits(blocks.memory) == 1
        assert [item.location for item in blocks.unresolved] == ["memory"]
    # The agent saying why up front is accepted without a retry.
    said = PurgeOutput(
        edits=[SegmentEdit(id=_ids(context)[0], action="keep")],
        unresolved=[UnresolvedItem(location="memory", reason="a different member shares the name")],
    )
    blocks = compose_purge(said, context, retries_left=1)
    assert blocks.memory == other and not blocks.changed_blocks


def test_a_block_may_never_be_emptied():
    """Scope-cut rule 1 (never reset): a block that had text keeps some."""
    context = _context(behavior="kai wants code, not prose.")
    with pytest.raises(ModelRetry):
        compose_purge(_output(context), context, retries_left=1)
    with pytest.raises(PurgeRefused):
        compose_purge(_output(context), context, retries_left=0)


async def test_an_emptied_block_fails_the_guild_with_every_row_untouched(
    db_session, session_factory
):
    await _seed(db_session, memory=f"## People\n{KAI_LINE}", behavior="kai wants code, not prose.")
    before = await _snapshot(db_session)
    with pytest.raises(PurgeRefused):
        await purge_guild_memory(
            session_factory, guild_id=_GUILD, target=KAI, now=_NOW, agent=_ScriptedPurgeAgent()
        )
    assert await _snapshot(db_session) == before


async def test_a_note_only_about_the_person_is_deleted_and_the_rest_stay_byte_identical(
    db_session, session_factory
):
    await _seed(db_session)
    others_before = {
        n.id: n.content
        for n in (await db_session.scalars(select(ChatAgentMemoryNote))).all()
        if n.content not in (KAI_NOTE, MIXED_NOTE)
    }
    result = await purge_guild_memory(
        session_factory, guild_id=_GUILD, target=KAI, now=_NOW, agent=_ScriptedPurgeAgent()
    )
    assert result.notes_dropped == 1
    db_session.expire_all()
    after = {n.id: n.content for n in (await db_session.scalars(select(ChatAgentMemoryNote))).all()}
    assert KAI_NOTE not in after.values()
    assert {i: c for i, c in after.items() if i in others_before} == others_before


def test_unresolved_locations_must_name_a_real_place():
    output = _output(unresolved=[UnresolvedItem(location="<script>", reason="shared name")])
    with pytest.raises(PurgeRefused):
        compose_purge(output, _context(), retries_left=0)


# -- the real agent wiring --------------------------------------------------------


async def test_the_agent_is_asked_again_when_its_first_answer_keeps_the_id():
    """Unmocked validator path: pydantic-ai retries on the refusal, then accepts."""
    calls: list[int] = []
    seg_id = _first_id()

    def respond(messages, info: AgentInfo) -> ModelResponse:
        calls.append(1)
        action = "keep" if len(calls) == 1 else "remove"
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {"edits": [{"id": seg_id, "action": action}]},
                )
            ]
        )

    agent = build_purge_agent(FunctionModel(respond))
    result = await agent.run("purge", deps=_context())

    assert len(calls) == 2
    assert compose_purge(result.output, _context(), retries_left=0).memory == MEMORY_WITHOUT_KAI


# -- the reviewer's cases: the edit design makes them impossible (review M1) --------


def test_bystanders_sharing_a_line_with_the_person_survive():
    line = "- Bob runs the meetup; kai co-hosts; Carol handles the wiki."
    listing = "  - Regulars: bob, kai, carol."
    memory = f"## People\n{line}\n{listing}\n- nia stays."
    context = _context(memory=memory)
    assert [seg.text for seg in context.editable_by_location()["memory"]] == ["kai co-hosts", "kai"]
    blocks = compose_purge(_output(context), context, retries_left=0)
    assert blocks.memory == (
        "## People\n- Bob runs the meetup; Carol handles the wiki.\n"
        "  - Regulars: bob, carol.\n- nia stays."
    )


def test_nothing_can_be_added_reordered_flattened_or_deduplicated():
    memory = (
        "## People\n- kai is here.\n  - nested: nia likes kai.\n- same line.\n- same line.\n"
        "## Lore\n- the truce."
    )
    context = _context(memory=memory)

    def edits(rewrite: str) -> PurgeOutput:
        out = []
        for seg in context.editable_by_location()["memory"]:
            if "nia" in seg.body:
                out.append(SegmentEdit(id=seg.id, action="rewrite", text=rewrite))
            else:
                out.append(SegmentEdit(id=seg.id, action="remove"))
        return PurgeOutput(edits=out)

    # A rewrite with a line break could add a heading: refused.
    with pytest.raises(PurgeRefused):
        compose_purge(edits("nia likes rust.\r## Lore"), context, retries_left=0)
    # A rewrite that flattens the nesting keeps its indentation anyway; order,
    # duplicates and every other byte are the original's.
    blocks = compose_purge(edits("- nested: nia likes go."), context, retries_left=0)
    assert blocks.memory == (
        "## People\n  - nested: nia likes go.\n- same line.\n- same line.\n"
        "## Lore\n- the truce."
    )


def test_a_block_naming_the_person_once_cannot_be_blanked():
    context = _context(behavior=BEHAVIOR_WITH_KAI)
    blocks = compose_purge(_output(context), context, retries_left=0)
    assert blocks.behavior == BEHAVIOR
    # There is no edit that can touch the other sentence.
    other = segments("behavior", BEHAVIOR_WITH_KAI, KAI)[0]
    with pytest.raises(PurgeRefused):
        compose_purge(
            PurgeOutput(edits=[*_output(context).edits, SegmentEdit(id=other.id, action="remove")]),
            context,
            retries_left=0,
        )


def test_a_note_that_does_not_name_the_person_is_never_changed():
    context = _context()
    for edit in (
        SegmentEdit(id="note:n1:0", action="remove"),
        SegmentEdit(id="note:n1", action="remove"),
    ):
        output = _output(
            edits=[*scripted_edits(context), edit],
            unresolved=[UnresolvedItem(location="note:n1", reason="about them unnamed")],
        )
        with pytest.raises(PurgeRefused):
            compose_purge(output, context, retries_left=0)
    flagged = _output(unresolved=[UnresolvedItem(location="note:n1", reason="about them unnamed")])
    blocks = compose_purge(flagged, context, retries_left=0)
    assert not blocks.dropped_notes and not blocks.rewritten_notes
    assert blocks.unresolved[0].location == "note:n1"


def test_an_empty_block_stays_empty_and_unshown_blocks_are_not_in_the_prompt():
    context = _context(behavior="")
    prompt = build_purge_user_message(context)
    assert "(empty)" not in prompt and PERSONALITY not in prompt
    blocks = compose_purge(_output(context), context, retries_left=0)
    assert blocks.behavior == "" and blocks.personality == PERSONALITY


async def test_a_refused_purge_leaves_the_bytes_untouched(db_session, session_factory):
    await _seed(db_session)
    before = await _snapshot(db_session)

    class _Invents(_ScriptedPurgeAgent):
        async def run(self, user_prompt, *, deps):
            edits = scripted_edits(deps)
            edits.append(SegmentEdit(id="memory:0", action="rewrite", text="## New heading"))
            return _Result(PurgeOutput(edits=edits))

    with pytest.raises(PurgeRefused):
        await purge_guild_memory(
            session_factory, guild_id=_GUILD, target=KAI, now=_NOW, agent=_Invents()
        )
    assert await _snapshot(db_session) == before


async def test_a_revision_without_the_person_gets_no_model_call_and_no_write(
    db_session, session_factory
):
    clean_rev = f"{IDENTITY}\n\n## People & Relationships\n{NIA_LINE}"
    await upsert_guild_memory_blob(
        db_session,
        guild_id=_GUILD,
        content=MEMORY_WITH_KAI,
        behavior=BEHAVIOR,
        personality=PERSONALITY,
        notes_consumed=1,
        model_name="stub-model",
        dreamed_at=_NOW - timedelta(hours=12),
    )
    await record_memory_revision(
        db_session,
        guild_id=_GUILD,
        content=clean_rev,
        behavior=BEHAVIOR,
        personality=PERSONALITY,
        revision=0,
        notes_consumed=1,
        model_name="stub-model",
    )
    await db_session.commit()
    rev_row = (await db_session.scalars(select(ChatAgentMemoryRevision))).one()
    updated_before = rev_row.updated_at
    agent = _ScriptedPurgeAgent()

    result = await purge_guild_memory(
        session_factory, guild_id=_GUILD, target=KAI, now=_NOW, agent=agent
    )

    assert result.outcome == "purged"
    assert result.model_calls == 1  # the live blocks only
    db_session.expire_all()
    revisions = (await db_session.scalars(select(ChatAgentMemoryRevision))).all()
    kept = [r for r in revisions if r.revision == 0][0]
    assert kept.content == clean_rev
    assert kept.updated_at == updated_before


# -- unresolved items from revision passes (review item 7) -------------------------


async def test_unresolved_items_from_revision_passes_reach_the_step(db_session, session_factory):
    await _seed(db_session)
    agent = _ScriptedPurgeAgent(unresolved_for_revisions=True)

    result = await purge_guild_memory(
        session_factory, guild_id=_GUILD, target=KAI, now=_NOW, agent=agent
    )

    locations = [item["location"] for item in result.as_step()["unresolved"]]
    assert any(loc.startswith("revision:") and loc.endswith("/memory") for loc in locations)


# -- every note, in batches (review item 8) ----------------------------------------


async def test_every_note_is_reviewed_in_batches_oldest_included(
    db_session, session_factory, monkeypatch
):
    from smarter_dev.web import chat_memory_purge

    monkeypatch.setattr(chat_memory_purge, "PURGE_NOTES_BATCH", 2)
    contents = [KAI_NOTE, NIA_NOTE, "nia likes tea.", "nia likes rust.", "nia ships."]
    for days_ago, content in enumerate(contents):
        await create_memory_note(
            db_session,
            guild_id=_GUILD,
            channel_id=_CHANNEL,
            content=content,
            created_at=_NOW - timedelta(days=30 - days_ago),
            day_start=_NOW - timedelta(days=30 - days_ago, hours=1),
        )
    await db_session.commit()
    agent = _ScriptedPurgeAgent()

    result = await purge_guild_memory(
        session_factory, guild_id=_GUILD, target=KAI, now=_NOW, agent=agent
    )

    assert result.model_calls == 3
    assert result.notes_reviewed == 5
    assert result.notes_dropped == 1
    assert [len(c.notes) for c in agent.contexts] == [2, 2, 1]
    db_session.expire_all()
    left = sorted(n.content for n in (await db_session.scalars(select(ChatAgentMemoryNote))).all())
    assert KAI_NOTE not in left and len(left) == 4


# -- model calls outside the lock, compare-and-set write (review answer A) ----------


async def test_the_model_runs_before_the_guild_lock_is_taken(
    db_session, session_factory, monkeypatch
):
    from smarter_dev.web import chat_memory_purge

    events: list[str] = []

    async def record_lock(session, guild_id):
        events.append("lock")

    monkeypatch.setattr(chat_memory_purge, "lock_guild_memory", record_lock)
    await _seed(db_session)

    async def mark():
        events.append("model")

    await purge_guild_memory(
        session_factory,
        guild_id=_GUILD,
        target=KAI,
        now=_NOW,
        agent=_ScriptedPurgeAgent(before_answer=mark),
    )

    assert events.count("lock") == 1
    assert events[-1] == "lock" and "model" in events


async def test_a_dream_during_the_purge_makes_it_redo_the_guild(db_session, session_factory):
    await _seed(db_session)
    dreamed = []

    async def dream_once():
        if dreamed:
            return
        dreamed.append(True)
        async with session_factory() as session:
            memory = await get_guild_memory_blob(session, _GUILD)
            memory.content = memory.content + "\n- a new line from tonight."
            memory.revision += 1
            await session.commit()

    agent = _ScriptedPurgeAgent(before_answer=dream_once)
    result = await purge_guild_memory(
        session_factory, guild_id=_GUILD, target=KAI, now=_NOW, agent=agent
    )

    assert result.outcome == "purged"
    db_session.expire_all()
    memory = await get_guild_memory_blob(db_session, _GUILD)
    # The dream's line survives: the purge redid the guild from it.
    assert "- a new line from tonight." in memory.content
    assert KAI_LINE not in memory.content


async def test_memory_that_keeps_changing_is_left_alone(db_session, session_factory):
    from smarter_dev.web.chat_memory_purge import PurgeConflict

    await _seed(db_session)

    async def dream_every_time():
        async with session_factory() as session:
            memory = await get_guild_memory_blob(session, _GUILD)
            memory.revision += 1
            await session.commit()

    before = await _snapshot(db_session)
    with pytest.raises(PurgeConflict):
        await purge_guild_memory(
            session_factory,
            guild_id=_GUILD,
            target=KAI,
            now=_NOW,
            agent=_ScriptedPurgeAgent(before_answer=dream_every_time),
        )
    after = await _snapshot(db_session)
    # Only the simulated dreams moved the revision; nothing of the purge landed.
    assert after[0][:3] == before[0][:3] and after[1:] == before[1:]


async def test_a_stopped_run_writes_nothing(db_session, session_factory):
    from smarter_dev.web.chat_memory_purge import PurgeStopped

    await _seed(db_session)
    before = await _snapshot(db_session)

    async def not_current(session):
        return False

    with pytest.raises(PurgeStopped):
        await purge_guild_memory(
            session_factory,
            guild_id=_GUILD,
            target=KAI,
            now=_NOW,
            agent=_ScriptedPurgeAgent(),
            still_current=not_current,
        )
    assert await _snapshot(db_session) == before


# -- the final notes pass ------------------------------------------------------------


async def test_the_final_notes_pass_reviews_new_and_mentioning_notes_only(
    db_session, session_factory
):
    from sqlalchemy import select

    from smarter_dev.web.chat_memory_purge import purge_guild_notes
    from smarter_dev.web.models import ProactiveScheduledWake

    db_session.add(ProactiveScheduledWake(
        guild_id=_GUILD, channel_id=_CHANNEL, note="Check the build", due_at=_NOW
    ))
    for content, created in (
        ("nia is old news.", _NOW - timedelta(days=3)),
        (KAI_NOTE, _NOW - timedelta(days=3)),
        ("someone new asked about embedded rust.", _NOW + timedelta(minutes=5)),
    ):
        await create_memory_note(
            db_session,
            guild_id=_GUILD,
            channel_id=_CHANNEL,
            content=content,
            created_at=created,
            day_start=created - timedelta(hours=1),
        )
    await db_session.commit()
    agent = _ScriptedPurgeAgent()

    result = await purge_guild_notes(
        session_factory, guild_id=_GUILD, target=KAI, now=_NOW, since=_NOW, agent=agent
    )

    reviewed = sorted(content for content_pair in agent.contexts for _, content in content_pair.notes)
    assert reviewed == sorted([KAI_NOTE, "someone new asked about embedded rust."])
    assert result.notes_dropped == 1
    assert await db_session.scalar(select(ProactiveScheduledWake)) is None


def test_a_segment_carrying_the_id_cannot_be_kept_even_with_a_reason():
    output = PurgeOutput(
        edits=[SegmentEdit(id=_first_id(), action="keep")],
        unresolved=[UnresolvedItem(location="memory", reason="shares a name")],
    )
    with pytest.raises(PurgeRefused):
        compose_purge(output, _context(), retries_left=0)


# -- names with JSON-special characters ------------------------------------------------

SPECIAL_NAMES = ['Kai "the Rustacean"', "back\\slash", "tab\there"]


@pytest.mark.parametrize("name", SPECIAL_NAMES, ids=["quote", "backslash", "tab"])
def test_a_segment_naming_a_special_character_name_is_editable_and_removed(name):
    target = PurgeTarget.build(_KAI_ID, [name])
    memory = f"## People\n{NIA_LINE}\n- {name} is deep in embedded rust."
    context = PurgeContext(target=target, memory=memory)
    assert context.editable == ("memory",)
    assert [seg.body for seg in context.editable_by_location()["memory"]] == [
        f"{name} is deep in embedded rust."
    ]
    blocks = compose_purge(_output(context), context, retries_left=0)
    assert blocks.memory == f"## People\n{NIA_LINE}"
    # A note naming them is not read-only, and is dropped.
    notes = PurgeContext(target=target, notes=(("n1", f"{name} shipped it."), ("n2", NIA_NOTE)))
    assert notes.mentioning_notes == ("n1",)
    assert compose_purge(_output(notes), notes, retries_left=0).dropped_notes == ("n1",)


def test_a_name_spanning_a_line_break_is_stored_and_reported_not_called_clean():
    target = PurgeTarget.build(_KAI_ID, ["new\nline"])
    memory = f"## People\n- regular: new\nline joined in May.\n{NIA_LINE}"
    context = PurgeContext(target=target, memory=memory)
    assert context.editable == ("memory",)
    assert context.editable_by_location()["memory"] == []  # no single segment holds it
    with pytest.raises(ModelRetry):
        compose_purge(PurgeOutput(edits=[]), context, retries_left=1)
    blocks = compose_purge(PurgeOutput(edits=[]), context, retries_left=0)
    assert blocks.memory == memory
    assert [item.location for item in blocks.unresolved] == ["memory"]


def test_a_name_with_a_full_stop_is_not_cut_into_two_sentences():
    target = PurgeTarget.build(_KAI_ID, ["Dr. Kai"])
    context = PurgeContext(target=target, behavior="Ask Dr. Kai first. Keep it short.")
    assert [seg.text for seg in context.editable_by_location()["behavior"]] == [
        "Ask Dr. Kai first."
    ]
    assert compose_purge(_output(context), context, retries_left=0).behavior == "Keep it short."


async def test_a_model_timeout_fails_the_guild_with_every_row_untouched(
    db_session, session_factory, monkeypatch
):
    import asyncio

    from smarter_dev.web import chat_memory_purge

    monkeypatch.setattr(chat_memory_purge, "PURGE_CALL_TIMEOUT_SECONDS", 0.05)
    await _seed(db_session)
    before = await _snapshot(db_session)

    async def stall():
        await asyncio.sleep(5)

    with pytest.raises(TimeoutError):
        await purge_guild_memory(
            session_factory,
            guild_id=_GUILD,
            target=KAI,
            now=_NOW,
            agent=_ScriptedPurgeAgent(before_answer=stall),
        )
    assert await _snapshot(db_session) == before


async def test_purge_rewrites_the_facts_block_too(db_session, session_factory):
    await _seed(db_session)
    memory = await get_guild_memory_blob(db_session, _GUILD)
    memory.facts = f"Server is Pine.\n{KAI_LINE}"
    await db_session.commit()

    result = await purge_guild_memory(
        session_factory,
        guild_id=_GUILD,
        target=KAI,
        now=_NOW,
        agent=_ScriptedPurgeAgent(),
    )

    assert result.outcome == "purged"
    db_session.expire_all()
    memory = await get_guild_memory_blob(db_session, _GUILD)
    assert memory.facts == "Server is Pine."
    revisions = (await db_session.scalars(select(ChatAgentMemoryRevision))).all()
    assert not any(KAI.id_hits(r.facts or "") for r in revisions)


async def test_files_only_purge_preserves_unrelated_bytes_and_replans(
    db_session, session_factory
):
    from smarter_dev.web.models import ProactiveFile

    row = ProactiveFile(
        guild_id=_GUILD,
        path=f"projects/<{_KAI_ID}:kai>/notes.md",
        content="  heading  \r\n" + KAI_LINE + "\r\n" + MIXED_NOTE + "\n",
    )
    other = ProactiveFile(guild_id=_GUILD, path="other", content="unchanged")
    db_session.add_all([row, other])
    await db_session.commit()
    key, other_id = row.id, other.id

    async def concurrent_edit():
        agent.before_answer = None
        row.content += "new line  \n"
        row.revision += 1
        await db_session.commit()

    agent = _ScriptedPurgeAgent(before_answer=concurrent_edit)
    result = await purge_guild_memory(
        session_factory, guild_id=_GUILD, target=KAI, now=_NOW, agent=agent
    )
    assert result.outcome == "purged"
    assert result.files_rewritten == 1 and result.model_calls == 2
    assert "projects" not in str(result.as_step())
    db_session.expire_all()
    cleaned = await db_session.get(ProactiveFile, key)
    assert cleaned.path.startswith("projects/item-") and cleaned.path.endswith(
        "/notes.md"
    )
    assert (
        cleaned.content
        == "  heading  \r\nnia argued about cmake; nia won.\nnew line  \n"
    )
    assert cleaned.revision == 3
    assert (await db_session.get(ProactiveFile, other_id)).revision == 1
    again = await purge_guild_memory(
        session_factory, guild_id=_GUILD, target=KAI, now=_NOW, agent=agent
    )
    assert again.outcome == "unchanged" and again.model_calls == 0


@pytest.mark.parametrize(
    "source,occupied",
    [
        ("kai", "other"),
        ("kai and nia/log", "nia/log"),
        ("kai and nia/log", "nia"),
        ("kai and nia", "nia/log"),
        ("kai/" + "x" * 196, "other"),
    ],
)
async def test_path_fallback_preserves_both_files(
    db_session, session_factory, source, occupied
):
    from smarter_dev.web.models import ProactiveFile

    row = ProactiveFile(guild_id=_GUILD, path=source, content=KAI_LINE + "\nkeep")
    other = ProactiveFile(guild_id=_GUILD, path=occupied, content="other")
    db_session.add_all([row, other])
    await db_session.commit()
    result = await purge_guild_memory(
        session_factory,
        guild_id=_GUILD,
        target=KAI,
        now=_NOW,
        agent=_ScriptedPurgeAgent(),
    )
    assert result.files_rewritten == 1
    await db_session.refresh(row)
    await db_session.refresh(other)
    assert row.content == "keep" and row.revision == 2
    assert row.path and "/" not in row.path and not KAI.mentions(row.path)
    assert row.path != occupied
    assert (other.path, other.content, other.revision) == (occupied, "other", 1)


async def test_slash_in_display_name_is_purged_from_path(db_session, session_factory):
    from smarter_dev.web.models import ProactiveFile

    row = ProactiveFile(guild_id=_GUILD, path="team/sun/moon/plan", content="unchanged")
    db_session.add(row)
    await db_session.commit()
    target = PurgeTarget.build(_KAI_ID, ["sun/moon"])
    await purge_guild_memory(
        session_factory,
        guild_id=_GUILD,
        target=target,
        now=_NOW,
        agent=_ScriptedPurgeAgent(),
    )
    await db_session.refresh(row)
    assert row.path.startswith("team/") and row.path.endswith("/plan")
    assert not target.mentions(row.path) and row.content == "unchanged"
