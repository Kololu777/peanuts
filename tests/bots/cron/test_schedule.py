"""Unit tests for `bots.cron.schedule`."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from bots.cron.schedule import CronExpression, CronParseError


def test_parse_every_five_minutes() -> None:
    expr = CronExpression.parse("*/5 * * * *")
    assert expr.minutes == frozenset(range(0, 60, 5))
    assert expr.dom_wildcard is True
    assert expr.dow_wildcard is True

    dt = datetime(2026, 6, 1, 10, 3, 45, tzinfo=ZoneInfo("UTC"))
    assert expr.next_after(dt) == datetime(2026, 6, 1, 10, 5, 0, tzinfo=ZoneInfo("UTC"))


def test_next_after_is_strictly_in_future() -> None:
    expr = CronExpression.parse("0 * * * *")
    exact = datetime(2026, 6, 1, 10, 0, 0, tzinfo=ZoneInfo("UTC"))
    assert expr.matches(exact)
    assert expr.next_after(exact) == datetime(2026, 6, 1, 11, 0, 0, tzinfo=ZoneInfo("UTC"))


def test_macros() -> None:
    assert CronExpression.parse("@hourly").next_after(datetime(2026, 1, 1, 0, 0)) == datetime(2026, 1, 1, 1, 0)
    assert CronExpression.parse("@daily").next_after(datetime(2026, 1, 1, 0, 0)) == datetime(2026, 1, 2, 0, 0)
    assert CronExpression.parse("@midnight").next_after(datetime(2026, 1, 1, 0, 0)) == datetime(2026, 1, 2, 0, 0)
    assert CronExpression.parse("@monthly").next_after(datetime(2026, 1, 15, 12, 0)) == datetime(2026, 2, 1, 0, 0)
    assert CronExpression.parse("@yearly").next_after(datetime(2026, 6, 1, 0, 0)) == datetime(2027, 1, 1, 0, 0)
    # 2026-01-01 is Thursday; next Sunday is 2026-01-04
    assert CronExpression.parse("@weekly").next_after(datetime(2026, 1, 1, 0, 0)) == datetime(2026, 1, 4, 0, 0)


def test_named_months_and_weekdays_and_sunday_7() -> None:
    # 2026-01-04 is Sunday, 2026-01-05 is Monday
    sun_expr = CronExpression.parse("30 8 * JAN 7")
    assert sun_expr.days_of_week == frozenset({0})
    assert sun_expr.matches(datetime(2026, 1, 4, 8, 30))
    assert not sun_expr.matches(datetime(2026, 1, 5, 8, 30))

    weekday_expr = CronExpression.parse("0 9 * * MON-FRI")
    assert weekday_expr.days_of_week == frozenset({1, 2, 3, 4, 5})
    assert not weekday_expr.matches(datetime(2026, 1, 4, 9, 0))
    assert weekday_expr.matches(datetime(2026, 1, 5, 9, 0))

    weekend_expr = CronExpression.parse("0 10 * * 5-7")
    assert weekend_expr.days_of_week == frozenset({0, 5, 6})


def test_dom_and_dow_union_semantics() -> None:
    # 15th of month OR Monday (both restricted -> Vixie cron OR rule)
    expr = CronExpression.parse("0 12 15 * MON")
    # 2026-06-15 is Monday (both match)
    assert expr.matches(datetime(2026, 6, 15, 12, 0))
    # 2026-06-08 is Monday (DOW match)
    assert expr.matches(datetime(2026, 6, 8, 12, 0))
    # 2026-07-15 is Wednesday (DOM match)
    assert expr.matches(datetime(2026, 7, 15, 12, 0))
    # 2026-06-09 is Tuesday (neither matches)
    assert not expr.matches(datetime(2026, 6, 9, 12, 0))


def test_step_with_range_and_start_offset() -> None:
    expr = CronExpression.parse("10-30/10 2/6 * * *")
    assert expr.minutes == frozenset({10, 20, 30})
    assert expr.hours == frozenset({2, 8, 14, 20})


def test_leap_day_next_after() -> None:
    expr = CronExpression.parse("0 0 29 2 *")
    tz = ZoneInfo("Asia/Tokyo")
    nxt = expr.next_after(datetime(2026, 3, 1, 0, 0, tzinfo=tz))
    assert nxt == datetime(2028, 2, 29, 0, 0, tzinfo=tz)


def test_impossible_date_raises() -> None:
    expr = CronExpression.parse("0 0 31 2 *")
    with pytest.raises(CronParseError, match="within 8 years"):
        expr.next_after(datetime(2026, 1, 1, 0, 0))


@pytest.mark.parametrize(
    "bad_expr",
    [
        "",
        "   ",
        "* * * *",
        "* * * * * *",
        "60 * * * *",
        "-1 * * * *",
        "* 24 * * *",
        "* * 0 * *",
        "* * 32 * *",
        "* * * 13 *",
        "* * * * 8",
        "*/0 * * * *",
        "5-2 * * * *",
        "1,,2 * * * *",
        "abc * * * *",
        "@unknown",
    ],
)
def test_invalid_expressions_raise(bad_expr: str) -> None:
    with pytest.raises(CronParseError):
        CronExpression.parse(bad_expr)
