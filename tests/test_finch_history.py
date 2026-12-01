# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
from datetime import date, datetime, timedelta
from functools import partial
from math import log, sqrt
from statistics import stdev

import pandas as pd
import pytest

from option_desk import pipeline
from option_desk.chain import market, screener
from option_desk.config import Settings
from option_desk.finch import runner
from option_desk.schemas import ContractQuote, DeskRun, TrendLabel
from test_finch_app import make_desk  # noqa: F401 - shared signed POST/poll fixture


FRIDAY = date(2026, 12, 4)
MONDAY = date(2026, 12, 7)
LIVE_SPOT = 122.50
FRIDAY_CLOSES = [100 + 0.20 * i + (0.30 if i % 2 else 0) for i in range(61)]
MONDAY_CLOSE = 410.00  # Intentionally distinct from spot and history to move both trend and HV.


def _history_frame(include_monday):
    sessions = pd.bdate_range(end=FRIDAY, periods=62, tz="America/New_York")
    sessions = sessions[sessions.date != date(2026, 11, 26)]  # Thanksgiving Day
    closes = FRIDAY_CLOSES
    if include_monday:
        sessions = sessions.append(pd.DatetimeIndex([MONDAY], tz="America/New_York"))
        closes = FRIDAY_CLOSES + [MONDAY_CLOSE]
    return pd.DataFrame({"Close": closes}, index=sessions)


def _annualized_hv(closes, window):
    sample = closes[-(window + 1):]
    return stdev(log(right / left) for left, right in zip(sample, sample[1:])) * sqrt(252)


@pytest.mark.parametrize(
    "timestamp,provider_mode,last_session,expected_session",
    [
        pytest.param("2026-12-07T05:19:00+00:00", "present", FRIDAY, FRIDAY, id="monday-preopen"),
        pytest.param("2026-12-07T17:30:00+00:00", "present", FRIDAY, FRIDAY, id="monday-intraday"),
        pytest.param("2026-12-08T01:24:00+00:00", "present", MONDAY, MONDAY, id="monday-after-close"),
        pytest.param("2026-12-08T01:24:00+00:00", "stale", FRIDAY, MONDAY, id="monday-provider-lag"),
        pytest.param("2026-12-08T01:24:00+00:00", "refresh", MONDAY, MONDAY, id="monday-provider-refresh"),
        pytest.param("2026-12-08T01:24:00+00:00", "empty", None, MONDAY, id="monday-provider-empty"),
    ],
)
def test_completed_daily_closes_reach_signed_finch_poll(
    make_desk, monkeypatch, timestamp, provider_mode, last_session, expected_session
):
    now = datetime.fromisoformat(timestamp)
    history_calls = []

    class Instrument:
        def __init__(self, ticker):
            assert ticker == "NVDA"

        def history(self, **kwargs):
            history_calls.append(kwargs)
            if provider_mode == "empty":
                return pd.DataFrame()
            # A period-only request can still be stale after close; the bounded
            # date-range refresh sees a newly published daily candle.
            include_monday = provider_mode == "present" or (provider_mode == "refresh" and "end" in kwargs)
            return _history_frame(include_monday)

    def load_put_quotes(ticker, spot, as_of, settings):
        assert (ticker, spot, as_of) == ("NVDA", LIVE_SPOT, MONDAY)
        return [
            ContractQuote(
                contract_id="NVDA-2026-12-14-P-115",
                ticker=ticker,
                expiry=as_of + timedelta(days=7),
                dte=7,
                strike=115,
                bid=1,
                ask=1.1,
                mid=1.05,
                last=1.05,
                iv=0.40,
                delta=0.20,
                open_interest=500,
                volume=200,
                spread_pct=0.09,
            )
        ]

    monkeypatch.setattr(runner, "get_settings", lambda: Settings(llm_provider="deepseek"))
    monkeypatch.setattr(market.yf, "Ticker", Instrument)
    monkeypatch.setattr(market.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(screener, "fetch_spot", lambda ticker: LIVE_SPOT)
    monkeypatch.setattr(screener, "load_put_quotes", load_put_quotes)
    monkeypatch.setattr(pipeline, "screen_ticker", partial(screener.screen_ticker, now=now))
    monkeypatch.setattr(pipeline, "fetch_market_regime", lambda lang: None)
    monkeypatch.setattr(pipeline, "make_llm", lambda settings, endpoint: None)
    monkeypatch.setattr(pipeline, "search_web", lambda *args, **kwargs: [])

    runs = []

    def fixed_date_pipeline(tickers, as_of=None, settings=None):
        for event in pipeline.iter_desk(tickers, as_of=MONDAY, settings=settings):
            if event.type == "run_finished":
                runs.append(DeskRun.model_validate(event.data["run"]))
            yield event

    desk = make_desk(pipeline=fixed_date_pipeline)
    accepted = desk.invoke("Sell puts on NVDA, cash 55000")
    assert accepted.status_code == 202
    task_id = accepted.json()["merchant_task_id"]
    assert desk.poll(task_id).json()["status"] == "queued"
    desk.runner.process(task_id)
    response = desk.poll(task_id)
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "completed"
    # Assert Yahoo was queried rather than returning a prefiltered mock snapshot.
    if provider_mode == "present":
        assert len(history_calls) == 1
    else:
        first, refresh = history_calls
        assert "end" not in first
        assert refresh["end"] == now

    (run,) = runs
    (snap,) = run.snapshots
    assert snap.daily_close_coverage is not None
    assert snap.daily_close_coverage.last_session == last_session
    assert snap.daily_close_coverage.expected_session == expected_session
    assert snap.spot == LIVE_SPOT
    assert snap.iv_context is not None
    assert snap.iv_context.atm_iv == pytest.approx(0.40)

    text = result["message"]["content"][0]["text"]
    assert f"**NVDA @ {LIVE_SPOT:.2f}**" in text
    (coverage_line,) = [line for line in text.splitlines() if line.startswith("- Daily closes for trend/HV:")]
    if last_session is None:
        assert snap.trend_context is None
        assert snap.iv_context.hv_20 is None
        assert snap.iv_context.hv_60 is None
        assert "SMA20" not in text
        assert f"unavailable; latest completed session {expected_session} (ET)" in coverage_line
        return

    closes = FRIDAY_CLOSES + [MONDAY_CLOSE] if last_session == MONDAY else FRIDAY_CLOSES
    sma_20, sma_50 = sum(closes[-20:]) / 20, sum(closes[-50:]) / 50
    hv_20, hv_60 = _annualized_hv(closes, 20), _annualized_hv(closes, 60)
    assert snap.trend_context is not None
    assert snap.trend_context.label == (TrendLabel.FLAT if last_session == MONDAY else TrendLabel.UP)
    assert snap.trend_context.sma_20 == pytest.approx(sma_20)
    assert snap.trend_context.sma_50 == pytest.approx(sma_50)
    assert snap.iv_context.hv_20 == pytest.approx(hv_20)
    assert snap.iv_context.hv_60 == pytest.approx(hv_60)
    assert f"SMA20 {sma_20:.2f} · SMA50 {sma_50:.2f}" in text
    assert f"HV20 {hv_20:.0%} · HV60 {hv_60:.0%}" in text
    assert f"through {last_session} (ET)" in coverage_line
    if last_session != expected_session:
        assert f"stale; latest completed session {expected_session} (ET)" in coverage_line
    else:
        assert "stale" not in coverage_line
