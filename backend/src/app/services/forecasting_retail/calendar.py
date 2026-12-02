"""US retail holiday calendar (public calendar knowledge, known in advance)."""
from __future__ import annotations

from datetime import date, timedelta

MAJOR_SHOPPING_DAYS = frozenset({"thanksgiving_eve", "black_friday", "christmas_eve", "new_years_eve"})
REDUCED_TRADING_DAYS = frozenset({"new_years_day", "thanksgiving", "christmas_day"})
CHRISTMAS_SEASON = (12, 15, 12, 23)  # month/day start .. month/day end


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def holidays_for_year(year: int) -> dict[date, str]:
    thanksgiving = _nth_weekday(year, 11, 3, 4)
    return {
        date(year, 1, 1): "new_years_day",
        _last_weekday(year, 5, 0): "memorial_day",
        date(year, 7, 4): "independence_day",
        _nth_weekday(year, 9, 0, 1): "labor_day",
        thanksgiving - timedelta(days=1): "thanksgiving_eve",
        thanksgiving: "thanksgiving",
        thanksgiving + timedelta(days=1): "black_friday",
        date(year, 12, 24): "christmas_eve",
        date(year, 12, 25): "christmas_day",
        date(year, 12, 31): "new_years_eve",
    }


def retail_holidays(start: date, end: date) -> dict[date, str]:
    """Holidays in ``[start, end]`` plus one year of margin on each side for proximity features."""
    out: dict[date, str] = {}
    for year in range(start.year - 1, end.year + 2):
        out.update(holidays_for_year(year))
    return dict(sorted(out.items()))


def in_christmas_season(d: date) -> bool:
    m1, d1, m2, d2 = CHRISTMAS_SEASON
    return (d.month, d.day) >= (m1, d1) and (d.month, d.day) <= (m2, d2)
