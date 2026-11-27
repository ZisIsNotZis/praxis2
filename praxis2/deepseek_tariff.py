"""Beijing-time request windows for the official DeepSeek API."""

from datetime import datetime, time, timedelta, timezone


BEIJING = timezone(timedelta(hours=8))
PEAK = ((time(9), time(12)), (time(14), time(18)))
# Nationwide statutory dates under State Council Order 795. Do not assume
# that extra days off created by shift adjustments qualify for the discount.
# The annual notices and the ordinance are linked in docs/OPERATIONS.zh.md.
STATUTORY_DAYS = {
    2026: {(1, 1), (2, 16), (2, 17), (2, 18), (2, 19), (4, 5),
           (5, 1), (5, 2), (6, 19), (9, 25), (10, 1), (10, 2), (10, 3)},
    2027: {(1, 1), (2, 5), (2, 6), (2, 7), (2, 8), (4, 5),
           (5, 1), (5, 2), (6, 9), (9, 15), (10, 1), (10, 2), (10, 3)},
}


def next_off_peak(timestamp):
    """Return the earliest allowed request time at or after timestamp."""
    local = datetime.fromtimestamp(timestamp, BEIJING)
    if local.weekday() >= 5 or (local.month, local.day) in STATUTORY_DAYS.get(local.year, ()):
        return timestamp
    for start, end in PEAK:
        if start <= local.time() < end:
            return datetime.combine(local.date(), end, BEIJING).timestamp()
    return timestamp
