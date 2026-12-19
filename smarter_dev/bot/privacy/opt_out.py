"""The AI assistant privacy control behind ``/privacy`` (#92).

``/privacy`` carries one button that opens the control: an ephemeral message
saying what the bot may read of the person's messages, what that means, and
one button for each other choice. The three choices are all messages, only
messages that @mention the bot or reply to it, and none (opted out). Discord
modals cannot hold a toggle, so the control is a message. An opt-out that
comes from a deletion offers no choice at all.

Every custom id ends with the id of the person it was shown to, and every
handler checks it against the clicking user before doing anything. The id
sent to the bot API is always the clicking user's, from the interaction,
never one read from the custom id. Ephemeral messages already reach only
their recipient; the check is what keeps a copied custom id useless.

The web app holds the state (``smarter_dev.web.chat_bot_opt_out``); a change
reaches both runtimes with their next block-list refresh, within 60 seconds.
A change that narrows what the bot reads (an opt-out, or replies and
mentions only) also applies in this process the moment the web app confirms
it, and asks for a refresh at once (#100), so the bot that showed the button
never reads past the new choice in that window. Widening waits for the next
fetch: until then the stricter choice holds, which never exposes anything.
"""

from __future__ import annotations

import logging
from typing import Any

import hikari

from smarter_dev.bot.privacy.blocked_users import get_blocked_users
from smarter_dev.bot.services.privacy_service import VISIBILITY_ALL
from smarter_dev.bot.services.privacy_service import VISIBILITY_OPTED_OUT
from smarter_dev.bot.services.privacy_service import VISIBILITY_REPLIES_AND_MENTIONS
from smarter_dev.bot.services.privacy_service import OptOut

logger = logging.getLogger(__name__)

CUSTOM_ID_PREFIX = "ai_opt_out:"
OPEN = "open"
ALL = "all"
REPLIES_AND_MENTIONS = "replies"
# The opt-out's own ids, kept so controls shown before the choices existed
# still work: set opts out, clear opts back in to all messages.
SET = "set"
CLEAR = "clear"
VISIBILITY_BY_ACTION = {
    ALL: VISIBILITY_ALL,
    REPLIES_AND_MENTIONS: VISIBILITY_REPLIES_AND_MENTIONS,
    SET: VISIBILITY_OPTED_OUT,
    CLEAR: VISIBILITY_ALL,
}

READS_ALL = "The AI assistant can read all your messages."
READS_REPLIES_AND_MENTIONS = (
    "The AI assistant reads only your messages that @mention it or reply to "
    "one of its messages."
)
OPTED_OUT = "You are opted out of the AI assistant."
OPTED_OUT_BY_DELETION = (
    "You are opted out of the AI assistant because your data was deleted at "
    "your request. That opt-out stays, so it cannot be changed here."
)
EXPLANATION = (
    "Replies and mentions only lets the AI assistant read a message of yours "
    "only when it @mentions the bot or replies to one of the bot's messages "
    "(with or without the ping); your other messages stay hidden from it, and "
    "typing its name or @everyone does not count. Opting out stops it reading "
    "or answering any of your messages. Changing this does not delete what it "
    "already holds; to have that deleted, ask an @admin or email admin@smarter.dev. "
    "Allowing more applies to new messages only."
)
NOT_YOURS = "This control belongs to someone else. Run /privacy to get your own."
UNAVAILABLE = "Your opt-out could not be read or changed just now. Try again in a minute."
OPEN_LABEL = "AI assistant privacy"
ALL_LABEL = "Read all my messages"
REPLIES_AND_MENTIONS_LABEL = "Replies and mentions only"
OPT_OUT_LABEL = "Opt out"
# Every choice in the order the control lists them: its action, label,
# button style and the line describing it once chosen.
CHOICES = (
    (VISIBILITY_ALL, ALL, ALL_LABEL, hikari.ButtonStyle.SECONDARY, READS_ALL),
    (
        VISIBILITY_REPLIES_AND_MENTIONS,
        REPLIES_AND_MENTIONS,
        REPLIES_AND_MENTIONS_LABEL,
        hikari.ButtonStyle.PRIMARY,
        READS_REPLIES_AND_MENTIONS,
    ),
    (VISIBILITY_OPTED_OUT, SET, OPT_OUT_LABEL, hikari.ButtonStyle.DANGER, OPTED_OUT),
)


def custom_id(action: str, user_id: Any) -> str:
    return f"{CUSTOM_ID_PREFIX}{action}:{user_id}"


def parse_custom_id(value: str) -> tuple[str, str] | None:
    """``(action, user id)`` for one of this control's ids, else None."""
    if not value.startswith(CUSTOM_ID_PREFIX):
        return None
    action, _, user_id = value.removeprefix(CUSTOM_ID_PREFIX).partition(":")
    if action not in (OPEN, *VISIBILITY_BY_ACTION) or not user_id:
        return None
    return action, user_id


def open_button(user_id: Any) -> hikari.impl.MessageActionRowBuilder:
    """The row ``/privacy`` adds under its summary."""
    row = hikari.impl.MessageActionRowBuilder()
    row.add_interactive_button(
        hikari.ButtonStyle.SECONDARY, custom_id(OPEN, user_id), label=OPEN_LABEL
    )
    return row


def render(state: OptOut, user_id: Any) -> tuple[str, list]:
    """The control's text and components for ``state``: the current choice,
    and one button for each other choice."""
    if state.opted_out and state.source == "purge":
        return f"**{OPTED_OUT_BY_DELETION}**\n\n{EXPLANATION}", []
    current = VISIBILITY_OPTED_OUT if state.opted_out else state.visibility
    row = hikari.impl.MessageActionRowBuilder()
    heading = READS_ALL
    for visibility, action, label, style, description in CHOICES:
        if visibility == current:
            heading = description
            continue
        row.add_interactive_button(style, custom_id(action, user_id), label=label)
    return f"**{heading}**\n\n{EXPLANATION}", [row]


async def handle_interaction(event: hikari.InteractionCreateEvent, privacy_service) -> bool:
    """Handle a click on the control. False when it is not this control's."""
    interaction = event.interaction
    if not isinstance(interaction, hikari.ComponentInteraction):
        return False
    parsed = parse_custom_id(interaction.custom_id)
    if parsed is None:
        return False
    action, shown_to = parsed
    user_id = str(interaction.user.id)
    if shown_to != user_id:
        await interaction.create_initial_response(
            hikari.ResponseType.MESSAGE_CREATE,
            NOT_YOURS,
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return True

    # Open answers with a new ephemeral message; set and clear edit the control.
    if action == OPEN:
        await interaction.create_initial_response(
            hikari.ResponseType.DEFERRED_MESSAGE_CREATE,
            flags=hikari.MessageFlag.EPHEMERAL,
        )
    else:
        await interaction.create_initial_response(
            hikari.ResponseType.DEFERRED_MESSAGE_UPDATE
        )
    try:
        if privacy_service is None:
            raise RuntimeError("no privacy service")
        if action == OPEN:
            state = await privacy_service.get_opt_out(user_id)
        else:
            state = await privacy_service.set_visibility(
                user_id, VISIBILITY_BY_ACTION[action]
            )
    except Exception as error:  # noqa: BLE001 — the person gets a sentence, not a trace
        # The type only: never who asked.
        logger.warning("AI assistant privacy %s failed (%s)", action, type(error).__name__)
        await interaction.edit_initial_response(UNAVAILABLE, components=[])
        return True
    if action != OPEN:
        apply_narrowing_now(user_id, state)
    content, components = render(state, user_id)
    await interaction.edit_initial_response(content, components=components)
    return True


def apply_narrowing_now(user_id: str, state: OptOut) -> None:
    """Apply a confirmed opt-out or switch to replies and mentions only in
    this process at once. Widening is left to the next list fetch."""
    if state.opted_out:
        get_blocked_users().block_now(user_id, state.revision)
    elif state.visibility == VISIBILITY_REPLIES_AND_MENTIONS:
        get_blocked_users().restrict_now(user_id, state.revision)
