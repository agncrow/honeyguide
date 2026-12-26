"""Schedules: start a workflow at fixed intervals or on a cron expression.

Cron expressions use the classic five fields (minute, hour, day of month, month, day of
week) in UTC. Each field accepts ``*``, numbers, ranges (``1-5``), steps (``*/15``,
``10-50/10``) and comma-separated lists. As in standard cron, when both day of month and
day of week are restricted, a day matches if *either* field matches. A field that starts
with ``*``, such as ``*/2``, does not count as restricted, so then *both* must match.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from honeyguide.core.errors import ConfigurationError

__all__ = ["CronExpression", "next_fire_time"]

_FIELDS = (
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day of month", 1, 31),
    ("month", 1, 12),
    ("day of week", 0, 7),
)


def _parse_field(text: str, name: str, low: int, high: int) -> tuple[frozenset[int], bool]:
    """Parse one cron field. Returns the allowed values and whether the field starts with ``*``."""
    values: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            raise ConfigurationError(f"cron {name} field has an empty item in {text!r}")
        step = 1
        if "/" in part:
            part, _, step_text = part.partition("/")
            if not step_text.isdigit() or int(step_text) < 1:
                raise ConfigurationError(f"cron {name} field has an invalid step in {text!r}")
            step = int(step_text)
        if part == "*":
            start, end = low, high
        elif "-" in part:
            a, _, b = part.partition("-")
            if not (a.isdigit() and b.isdigit()):
                raise ConfigurationError(f"cron {name} field has an invalid range in {text!r}")
            start, end = int(a), int(b)
        elif part.isdigit():
            start = int(part)
            end = high if step > 1 else start
        else:
            raise ConfigurationError(f"cron {name} field {text!r} is not valid")
        if start < low or end > high or start > end:
            raise ConfigurationError(f"cron {name} field {text!r} is outside {low}-{high}")
        values.update(range(start, end + 1, step))
    return frozenset(values), text.startswith("*")


@dataclass(frozen=True)
class CronExpression:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    """Day of week with 0 = Sunday ... 6 = Saturday."""
    any_day: bool
    any_weekday: bool

    @classmethod
    def parse(cls, expression: str) -> CronExpression:
        parts = expression.split()
        if len(parts) != 5:
            raise ConfigurationError(
                f"cron expression {expression!r} must have five fields: minute hour day month weekday"
            )
        parsed = [
            _parse_field(part, name, low, high)
            for part, (name, low, high) in zip(parts, _FIELDS, strict=True)
        ]
        weekdays = frozenset(0 if value == 7 else value for value in parsed[4][0])
        return cls(
            minutes=parsed[0][0],
            hours=parsed[1][0],
            days=parsed[2][0],
            months=parsed[3][0],
            weekdays=weekdays,
            any_day=parsed[2][1],
            any_weekday=parsed[4][1],
        )

    def _day_matches(self, moment: datetime) -> bool:
        if moment.month not in self.months:
            return False
        weekday = (moment.weekday() + 1) % 7  # datetime: Monday = 0; cron: Sunday = 0
        day_ok = moment.day in self.days
        weekday_ok = weekday in self.weekdays
        if self.any_day or self.any_weekday:
            return day_ok and weekday_ok
        return day_ok or weekday_ok

    def next_after(self, after: float) -> float:
        """The first matching time strictly after ``after`` (epoch seconds, UTC)."""
        start = datetime.fromtimestamp(after, UTC).replace(second=0, microsecond=0) + timedelta(minutes=1)
        day = start.replace(hour=0, minute=0)
        hours = sorted(self.hours)
        minutes = sorted(self.minutes)
        for _ in range(366 * 8 + 2):
            if self._day_matches(day):
                for hour in hours:
                    for minute in minutes:
                        candidate = day.replace(hour=hour, minute=minute)
                        if candidate >= start:
                            return candidate.timestamp()
            day += timedelta(days=1)
        raise ConfigurationError("cron expression never fires")


def next_fire_time(
    *,
    after: float,
    cron: str | None = None,
    interval_seconds: float | None = None,
    last: float | None = None,
) -> float:
    """When a schedule fires next after ``after``.

    An interval counts from ``last``, the time at which the schedule was due before, so that a
    worker that notices it a moment late does not move the times after it. Without ``last`` it
    counts from ``after``.
    """
    if cron is not None:
        return CronExpression.parse(cron).next_after(after)
    if interval_seconds is not None and interval_seconds > 0:
        if last is None or last > after:
            return after + interval_seconds
        upcoming = last + (math.floor((after - last) / interval_seconds) + 1) * interval_seconds
        return upcoming if upcoming > after else upcoming + interval_seconds
    raise ConfigurationError("a schedule needs either a cron expression or a positive interval")
