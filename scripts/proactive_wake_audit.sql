-- What woke the proactive agent and what each wake did (#528).
--
-- For a date range: how many times Jev was asked, how many said wake, how
-- many of those wakes posted nothing, and what the silent ones did instead.
--
-- Read-only: run it as a Job against production (postgres:17-alpine, the
-- database URL from smarter-dev-secrets), never from a serving pod. It only
-- reads usage_cost_rows, inside a READ ONLY transaction that is rolled back.
--
--   psql "$DB" -v ON_ERROR_STOP=1 -v start=2026-12-01 -v end=2026-12-08 \
--        -f proactive_wake_audit.sql
--
-- start is inclusive, end exclusive, both on metered_at (UTC). The tables
-- are read from schema "skrift" unless you pass -v schema=<name>.
--
-- How the rows fit together (details are JSON; only ids, kinds and counts):
--   watcher row  operation_type 'proactive-watcher'; details.decision holds
--                Jev's verdict (provider 'typesafe' = Jev) and details.wake_id
--                is the first notification id it produced (a throwaway id
--                when it produced none).
--   agent rows   operation_type 'proactive-agent'; details.wake_id is the wake
--                (the first waking notification id), details.notification_ids
--                every waking notification, details.outcome completed|failed.
--                A wake can be attempted more than once and each attempt (and
--                each model within it) writes its own rows, all carrying the
--                same wake_id: a failed attempt has no activity keys.
-- So the wake is chosen once: the completed attempt if there is one, else the
-- latest attempt, and every count below is read from that one row. The
-- watcher row joins to it through notification_ids, which also finds a wake
-- whose watcher notification was not the first of its batch.
--
-- Per evaluation or per wake: one wake can answer several evaluations (Jev
-- judged twice, both said wake, and the notifications were batched into one
-- agent wake), so the columns are not all the same unit.
--   per evaluation (watcher rows): jev_evaluations, said_wake, abstained,
--                    wake_with_no_agent_row, wake_evaluations_with_agent_row
--   per wake (agent wakes, each counted once): agent_wakes, wakes_still_failed,
--                    wakes_without_outcome, wakes_completed, wakes_that_posted,
--                    wakes_that_posted_nothing and every silent_that_* column
-- `jev_evaluations` counts watcher rows: exact while Jev is the only model the
-- watcher reports, one per model otherwise.

BEGIN READ ONLY;
\if :{?schema}
\else
  \set schema skrift
\endif
SELECT set_config('search_path', :'schema', false);

-- 1. The counts.
--    per evaluation: jev_evaluations >= said_wake
--                    said_wake = wake_evaluations_with_agent_row + wake_with_no_agent_row
--    per wake:       agent_wakes = wakes_still_failed + wakes_without_outcome + wakes_completed
--                    wakes_completed = wakes_that_posted + wakes_that_posted_nothing
--                    wakes_that_posted_nothing = silent_that_did_something + silent_that_did_nothing
WITH jev AS (
  SELECT details->>'wake_id' AS wake_id,
         (details->'decision'->>'wake')::boolean AS said_wake,
         COALESCE((details->'decision'->>'abstained')::boolean, false) AS abstained
    FROM usage_cost_rows
   WHERE operation_type = 'proactive-watcher'
     AND metered_at >= :'start' AND metered_at < :'end'
     AND details->'decision'->>'provider' = 'typesafe'
),
agent AS (
  -- One row per wake: its completed attempt, else its latest attempt.
  SELECT DISTINCT ON (details->>'wake_id')
         details->>'wake_id' AS wake_id,
         details::jsonb->'notification_ids' AS notification_ids,
         details->>'outcome' AS outcome,
         COALESCE((details->>'responses')::int, 0) AS responses,
         COALESCE((details->>'reactions')::int, 0) AS reactions,
         COALESCE((details->>'memory_edits')::int, 0) AS memory_edits,
         COALESCE(details::jsonb->'tool_calls', '{}'::jsonb) AS tool_calls
    FROM usage_cost_rows
   WHERE operation_type = 'proactive-agent'
     AND details->>'wake_id' IS NOT NULL
     -- Not bounded by the range: a wake judged on the last day of the range
     -- may be answered after it.
   ORDER BY details->>'wake_id',
            COALESCE(details->>'outcome' = 'completed', false) DESC,
            metered_at DESC,
            operation_key DESC
),
joined AS (
  -- One row per evaluation that said wake, with its agent wake if any.
  SELECT j.wake_id, j.said_wake, j.abstained, a.wake_id AS agent_wake
    FROM jev j
    LEFT JOIN agent a ON j.said_wake AND a.notification_ids @> to_jsonb(j.wake_id)
),
wakes AS (
  -- One row per agent wake that some evaluation woke, however many did.
  SELECT a.*
    FROM agent a
   WHERE a.wake_id IN (SELECT agent_wake FROM joined)
),
completed AS (SELECT * FROM wakes WHERE outcome = 'completed'),
silent AS (SELECT * FROM completed WHERE responses = 0)
SELECT
  (SELECT count(*) FROM jev)                                       AS jev_evaluations,
  (SELECT count(*) FROM jev WHERE said_wake)                       AS said_wake,
  (SELECT count(*) FROM jev WHERE abstained)                       AS abstained,
  (SELECT count(*) FROM joined WHERE said_wake AND agent_wake IS NULL)
                                                                   AS wake_with_no_agent_row,
  (SELECT count(*) FROM joined WHERE agent_wake IS NOT NULL)       AS wake_evaluations_with_agent_row,
  (SELECT count(*) FROM wakes)                                     AS agent_wakes,
  (SELECT count(*) FROM wakes WHERE outcome = 'failed')            AS wakes_still_failed,
  (SELECT count(*) FROM wakes WHERE outcome IS DISTINCT FROM 'completed'
                                AND outcome IS DISTINCT FROM 'failed')
                                                                   AS wakes_without_outcome,
  (SELECT count(*) FROM completed)                                 AS wakes_completed,
  (SELECT count(*) FROM completed WHERE responses > 0)             AS wakes_that_posted,
  (SELECT count(*) FROM silent)                                    AS wakes_that_posted_nothing,
  (SELECT count(*) FROM silent WHERE reactions > 0)                AS silent_that_reacted,
  (SELECT count(*) FROM silent WHERE memory_edits > 0)             AS silent_that_edited_memory,
  (SELECT count(*) FROM silent WHERE tool_calls <> '{}'::jsonb)    AS silent_that_called_tools,
  (SELECT count(*) FROM silent WHERE reactions > 0 OR memory_edits > 0
                                  OR tool_calls <> '{}'::jsonb)    AS silent_that_did_something,
  (SELECT count(*) FROM silent WHERE reactions = 0 AND memory_edits = 0
                                 AND tool_calls = '{}'::jsonb)     AS silent_that_did_nothing;

-- 2. What the silent wakes did, by tool (names are the agent's own tools;
--    anything else is counted as unknown_tool).
WITH jev AS (
  SELECT details->>'wake_id' AS wake_id
    FROM usage_cost_rows
   WHERE operation_type = 'proactive-watcher'
     AND metered_at >= :'start' AND metered_at < :'end'
     AND details->'decision'->>'provider' = 'typesafe'
     AND (details->'decision'->>'wake')::boolean
),
agent AS (
  SELECT DISTINCT ON (details->>'wake_id')
         details->>'wake_id' AS wake_id,
         details::jsonb->'notification_ids' AS notification_ids,
         details->>'outcome' AS outcome,
         COALESCE((details->>'responses')::int, 0) AS responses,
         COALESCE(details::jsonb->'tool_calls', '{}'::jsonb) AS tool_calls
    FROM usage_cost_rows
   WHERE operation_type = 'proactive-agent'
     AND details->>'wake_id' IS NOT NULL
   ORDER BY details->>'wake_id',
            COALESCE(details->>'outcome' = 'completed', false) DESC,
            metered_at DESC,
            operation_key DESC
)
SELECT t.key AS tool, count(*) AS silent_wakes, sum(t.value::int) AS calls
  FROM agent a
 CROSS JOIN LATERAL jsonb_each_text(a.tool_calls) AS t
 WHERE a.outcome = 'completed' AND a.responses = 0
   -- Each agent wake once, however many evaluations woke it.
   AND EXISTS (SELECT 1 FROM jev j WHERE a.notification_ids @> to_jsonb(j.wake_id))
 GROUP BY t.key
 ORDER BY calls DESC, tool;

ROLLBACK;
