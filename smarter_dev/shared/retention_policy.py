"""The retention classes ``docs/data-retention.md`` states, as numbers code uses.

A store may keep data for less than its class allows when its function needs
it; it never keeps it for longer. User content, the permanent stores and the
usage and audit records have no number to name here: they are kept until a
deletion request, kept, or kept without message text.
"""

from __future__ import annotations

from datetime import timedelta

# In-flight work: message text held while the bot works on it is deleted when
# the work finishes, and is never kept past this backstop.
IN_FLIGHT_MAX: timedelta = timedelta(hours=6)
IN_FLIGHT_MAX_MILLISECONDS: int = int(IN_FLIGHT_MAX.total_seconds() * 1000)

# The age at which a store the hourly retention job sweeps
# (k8s/cron-retention-sweep.yaml) makes in-flight text due. One hour inside
# IN_FLIGHT_MAX because the job runs at the top of each hour: text due just
# after a run is removed by the next, so nothing outlives IN_FLIGHT_MAX.
IN_FLIGHT_SWEEP_WINDOW: timedelta = IN_FLIGHT_MAX - timedelta(hours=1)

# Operational data: rate limits, caches, dedupe claims, sign-in sessions,
# failed-job records, logs and monitoring. A counter expires with its own
# window, well inside this.
OPERATIONAL_MAX: timedelta = timedelta(days=30)

# Agent working memory. The chat agent's history, notes and topic keys expire
# this long after their last write. The proactive agent no longer shares the
# number: its own idle window is below (a fold has to land inside the model's
# cache), and the 24-hour cap below bounds both agents.
AGENT_VERBATIM_IDLE_WINDOW: timedelta = timedelta(hours=2)

# The proactive agent's model caches a conversation for one hour
# (``ANTHROPIC_CACHE_TTL`` in proactive-agent's ``models.py``). A guild history
# not written for the cache's TTL less five minutes is folded to its memory
# note alone while that cache still holds it, so the fold reads the history
# at the cache-read price (#532). The worker's ``idle.IDLE_WINDOW`` is derived
# from the same TTL.
PROACTIVE_CACHE_TTL: timedelta = timedelta(hours=1)
PROACTIVE_IDLE_WINDOW: timedelta = PROACTIVE_CACHE_TTL - timedelta(minutes=5)

# No verbatim message the agents read stays in their working history longer
# than this, however busy the server (privacy notice, "at most 24 hours").
# The chat agent's keys expire at it. The proactive histories are folded to
# the memory note when the oldest verbatim message is ``AGE_MARGIN`` short of
# it: a fold is a model call bounded at 2 minutes per model, a busy fence can
# hold the sweep for several ticks, and the notice says 24 hours, not "a
# little over". The worker folds the same way (``idle.AGE_MARGIN``).
AGENT_VERBATIM_MAX_AGE: timedelta = timedelta(hours=24)
AGENT_VERBATIM_AGE_MARGIN: timedelta = timedelta(hours=3)
AGENT_VERBATIM_AGE_FOLD_AT: timedelta = (
    AGENT_VERBATIM_MAX_AGE - AGENT_VERBATIM_AGE_MARGIN
)

# The worker folds a history it holds in Redis; the Postgres recovery copy
# (``proactive_agent_histories``) follows each save after a short debounce.
# A row the worker has not folded (it was down, or a Postgres write failed
# after a fold) is rewritten to its leading note pair by the hourly retention
# sweep once its oldest verbatim message is this old. It is later than the
# worker's fold point (3 hours inside the cap) by 45 minutes, so the sweep does not race a fold that is
# on its way: the worker's fold, its fence, a busy tick and the debounce all
# fit in it (the worker's ``idle.POSTGRES_SCRUB_AT`` is the same number and a
# test in each repo pins the arithmetic).
PROACTIVE_HISTORY_SCRUB_AT: timedelta = timedelta(hours=21, minutes=45)

# ``k8s/cron-retention-sweep.yaml`` runs at the top of every hour, and its
# ``activeDeadlineSeconds`` ends a Job 10 minutes after it starts. The scrub
# lands within two periods (one run may be skipped) and that allowance of the
# scrub age: 21:45 + 2 h + 10 min = 23:55, under the 24-hour cap.
RETENTION_SWEEP_PERIOD: timedelta = timedelta(hours=1)
RETENTION_JOB_DEADLINE: timedelta = timedelta(minutes=10)

# How often the bot looks for proactive histories past a bound. The bound is
# the window plus one tick.
PROACTIVE_IDLE_SWEEP_TICK: timedelta = timedelta(minutes=1)

# Moderation transcripts: the spam ring detector's saved copy of a swept
# conversation (``spam_ring_incidents``). Member content kept as evidence for
# the moderators; the hourly sweep deletes each row this long after it was
# written. The ``moderation_actions`` rows themselves stay, as all moderation
# records do.
MODERATION_TRANSCRIPT_MAX: timedelta = timedelta(days=90)
