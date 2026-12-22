"""Server limits for scheduled wakes, shared with the retention sweep."""

from datetime import timedelta

LIMIT = 25
MIN_INTERVAL = 3600
MAX_INTERVAL = 31 * 86400
MAX_RUNS = 100
SERIES_LIFETIME = timedelta(days=90)
LEASE = timedelta(minutes=10)
MAX_ATTEMPTS = 3
PAGE_GUILDS = 50
CATCH_UP_WINDOW = timedelta(days=7)
