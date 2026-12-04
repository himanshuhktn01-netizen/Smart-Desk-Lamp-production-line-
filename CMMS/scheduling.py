"""Deterministic simulated factory calendar and default weekly plan definitions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import IntEnum
import math


FACTORY_CALENDAR_ORIGIN = datetime(2024, 1, 1, tzinfo=timezone.utc)
SECONDS_PER_FACTORY_DAY = 24 * 60 * 60
DEFAULT_RECURRENCE_INTERVAL_DAYS = 7


class Weekday(IntEnum):
    MONDAY = 0
    TUESDAY = 1
    WEDNESDAY = 2
    THURSDAY = 3
    FRIDAY = 4
    SATURDAY = 5
    SUNDAY = 6


@dataclass(frozen=True)
class DefaultWeeklyPlan:
    machine_id: str
    weekday: Weekday
    duration_minutes: int
    name: str
    instructions: str


DEFAULT_WEEKLY_PLANS = (
    DefaultWeeklyPlan(
        "M01", Weekday.MONDAY, 25, "Weekly preventive maintenance",
        "Inspect and service the aluminium base station.",
    ),
    DefaultWeeklyPlan(
        "M02", Weekday.MONDAY, 20, "Weekly preventive maintenance",
        "Inspect and service the adjustable arm station.",
    ),
    DefaultWeeklyPlan(
        "M03", Weekday.TUESDAY, 30, "Weekly preventive maintenance",
        "Inspect and service the plastic housing station.",
    ),
    DefaultWeeklyPlan(
        "M04", Weekday.TUESDAY, 25, "Weekly preventive maintenance",
        "Inspect and service the LED module station.",
    ),
    DefaultWeeklyPlan(
        "M05", Weekday.WEDNESDAY, 20, "Weekly preventive maintenance",
        "Inspect and service the final assembly station.",
    ),
    DefaultWeeklyPlan(
        "M06", Weekday.WEDNESDAY, 30, "Weekly preventive maintenance",
        "Inspect and service the final testing station.",
    ),
    DefaultWeeklyPlan(
        "M07", Weekday.THURSDAY, 15, "Weekly preventive maintenance",
        "Inspect and service the packaging station.",
    ),
)


def factory_datetime(simulation_seconds: float) -> datetime:
    """Map persisted engine simulated seconds to the deterministic factory calendar."""

    if not math.isfinite(simulation_seconds) or simulation_seconds < 0:
        raise ValueError("simulation time must be non-negative")
    return FACTORY_CALENDAR_ORIGIN + timedelta(seconds=simulation_seconds)


def next_scheduled_day(
    *,
    simulation_seconds: float,
    weekday: int,
    recurrence_interval_days: int,
) -> int:
    """Return the next aligned factory-calendar day not earlier than simulation time."""

    validate_schedule(weekday, recurrence_interval_days, 1)
    if not math.isfinite(simulation_seconds) or simulation_seconds < 0:
        raise ValueError("simulation time must be finite and non-negative")
    current_day = int(simulation_seconds // SECONDS_PER_FACTORY_DAY)
    interval_weeks = recurrence_interval_days // 7
    candidate_week = current_day // 7
    while True:
        if candidate_week % interval_weeks == 0:
            candidate_day = candidate_week * 7 + weekday
            if candidate_day >= current_day:
                scheduled_seconds = candidate_day * SECONDS_PER_FACTORY_DAY
                if scheduled_seconds >= simulation_seconds:
                    return candidate_day
        candidate_week += 1


def validate_schedule(weekday: int, recurrence_interval_days: int, duration: int) -> None:
    """Reject weekday, interval, or duration values that cannot form a weekly schedule."""

    if isinstance(weekday, bool) or not isinstance(weekday, int) or not 0 <= weekday <= 6:
        raise ValueError("scheduled weekday must be an integer from 0 (Monday) to 6")
    if (
        isinstance(recurrence_interval_days, bool)
        or not isinstance(recurrence_interval_days, int)
        or recurrence_interval_days <= 0
        or recurrence_interval_days % 7 != 0
    ):
        raise ValueError("recurrence interval must be a positive multiple of 7 days")
    if isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0:
        raise ValueError("planned maintenance duration must be a positive integer")
