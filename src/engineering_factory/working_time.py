from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


def working_days_between(start: datetime, end: datetime, tz: ZoneInfo, days: frozenset[int]) -> int:
    first = start.astimezone(tz).date()
    last = end.astimezone(tz).date()
    crossed = (first + timedelta(days=offset) for offset in range(1, (last - first).days + 1))
    return sum(1 for day in crossed if day.weekday() in days)
