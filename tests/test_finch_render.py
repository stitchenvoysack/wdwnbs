# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
from datetime import date, datetime, timezone

import pytest

from option_desk.finch.parse import DeskRequest
from option_desk.finch.render import render_capabilities, render_run
from option_desk.replay import iter_replay
from option_desk.schemas import DailyCloseCoverage, DeltaBucket, DeskRun, QuoteProvenance, QuoteSource
from tests.test_payoff import _spread_snap


def _run(scenario: str, lang: str) -> DeskRun:
    finished = [event for event in iter_replay(scenario, lang) if event.type == "run_finished"]
    return DeskRun.model_validate(finished[0].data["run"])


def test_open_decision_comes_first_with_payoff_and_disclaimer():
    run = _run("reduce-risk", "en")
    request = DeskRequest(tickers=["NVDA"], cash=55_000, language="en")
    text = render_run(run, request)
    assert text.startswith("### Cash-secured put desk")
    assert text.index("#### Decision") < text.index("#### Candidates")
    assert "**NVDA — OPEN**" in text
    assert "Expiration P/L" in text
    assert "Not investment advice." in text
    assert "replay (recorded proposal)" not in text
    assert len(text.encode("utf-8")) < 16_000


def test_hard_gate_renders_skip_in_chinese():
    run = _run("hard-gate", "zh")
    request = DeskRequest(tickers=["NVDA"], cash=55_000, language="zh")
    text = render_run(run, request)
    assert "### 卖 Put 决策台" in text
    assert "**NVDA — SKIP**" in text
    assert "硬性跳过" in text
    assert "不构成投资建议" in text


def test_dropped_tickers_are_called_out():
    run = _run("reduce-risk", "en")
    request = DeskRequest(tickers=["NVDA"], cash=55_000, language="en", dropped=["AMD"])
    assert "skips AMD" in render_run(run, request)


def test_ticker_without_a_chain_still_gets_a_skip_line():
    run = _run("reduce-risk", "zh")
    request = DeskRequest(tickers=["NVDA", "TSLA"], cash=55_000, language="zh")
    text = render_run(run, request)
    assert "**TSLA — SKIP**" in text
    assert "没拿到这只标的的期权链" in text


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_quote_provenance_for_both_spread_legs(lang):
    run = _run("reduce-risk", lang)
    snap = _spread_snap()
    bucket = DeltaBucket.STANDARD
    cand = snap.buckets[bucket]
    received = datetime(2026, 9, 2, 14, 32, 7, tzinfo=timezone.utc)
    traded = datetime(2026, 9, 2, 14, 29, 12, tzinfo=timezone.utc)
    short_meta = QuoteProvenance(
        provider="Yahoo Finance (yfinance)",
        snapshot_received_at=received,
        last_trade_at=datetime(2026, 9, 2, 14, 28, 11, tzinfo=timezone.utc),
    )
    short = cand.csp.model_copy(update={"provenance": short_meta})
    long = cand.spread.long.model_copy(update={
        "provenance": short_meta.model_copy(update={"last_trade_at": traded}),
        "quote_source": QuoteSource.LAST, "bid": 0.0, "ask": 0.0, "last": 0.25,
    })
    spread = cand.spread.model_copy(update={"short": short, "long": long})
    snap.buckets[bucket] = cand.model_copy(update={"csp": short, "spread": spread})
    run = run.model_copy(update={"snapshots": [snap]})
    text = render_run(run, DeskRequest(tickers=["NVDA"], cash=55_000, language=lang))

    short_label, long_label = ("空头腿", "多头腿") if lang == "zh" else ("Short leg", "Long leg")
    short_line = next(line for line in text.splitlines() if line.startswith(f"  - {short_label}"))
    long_line = next(line for line in text.splitlines() if line.startswith(f"  - {long_label}"))
    assert f"`{long.contract_id}`" in long_line
    for line in (short_line, long_line):
        assert "Yahoo Finance (yfinance)" in line
        assert "2026-09-02 14:32:07 UTC" in line
    if lang == "zh":
        assert "买/卖价 1.00/1.10" in text
        assert "市场买卖报价时间：数据源未提供" in short_line
        assert "估算口径：买卖报价中间价" in short_line
        assert "末笔成交价 0.25" in long_line
        assert "末笔成交时间：2026-09-02 14:29:12 UTC" in long_line
    else:
        assert "Bid/Ask 1.00/1.10" in text
        assert "Market bid/ask time: not provided by the source" in short_line
        assert "Pricing basis: bid/ask midpoint" in short_line
        assert "Last trade 0.25" in long_line
        assert "Last trade time: 2026-09-02 14:29:12 UTC" in long_line
    assert "14:28:11" not in text  # the short leg's last trade cannot time-stamp bid/ask
    assert "14:29:12" not in short_line
    assert "0.00/0.00" not in text


def test_last_price_without_trade_time_does_not_reuse_snapshot_time():
    run = _run("reduce-risk", "en")
    quote = run.snapshots[0].buckets[DeltaBucket.STANDARD].csp
    quote.quote_source = QuoteSource.LAST
    quote.bid = quote.ask = 0.0
    quote.last = quote.mid
    quote.provenance = QuoteProvenance(
        provider="Yahoo Finance (yfinance)",
        snapshot_received_at=datetime(2026, 9, 2, 14, 32, 7, tzinfo=timezone.utc),
    )
    text = render_run(run, DeskRequest(tickers=["NVDA"], cash=55_000, language="en"))
    assert f"Last trade {quote.last:.2f}" in text
    assert "0.00/0.00" not in text
    assert "Snapshot received: 2026-09-02 14:32:07 UTC · Last trade time: not provided by the source" in text


def test_legacy_quote_does_not_infer_metadata_from_run_timestamp():
    run = _run("reduce-risk", "en")
    text = render_run(run, DeskRequest(tickers=["NVDA"], cash=55_000, language="en"))
    assert "Source: not recorded · Snapshot received: not recorded · Market bid/ask time: not recorded" in text
    assert "Chain fetched" not in text
    assert run.fetched_at.strftime("%Y-%m-%d %H:%M") not in text


@pytest.mark.parametrize(
    ("day", "detail"),
    [
        (7, "截至 2026-12-07（美东时间）"),
        (4, "截至 2026-12-04（美东时间）；数据滞后，最近已收盘交易日为 2026-12-07（美东时间）"),
        (None, "无可用数据；最近已收盘交易日为 2026-12-07（美东时间）"),
    ],
)
def test_daily_close_coverage_renders_in_chinese(day, detail):
    run = _run("reduce-risk", "zh")
    run.snapshots[0].daily_close_coverage = DailyCloseCoverage(
        expected_session=date(2026, 12, 7), last_session=date(2026, 12, day) if day is not None else None,
    )
    text = render_run(run, DeskRequest(tickers=["NVDA"], cash=55_000, language="zh"))
    assert f"- 趋势及历史波动率（HV）的日收盘数据：{detail}" in text.splitlines()


def test_capabilities_mention_both_books_and_limit():
    en = render_capabilities("en", 3)
    zh = render_capabilities("zh", 3)
    assert "Cash-secured puts" in en and "Covered calls" in en and "Up to 3 tickers" in en
    assert "备兑 Call" in zh and "最多 3 个标的" in zh
