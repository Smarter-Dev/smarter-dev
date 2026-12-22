"""Server limits for scheduled wakes."""

from datetime import timedelta

LIMIT = 25
MIN_INTERVAL = 3600
MAX_INTERVAL = 31 * 86400
BIGINT_MAX = 2**63 - 1
LEASE = timedelta(minutes=10)
MAX_ATTEMPTS = 3
PAGE_GUILDS = 50
CATCH_UP_WINDOW = timedelta(days=7)
