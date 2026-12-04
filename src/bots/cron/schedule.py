"""Standard 5-field cron expression parser and next-run calculator (stdlib only)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

_MACROS: dict[str, str] = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}

_MONTH_NAMES: dict[str, int] = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}

_DOW_NAMES: dict[str, int] = {
    "SUN": 0,
    "MON": 1,
    "TUE": 2,
    "WED": 3,
    "THU": 4,
    "FRI": 5,
    "SAT": 6,
}


class CronParseError(ValueError):
    """Raised when a cron expression is syntactically or semantically invalid."""


def _parse_atom(
    token: str,
    *,
    min_value: int,
    max_value: int,
    names: dict[str, int] | None,
    field_name: str,
) -> int:
    upper = token.upper()
    if names is not None and upper in names:
        return names[upper]
    try:
        value = int(token)
    except ValueError as exc:
        raise CronParseError(f"Invalid value {token!r} in {field_name} field") from exc
    if value < min_value or value > max_value:
        raise CronParseError(f"Value {value} out of range [{min_value}, {max_value}] in {field_name} field")
    return value


def _parse_field(
    expr: str,
    *,
    min_value: int,
    max_value: int,
    names: dict[str, int] | None = None,
    normalize_seven_to_zero: bool = False,
    field_name: str,
) -> tuple[frozenset[int], bool]:
    """Parse one cron field into (allowed values, is_unrestricted_wildcard)."""
    if not expr:
        raise CronParseError(f"Empty {field_name} field")

    is_wildcard = expr == "*"
    values: set[int] = set()

    for raw_part in expr.split(","):
        if not raw_part:
            raise CronParseError(f"Empty list item in {field_name} field: {expr!r}")

        if "/" in raw_part:
            pieces = raw_part.split("/")
            if len(pieces) != 2 or not pieces[0] or not pieces[1]:
                raise CronParseError(f"Invalid step syntax {raw_part!r} in {field_name} field")
            base_part, step_str = pieces
            try:
                step = int(step_str)
            except ValueError as exc:
                raise CronParseError(f"Invalid step {step_str!r} in {field_name} field") from exc
            if step <= 0:
                raise CronParseError(f"Step must be >= 1 in {field_name} field, got {step}")
        else:
            base_part = raw_part
            step = 1

        if base_part == "*":
            start, end = min_value, max_value
        elif "-" in base_part:
            bounds = base_part.split("-")
            if len(bounds) != 2 or not bounds[0] or not bounds[1]:
                raise CronParseError(f"Invalid range {base_part!r} in {field_name} field")
            start = _parse_atom(
                bounds[0],
                min_value=min_value,
                max_value=max_value,
                names=names,
                field_name=field_name,
            )
            end = _parse_atom(
                bounds[1],
                min_value=min_value,
                max_value=max_value,
                names=names,
                field_name=field_name,
            )
            if start > end:
                raise CronParseError(f"Range start {start} exceeds end {end} in {field_name} field")
        else:
            start = _parse_atom(
                base_part,
                min_value=min_value,
                max_value=max_value,
                names=names,
                field_name=field_name,
            )
            end = max_value if "/" in raw_part else start

        for v in range(start, end + 1, step):
            values.add(0 if (normalize_seven_to_zero and v == 7) else v)

    if not values:
        raise CronParseError(f"Field {field_name} matched no values: {expr!r}")

    return frozenset(values), is_wildcard


def _cron_dow(dt: datetime) -> int:
    """Convert Python weekday (Mon=0..Sun=6) to cron weekday (Sun=0, Mon=1..Sat=6)."""
    return (dt.weekday() + 1) % 7


@dataclass(frozen=True)
class CronExpression:
    """Parsed 5-field cron schedule (`minute hour dom month dow`)."""

    raw: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]
    dom_wildcard: bool
    dow_wildcard: bool

    @classmethod
    def parse(cls, expression: str) -> CronExpression:
        """Parse a 5-field cron string or standard @macro."""
        raw = expression.strip()
        if not raw:
            raise CronParseError("Cron expression cannot be empty")

        expanded = _MACROS.get(raw.lower(), raw)
        parts = expanded.split()
        if len(parts) != 5:
            raise CronParseError(
                f"Expected 5 fields (minute hour day-of-month month day-of-week), got {len(parts)}: {expression!r}"
            )

        minutes, _ = _parse_field(parts[0], min_value=0, max_value=59, field_name="minute")
        hours, _ = _parse_field(parts[1], min_value=0, max_value=23, field_name="hour")
        dom, dom_wildcard = _parse_field(parts[2], min_value=1, max_value=31, field_name="day-of-month")
        months, _ = _parse_field(parts[3], min_value=1, max_value=12, names=_MONTH_NAMES, field_name="month")
        dow, dow_wildcard = _parse_field(
            parts[4],
            min_value=0,
            max_value=7,
            names=_DOW_NAMES,
            normalize_seven_to_zero=True,
            field_name="day-of-week",
        )

        return cls(
            raw=raw,
            minutes=minutes,
            hours=hours,
            days_of_month=dom,
            months=months,
            days_of_week=dow,
            dom_wildcard=dom_wildcard,
            dow_wildcard=dow_wildcard,
        )

    def _day_matches(self, dt: datetime) -> bool:
        dom_ok = dt.day in self.days_of_month
        dow_ok = _cron_dow(dt) in self.days_of_week
        if self.dom_wildcard and self.dow_wildcard:
            return True
        if self.dom_wildcard:
            return dow_ok
        if self.dow_wildcard:
            return dom_ok
        # Standard Vixie cron semantics: when both DOM and DOW are restricted, either match fires.
        return dom_ok or dow_ok

    def matches(self, dt: datetime) -> bool:
        """Return True if the given datetime's minute/hour/date matches this schedule."""
        return dt.month in self.months and self._day_matches(dt) and dt.hour in self.hours and dt.minute in self.minutes

    def next_after(self, after: datetime) -> datetime:
        """Return the earliest datetime strictly after `after` matching this schedule.

        The returned datetime has second=0, microsecond=0, and preserves `after.tzinfo`.
        """
        candidate = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        max_year = candidate.year + 8
        min_hour = min(self.hours)
        min_minute = min(self.minutes)

        while candidate.year <= max_year:
            if candidate.month not in self.months:
                if candidate.month == 12:
                    candidate = candidate.replace(
                        year=candidate.year + 1,
                        month=1,
                        day=1,
                        hour=min_hour,
                        minute=min_minute,
                    )
                else:
                    candidate = candidate.replace(
                        month=candidate.month + 1,
                        day=1,
                        hour=min_hour,
                        minute=min_minute,
                    )
                continue

            if not self._day_matches(candidate):
                next_day = candidate + timedelta(days=1)
                candidate = next_day.replace(hour=min_hour, minute=min_minute)
                continue

            if candidate.hour not in self.hours:
                higher_hours = [h for h in self.hours if h > candidate.hour]
                if higher_hours:
                    candidate = candidate.replace(hour=min(higher_hours), minute=min_minute)
                else:
                    next_day = candidate + timedelta(days=1)
                    candidate = next_day.replace(hour=min_hour, minute=min_minute)
                continue

            if candidate.minute not in self.minutes:
                higher_minutes = [m for m in self.minutes if m > candidate.minute]
                if higher_minutes:
                    candidate = candidate.replace(minute=min(higher_minutes))
                else:
                    next_hour = candidate + timedelta(hours=1)
                    candidate = next_hour.replace(minute=min_minute)
                continue

            return candidate

        raise CronParseError(f"No matching run time found within 8 years for expression: {self.raw!r}")
