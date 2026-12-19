"""Bot-API calls for the per-user privacy purge (#79).

Two endpoints on the web app, both behind the existing bot-API key:

- ``GET /api/privacy/blocked-users?visibility_version=2`` ->
  ``{"revision", "user_ids", "read_from", "directed_only_user_ids", "all_from"}``
- ``POST /api/privacy/purges/{run_id}/acks`` -> ``{"accepted": true}``; 404
  for an unknown run (the consumer then XACKs and drops the command).
- ``POST /api/privacy/opt-out/state`` and ``PUT /api/privacy/opt-out`` -> one
  person's opt-out from the AI assistant (#92), as :class:`OptOut`.
- ``PUT /api/privacy/visibility`` -> one person's choice of what the bot may
  read (all, replies and mentions only, opted out), as :class:`OptOut`.

Neither request nor response is ever logged: the list is the ids of people
who asked to be forgotten.
"""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import ValidationError

from smarter_dev.bot.privacy.blocked_users import BlockedUsersSnapshot
from smarter_dev.bot.privacy.blocked_users import first_snowflakes
from smarter_dev.bot.services.api_client import APIClient
from smarter_dev.bot.services.exceptions import APIError
from smarter_dev.shared.privacy_purge import BlockedUsers
from smarter_dev.shared.privacy_purge import PurgeAck

BLOCKED_USERS_PATH = "/privacy/blocked-users"
# The version that separates "replies and mentions only" from a full block.
VISIBILITY_VERSION = 2
OPT_OUT_PATH = "/privacy/opt-out"
VISIBILITY_PATH = "/privacy/visibility"
VISIBILITY_ALL = "all"
VISIBILITY_REPLIES_AND_MENTIONS = "replies_and_mentions"
VISIBILITY_OPTED_OUT = "opted_out"
VISIBILITIES = (VISIBILITY_ALL, VISIBILITY_REPLIES_AND_MENTIONS, VISIBILITY_OPTED_OUT)


@dataclass(frozen=True)
class OptOut:
    """One person's opt-out: ``source`` is ``opt_out`` (they can opt back
    in), ``purge`` (it comes from a deletion and stays) or None.
    ``revision`` is the block list's revision after the read or change.
    ``visibility`` is one of :data:`VISIBILITIES`."""

    opted_out: bool
    source: str | None
    revision: int | None = None
    visibility: str = VISIBILITY_ALL


class MalformedBlockedUsersResponse(ValueError):
    """The blocked-users response did not match the contract."""


class PrivacyApiService:
    """The bot's side of the privacy endpoints."""

    def __init__(self, api_client: APIClient):
        self._api_client = api_client

    async def fetch_blocked_users(self) -> BlockedUsersSnapshot:
        response = await self._api_client.get(
            BLOCKED_USERS_PATH, params={"visibility_version": VISIBILITY_VERSION}
        )
        return parse_blocked_users(response.json())

    async def get_opt_out(self, discord_user_id: str) -> OptOut:
        response = await self._api_client.post(
            f"{OPT_OUT_PATH}/state", json_data={"discord_user_id": discord_user_id}
        )
        return _opt_out(response.json())

    async def set_opt_out(self, discord_user_id: str, *, opted_out: bool) -> OptOut:
        response = await self._api_client.put(
            OPT_OUT_PATH,
            json_data={"discord_user_id": discord_user_id, "opted_out": opted_out},
        )
        return _opt_out(response.json())

    async def set_visibility(self, discord_user_id: str, visibility: str) -> OptOut:
        response = await self._api_client.put(
            VISIBILITY_PATH,
            json_data={"discord_user_id": discord_user_id, "visibility": visibility},
        )
        return _opt_out(response.json())

    async def post_purge_ack(self, run_id: str, ack: PurgeAck) -> bool:
        """Post one guild's ack. False when the run is unknown (404)."""
        try:
            await self._api_client.post(
                f"/privacy/purges/{run_id}/acks",
                json_data=ack.model_dump(mode="json"),
            )
        except APIError as error:
            if error.status_code == 404:
                return False
            raise
        return True


def parse_blocked_users(payload: object) -> BlockedUsersSnapshot:
    """Validate a blocked-users response without echoing its contents."""
    try:
        parsed = BlockedUsers.model_validate(payload)
    except ValidationError:
        # The error text would quote the offending ids; report only the fact.
        raise MalformedBlockedUsersResponse(
            "blocked-users response does not match the contract"
        ) from None
    return BlockedUsersSnapshot(
        revision=parsed.revision,
        user_ids=frozenset(parsed.user_ids),
        read_from=first_snowflakes(parsed.read_from),
        directed_only_user_ids=frozenset(parsed.directed_only_user_ids),
        all_from=first_snowflakes(parsed.all_from),
    )


def _opt_out(payload: dict) -> OptOut:
    source = payload.get("source")
    revision = payload.get("revision")
    opted_out = bool(payload["opted_out"])
    return OptOut(
        opted_out=opted_out,
        source=source if source in ("opt_out", "purge") else None,
        revision=revision if isinstance(revision, int) else None,
        visibility=_visibility(payload.get("visibility"), opted_out=opted_out),
    )


def _visibility(value: object, *, opted_out: bool) -> str:
    """The stated choice; an older server states none, so it follows the
    opt-out. An opt-out always wins over a stated choice."""
    if opted_out:
        return VISIBILITY_OPTED_OUT
    return value if value in VISIBILITIES else VISIBILITY_ALL
