# Scheduled wakes v1

Deploy migration `19d370c66931` (after `8cb349f007d2`) and web before the
standalone worker. All routes use the bot API key under
`/api/proactive-wakes/v1`. A missing discovery route (404) means pre-v1 web.

A route has `id` (stable schedule UUID), `guild_id` and `channel_id` (Discord
ID strings). A reminder adds `due_at` (next run, UTC ISO 8601), `note`
(1–500 characters of agent-written memory) and `attempts` (0 through 3).
Only recurring reminders add `repeat_every_seconds`, `first_due_at` (original
start, UTC ISO 8601), `runs_left` (including the current run, null for an
open-ended series) and `run_id` (UUID).
No message payloads. All successes return HTTP 200 and JSON.

| Method and path | Request and response |
| --- | --- |
| POST `/guilds/{guild_id}` | Send `channel_id`, `note` and exactly one of `at` (ISO 8601 with offset) or `delay_seconds` (positive integer). The first run must be in the future through 31 days inclusive. Optionally include `repeat_every_seconds` (integer 3600–2678400) and, only with an interval, `repeat_count` (positive integer total runs including the first). Omit the count to repeat until cancelled. Counts above the signed BIGINT capacity of 9223372036854775807 return 400. Returns a reminder. Privacy refusal returns 403. The combined 25-schedule guild cap returns 409. Each series counts once, even while leased or hidden. |
| GET `/guilds/{guild_id}?recurring=true` | Visible uncompleted reminders in time order, including leased ones. |
| DELETE `/guilds/{guild_id}/{id}` | Boolean indicating whether the whole schedule was cancelled. Cannot undo actions already taken. |
| POST `/due?recurring=true&after={guild_id}` | Omit the cursor for the first page. Returns route records ordered by guild ID (lexical), then due time and UUID. Pass the last guild ID until empty. Discovery confers no claim. |
| POST `/guilds/{guild_id}/{id}/claim?recurring=true` | A due reminder with incremented attempt and a ten-minute lease, or JSON null if unavailable. |
| POST `/guilds/{guild_id}/{id}/finish?attempt={n}&success={bool}` | Append `&run_id={uuid}` for a series only. Returns true for a changed row, false for no change, including stale run or attempt, lost-response retry, cancellation or purge. |

## Timetable and delivery

The worker takes the guild lease before claiming. It uses the run UUID
(one-time schedule UUID for single wakes) for Discord action checkpoints.
Delivery is at least once until attempt three. A crash after an external
action and before acknowledgement can repeat work. Early failures wait
out the lease. Success, third failure or third lease expiry atomically
consumes one run and either retires the schedule or advances it, resetting
attempts and lease and assigning a fresh run UUID. A failed terminal run
leaves a dead letter without note or Discord IDs for 48 hours. Polls trim
these on the first page. Opt-out is checked on list, claim and before
advancing. Cancellation and privacy purge delete even claimed schedules.

The first run plus whole intervals sets the grid. After any outage, deliver
one late run and take the first slot strictly after finish. Skipped slots
consume no runs. Deliver a final counted run even if it is years overdue,
then retire the schedule. Only one-time wakes expire seven days after
their due time. A series has no time limit. Its note stays until the series
finishes, is cancelled or is purged. The hourly unowned-guild sweep also
removes series when no worker is running.

Use a count for a regular check with a natural end. Cancel a series when
it stops being useful or a member asks to stop.

## Mixed versions and rollback

Omitting `recurring=true` on list, discovery or claim excludes series.
One-time response keys and finish parameters stay unchanged. Older v1 web
ignores the query flag and rejects recurrence fields on create. Never retry
a refused series as a one-time wake automatically. A rolled-back worker
cannot see series but they still count toward 25 (its old error says 20).
When the new worker returns, each overdue series delivers one late run.

Before web rollback, stop new recurring creates and drain or explicitly
cancel all series under the new web. Verify zero rows with `run_id IS NOT
NULL` in `proactive_scheduled_wakes`. The downgrade refuses live series.
Old web with the new schema ignores the extra columns and can consume or
expire a series as a one-time reminder.
