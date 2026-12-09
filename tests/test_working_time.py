from datetime import datetime
from zoneinfo import ZoneInfo

from engineering_factory.working_time import working_days_between

CHI = ZoneInfo("America/Chicago")
WEEKDAYS = frozenset({0, 1, 2, 3, 4})


def chicago(month: int, day: int, hour: int = 10) -> datetime:
    return datetime(2026, month, day, hour, tzinfo=CHI)


def test_weekend_is_not_working_days() -> None:
    assert working_days_between(chicago(10, 30), chicago(11, 2), CHI, WEEKDAYS) == 1


def test_same_day_is_zero() -> None:
    assert working_days_between(chicago(11, 3, 8), chicago(11, 3, 17), CHI, WEEKDAYS) == 0


def test_end_before_start_is_zero() -> None:
    assert working_days_between(chicago(11, 5), chicago(11, 3), CHI, WEEKDAYS) == 0


def test_counts_in_the_given_zone_not_utc() -> None:
    tuesday_evening_in_chicago = datetime(2026, 12, 9, 2, 0, tzinfo=ZoneInfo("UTC"))
    assert working_days_between(chicago(12, 7, 9), tuesday_evening_in_chicago, CHI, WEEKDAYS) == 1


def test_counts_only_configured_days() -> None:
    monday_to_next_monday = working_days_between(chicago(11, 2), chicago(11, 9), CHI, frozenset({0, 2}))
    assert monday_to_next_monday == 2
