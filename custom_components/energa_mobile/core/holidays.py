"""Polish statutory holiday calendar (pure domain logic, no HA imports).

Single source of truth for non-working days shared by tariff/profiling logic
and period completeness evaluation.
"""

from __future__ import annotations

from datetime import date, timedelta
from enum import Enum


class DayType(str, Enum):
    """Classification of day for energy consumption profiling."""

    WEEKDAY = "weekday"
    WEEKEND = "weekend"


def compute_easter(year: int) -> date:
    """Compute Gregorian Easter Sunday using the Meeus/Jones/Butcher algorithm.

    Valid for all years in the Gregorian calendar.
    """
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l_val = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_val) // 451
    month = (h + l_val - 7 * m + 114) // 31
    day = ((h + l_val - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def is_polish_holiday(d: date) -> bool:
    """Check whether a date is a statutory public holiday in Poland.

    Statutory holidays (Dni wolne od pracy) under the Act of 18 January 1951:
    - 1 Jan (Nowy Rok)
    - 6 Jan (Trzech Króli)
    - Easter Sunday (Wielkanoc)
    - Easter Monday (Poniedziałek Wielkanocny)
    - 1 May (Święto Pracy)
    - 3 May (Święto Konstytucji 3 Maja)
    - Pentecost / Whit Sunday (Zielone Świątki - Easter + 49 days, always Sunday)
    - Corpus Christi (Boże Ciało - Easter + 60 days)
    - 15 Aug (Wniebowzięcie NMP / Święto Wojska Polskiego)
    - 1 Nov (Wszystkich Świętych)
    - 11 Nov (Święto Niepodległości)
    - 25 Dec (Boże Narodzenie 1. dzień)
    - 26 Dec (Boże Narodzenie 2. dzień)
    """
    # 1. Fixed-date holidays
    fixed = {
        (1, 1),
        (1, 6),
        (5, 1),
        (5, 3),
        (8, 15),
        (11, 1),
        (11, 11),
        (12, 25),
        (12, 26),
    }
    if (d.month, d.day) in fixed:
        return True

    # 2. Moveable Easter-based holidays
    easter = compute_easter(d.year)
    easter_monday = easter + timedelta(days=1)
    whit_sunday = easter + timedelta(days=49)
    corpus_christi = easter + timedelta(days=60)

    if d in (easter, easter_monday, whit_sunday, corpus_christi):
        return True

    return False


def is_non_working_day(d: date) -> bool:
    """Return True for Saturdays, Sundays, and Polish statutory holidays."""
    return d.weekday() >= 5 or is_polish_holiday(d)


def get_day_type(d: date) -> DayType:
    """Return WEEKEND for Saturdays, Sundays, and Polish holidays; WEEKDAY otherwise."""
    if is_non_working_day(d):
        return DayType.WEEKEND
    return DayType.WEEKDAY


__all__ = [
    "DayType",
    "compute_easter",
    "get_day_type",
    "is_non_working_day",
    "is_polish_holiday",
]
