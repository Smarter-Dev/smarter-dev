"""Who a handler fire came from, read from its trigger context.

Kept apart from :mod:`smarter_dev.web.handler_agent`, which pulls in the model
stack, so the fire jobs can ask without importing it.
"""

from __future__ import annotations

# The trigger-context fields (``bot/plugins/handler_events.py``) that name the
# member whose action fired a handler: a message's author, a thread's creator,
# a joining, leaving or updated member, a reaction's user, a slash-command
# invoker.
TRIGGER_AUTHOR_FIELDS = (
    "author_id",
    "creator_id",
    "member_id",
    "reaction_user_id",
    "interaction_user_id",
)


def trigger_author_ids(trigger_context: dict) -> tuple[str, ...]:
    """The people a fire's trigger came from, as id strings."""
    return tuple(
        str(trigger_context[key])
        for key in TRIGGER_AUTHOR_FIELDS
        if trigger_context.get(key) not in (None, "")
    )
