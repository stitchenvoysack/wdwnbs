# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Completed regular sessions for US equity and ETF daily bars."""

from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from zoneinfo import ZoneInfo

import exchange_calendars as xcals

NEW_YORK = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class EquityCloseCutoff:
    latest_session: date
    session_dates: frozenset[date]

    def includes(self, day: date) -> bool:
        return day <= self.latest_session and day in self.session_dates


@lru_cache(maxsize=8)
def _equity_schedule(year: int) -> tuple[xcals.ExchangeCalendar, frozenset[date]]:
    # Cover the entire daily lookback, including when today is early in the year.
    calendar = xcals.get_calendar("XNYS", start=f"{year - 2}-01-01", end=f"{year + 1}-01-31")
    return calendar, frozenset(stamp.date() for stamp in calendar.sessions)


def completed_equity_sessions(now: datetime) -> EquityCloseCutoff:
    if now.utcoffset() is None:
        raise ValueError("The daily close cutoff requires a timezone-aware clock")
    local_day = now.astimezone(NEW_YORK).date()
    calendar, dates = _equity_schedule(local_day.year)
    session = calendar.date_to_session(local_day, direction="previous")
    if now < calendar.session_close(session):
        session = calendar.previous_session(session)
    return EquityCloseCutoff(session.date(), dates)
