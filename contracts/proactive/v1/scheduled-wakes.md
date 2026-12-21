# Scheduled wakes v1

Deploy migration `98d453bc21ae` and the web routes before the standalone
worker. All routes below use the bot API key and the prefix
`/api/proactive-wakes/v1`. A missing discovery route (404) means old web.

A route record has `id` (UUID), `guild_id` and `channel_id` (Discord ID
strings). A reminder adds `due_at` (UTC ISO 8601), `note` (1–500 characters
of agent-written memory) and `attempts` (0 through 3). No message payloads.
All successes return HTTP 200 and JSON.

| Method and path | Request and response |
| --- | --- |
| POST `/guilds/{guild_id}` | Send `channel_id`, `note` and exactly one of `at` (ISO 8601 with offset) or `delay_seconds` (positive integer). Returns a reminder. Time must be in the future through 31 days inclusive. A privacy refusal returns 403 and the 20-reminder cap returns 409. |
| GET `/guilds/{guild_id}` | Visible uncompleted reminders in time order, including leased ones. |
| DELETE `/guilds/{guild_id}/{id}` | Boolean indicating whether a reminder was cancelled. Cannot undo actions already taken. |
| POST `/due?after={guild_id}` | Omit the cursor for the first page. Returns route records ordered by guild ID (lexical), then due time and UUID. Pass the last guild ID until the response is empty. Discovery confers no claim. |
| POST `/guilds/{guild_id}/{id}/claim` | A due reminder with an incremented attempt number and a ten-minute lease, or JSON null if unavailable. |
| POST `/guilds/{guild_id}/{id}/finish?attempt={n}&success={bool}` | Delete on success. Failures wait out the lease. Returns true for a changed row, false for no change, including a prior purge or a stale attempt. |

The worker can catch up through seven days after the scheduled time.
A wake more than seven days overdue is dropped and never fires. The first
page of each poll deletes those rows. The hourly retention
sweep clears all reminders for guilds the worker no longer owns.

The worker takes the normal guild lease before claiming. A retry after an
interruption uses the same UUID for Discord action checkpoints. Delivery is
at least once until the third attempt. A crash after an external side effect
and before acknowledgement can repeat work. A third failure or expired
third lease leaves a dead letter with no note or Discord IDs. First-page
polls trim these after 48 hours. Cancellation and privacy purge remove
claimed rows too. A delayed finish can never recreate a row.
