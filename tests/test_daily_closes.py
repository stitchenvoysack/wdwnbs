# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
from datetime import date, datetime, timezone

import pandas as pd
import pytest

from option_desk.calendar.sessions import completed_equity_sessions
from option_desk.chain import market


@pytest.mark.parametrize(
    ("clock", "expected"),
    [
        ("2026-12-07T05:19:29+00:00", "2026-12-04"),  # Monday before the open
        ("2026-12-07T20:59:59+00:00", "2026-12-04"),  # Monday regular session still open
        ("2026-12-07T21:00:00+00:00", "2026-12-07"),  # regular close with EST offset
        ("2026-12-08T01:24:53+00:00", "2026-12-07"),  # UTC has rolled over; ET has not
        ("2026-12-06T22:00:00+00:00", "2026-12-04"),  # Sunday
        ("2026-11-26T22:00:00+00:00", "2026-11-25"),  # Thanksgiving
        ("2026-11-27T17:59:59+00:00", "2026-11-25"),  # before 13:00 ET early close
        ("2026-11-27T18:00:00+00:00", "2026-11-27"),  # Black Friday early close
        ("2026-06-15T20:00:00+00:00", "2026-06-15"),  # regular close with EDT offset
    ],
)
def test_equity_cutoff_matches_exchange_schedule(clock, expected):
    cutoff = completed_equity_sessions(datetime.fromisoformat(clock))
    assert cutoff.latest_session == date.fromisoformat(expected)
    assert cutoff.includes(cutoff.latest_session)
    assert not cutoff.includes(date(2026, 11, 26))


def test_equity_cutoff_rejects_naive_clock():
    with pytest.raises(ValueError, match="timezone-aware"):
        completed_equity_sessions(datetime(2026, 12, 7, 15))


def test_completed_closes_use_sorted_et_sessions_and_only_valid_prices(monkeypatch):
    # UTC stamps cross a calendar-day boundary. Saturday, today's unfinished bar,
    # duplicates with invalid values, and non-finite closes must not affect coverage.
    history = pd.DataFrame(
        {"Close": [701.0, 730.0, 999.0, 698.0, float("inf"), float("nan"), 0.0]},
        index=pd.to_datetime([
            "2026-12-05T00:00Z", "2026-12-07T05:00Z", "2026-12-05T05:00Z",
            "2026-12-04T00:00Z", "2026-12-05T00:00Z", "2026-12-03T00:00Z",
            "2026-12-02T00:00Z",
        ]),
    )
    calls = []

    class Yahoo:
        def history(self, **kwargs):
            calls.append(kwargs)
            return history

    monkeypatch.setattr(market.yf, "Ticker", lambda ticker: Yahoo())
    closes, coverage = market.fetch_completed_closes("SPY", now=datetime(2026, 12, 7, 19, tzinfo=timezone.utc))
    assert closes == [698.0, 701.0]
    assert coverage.last_session == coverage.expected_session == date(2026, 12, 4)
    assert calls == [{"interval": "1d", "auto_adjust": True, "prepost": False, "period": "8mo"}]


def test_failed_refresh_keeps_original_dated_closes(monkeypatch):
    initial = pd.DataFrame({"Close": [728.08]}, index=pd.to_datetime(["2026-12-04"]))
    now = datetime(2026, 12, 8, 1, 24, tzinfo=timezone.utc)
    calls = []

    class Yahoo:
        def history(self, **kwargs):
            calls.append(kwargs)
            if len(calls) > 1:
                raise TimeoutError
            return initial

    monkeypatch.setattr(market.yf, "Ticker", lambda ticker: Yahoo())
    monkeypatch.setattr(market.time, "sleep", lambda pause: None)
    closes, coverage = market.fetch_completed_closes("SPY", now=now)
    assert closes == [728.08]
    assert coverage.last_session == date(2026, 12, 4)
    assert coverage.expected_session == date(2026, 12, 7)
    assert calls[1]["start"] == "2026-04-07"
    assert calls[1]["end"] == now
    assert len(calls) == 2
