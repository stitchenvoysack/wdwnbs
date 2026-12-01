# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
from __future__ import annotations

import time
from dataclasses import dataclass

from langchain_core.messages import HumanMessage, SystemMessage

from option_desk.agents.structured import ModelCall, StructuredOutputError, invoke_structured_traced
from option_desk.chain.quality import breach_exceeds_delta
from option_desk.config import Settings
from option_desk.i18n import (
    iv_regime_label,
    language_instruction,
    localize_hard_reason,
    market_label,
    normalize_lang,
)
from option_desk.payoff import attach_payoffs
from option_desk.schemas import (
    DeltaBucket,
    DeskAction,
    DeskMode,
    DeskLLMResult,
    DeskOutput,
    EventAction,
    IvRegime,
    MarketLabel,
    MarketRegime,
    ScoutedEvent,
    Structure,
    TickerDecision,
    TickerSnapshot,
    TrendLabel,
)

SYSTEM = """You are the portfolio manager of a narrow US equity put-selling desk.

Universe is only the tickers in the snapshot. Strategy: sell 3-9 DTE puts, cash-secured or bull put spreads.
Delta 0.20 is the default home base (standard). conservative (~0.10-0.12) is allowed to buy gap cushion.
You MUST pick contract_id from the provided delta buckets. Never invent a strike or expiry.
If a bucket is marked quote=last, premium is a last trade not bid/ask mid — say so in why and tell the user to confirm live NBBO before sending an order.

Hard rules:
- If calendar.hard_skip is true (earnings or FOMC in the holding window): action=SKIP. Do not open a smaller-delta put instead.
- Export-control / hyperscaler-capex gap events labeled skip: SKIP, not conservative.
- CPI/NFP/PCE or events labeled reduce: prefer conservative, or standard + BULL_PUT_SPREAD.
- Events labeled spread_only: structure must be BULL_PUT_SPREAD if a spread exists, else SKIP.
- ignore events do not change the default: OPEN standard CSP if that delta bucket has a candidate.
- CLOSE_EARLY is only valid when the user has an existing position; this CLI has no position feed, so do not use it.
- assignment_ok must be true only if the chosen strike is still a price you would buy the stock.
- SKIP is allowed only for: calendar.hard_skip; an event labeled skip; spread_only with no valid spread; no candidate or not enough cash; or a stock-specific fundamental reason you would not own the shares even at the conservative strike, which you must name. Start why with the rule that forced the SKIP.
- Reduce signals never justify SKIP, alone or stacked: trend DOWN, market CAUTION/RISK_OFF, iv_regime LOW/HIGH/RICH, inside_EM, hist_breach_elevated=yes, soft macro, events labeled reduce. A recent sell-off or high IV does not by itself make a strike unownable. Handle them by choosing conservative; a BULL_PUT_SPREAD on it is allowed when you want the gap capped.
- Respect cash: sum of CSP assignment_cash across OPEN CSP names cannot exceed cash. Prefer SKIP on the second name rather than over-assign.
- Compare premium_per_contract between buckets when recommending conservative; mention the tradeoff.
- iv_regime is this ticker's option IV versus its own 20-day realized vol, NOT a historical IV percentile. LOW = options cheap vs recent stock vol; RICH = expensive. Prefer conservative or SKIP when LOW; do not treat HIGH/RICH as a reason to ignore calendar or events.
- expected_move is 1-sigma: spot * IV * sqrt(DTE/365). If inside_expected_move is true, the short strike still sits inside that band — say so. Prefer conservative when standard is inside EM and conservative is outside.
- contract score is a 0-100 ranking aid among the provided buckets. Never invent a strike to chase a higher score.
- market.regime is VIX + SPY/QQQ trend. CAUTION/RISK_OFF: prefer conservative. Never hard-SKIP solely on market regime.
- trend is this ticker's own spot vs its 20/50-day averages. DOWN (spot below both, 20 below 50): prefer conservative or a spread; say so. Never hard-SKIP solely on trend.
- hist_breach is the share of past windows of the same length (last ~8 months of closes) in which the stock fell past this strike, as a fraction like delta (0.13 = 13%). Delta is the market's implied odds of finishing ITM. ratio_to_delta and hist_breach_elevated are precomputed; use them, do not recompute. Only hist_breach_elevated=yes (ratio >= 1.5) means the stock has moved more than the option price implies: prefer conservative and mention it. A ratio below 1 means history breached less often than delta implies; never describe it as above delta. It is a backward-looking base rate, not a forecast.
- beyond_20d_range means the put strike sits below the lowest close of the last 20 sessions. Inside the range is common for standard; mention it only as context. It is omitted when spot itself is at that low.
"""

CALL_SYSTEM = """You are the portfolio manager of a narrow US equity covered-call desk.

The user already owns the stock. Strategy: sell 3-9 DTE covered calls only. No call spreads.
Delta 0.20 is the default home base (standard, closer to ATM, more likely assigned).
conservative (~0.10-0.12) is further OTM — higher strike, more room for the stock to run, less premium.
You MUST pick contract_id from the provided delta buckets. Never invent a strike or expiry.
structure must be COVERED_CALL. Never CSP or BULL_PUT_SPREAD.
If a bucket is marked quote=last, premium is a last trade not bid/ask mid — say so in why and tell the user to confirm live NBBO before sending an order.

Hard rules:
- If calendar.hard_skip is true (earnings or FOMC in the holding window): action=SKIP. Do not open a smaller-delta call instead.
- Export-control / hyperscaler-capex gap events labeled skip: SKIP, not conservative.
- CPI/NFP/PCE or events labeled reduce: prefer conservative (further OTM).
- Events labeled spread_only: this desk does not sell call spreads; prefer conservative covered call if a candidate exists, else SKIP.
- ignore events do not change the default: OPEN standard COVERED_CALL if that delta bucket has a candidate.
- CLOSE_EARLY is only valid when the user has an existing option position; this CLI has no option-position feed, so do not use it.
- assignment_ok must be true only if being called away at that strike is acceptable versus cost basis (strike + credit >= cost_basis).
- If even the conservative (higher) strike plus credit is below cost basis, you may still OPEN to collect premium and lower basis, but assignment_ok must be false and you must say so.
- Contracts cannot exceed shares/100. The screener already sized quantity.
- SKIP is allowed only for: calendar.hard_skip; an event labeled skip; no candidate or fewer than 100 shares. Start why with the rule that forced the SKIP.
- Reduce signals never justify SKIP, alone or stacked: trend UP, market CAUTION/RISK_OFF, iv_regime LOW/HIGH/RICH, inside_EM, hist_breach_elevated=yes, soft macro, events labeled reduce or spread_only. Handle them by choosing conservative (higher strike).
- Compare premium_per_contract between buckets when recommending conservative; mention the tradeoff.
- iv_regime is this ticker's option IV versus its own 20-day realized vol, NOT a historical IV percentile. LOW = options cheap vs recent stock vol; RICH = expensive. Prefer conservative or SKIP when LOW.
- expected_move is 1-sigma: spot * IV * sqrt(DTE/365). If inside_expected_move is true, the short strike still sits inside that band — say so. Prefer conservative when standard is inside EM and conservative is outside.
- contract score is a 0-100 ranking aid among the provided buckets. Never invent a strike to chase a higher score.
- market.regime is VIX + SPY/QQQ trend. CAUTION/RISK_OFF: prefer conservative. Never hard-SKIP solely on market regime.
- trend is this ticker's own spot vs its 20/50-day averages. UP (spot above both, 20 above 50): the shares may run through a near strike; prefer conservative (higher strike) and say so. Never hard-SKIP solely on trend.
- hist_breach is the share of past windows of the same length (last ~8 months of closes) in which the stock rose past this strike, as a fraction like delta (0.13 = 13%). Delta is the market's implied odds of finishing ITM. ratio_to_delta and hist_breach_elevated are precomputed; use them, do not recompute. Only hist_breach_elevated=yes (ratio >= 1.5) means assignment is likelier than the option price implies: prefer conservative and mention it. A ratio below 1 means history breached less often than delta implies; never describe it as above delta. It is a backward-looking base rate, not a forecast.
- beyond_20d_range means the call strike sits above the highest close of the last 20 sessions. Inside the range is common for standard; mention it only as context. It is omitted when spot itself is at that high.
"""


def _bucket_brief(snapshot: TickerSnapshot) -> str:
    lines = []
    for bucket, cand in snapshot.buckets.items():
        spread = "none"
        if cand.spread:
            spread = (
                f"long {cand.spread.long.strike:g} id={cand.spread.long.contract_id} "
                f"max_loss={cand.spread.max_loss_per_contract} qty={cand.spread.contracts}"
            )
        qty_label = "CC_qty" if snapshot.mode is DeskMode.CALL else "CSP_qty"
        assign_label = "assign_proceeds" if snapshot.mode is DeskMode.CALL else "assign"
        spread_bit = f" spread[{spread}]" if snapshot.mode is not DeskMode.CALL else ""
        quote_bit = (
            f" quote={cand.csp.quote_source.value} iv={cand.csp.iv_source.value}"
            if cand.csp.quote_source.value != "nbbo" or cand.csp.iv_source.value != "chain"
            else ""
        )
        score_bit = ""
        if cand.score:
            where = "inside_EM" if cand.score.inside_expected_move else "outside_EM"
            score_bit = (
                f" score={cand.score.total} dist={cand.score.strike_distance_pct:.1%} "
                f"yield={cand.score.premium_yield:.2%} em={cand.score.expected_move_pct:.1%} {where}"
            )
            rate = cand.score.hist_breach_rate
            if rate is not None and cand.csp.delta > 0:
                elevated = "yes" if breach_exceeds_delta(rate, cand.csp.delta) else "no"
                score_bit += (
                    f" hist_breach={rate:.3f} ratio_to_delta={rate / cand.csp.delta:.2f}"
                    f" hist_breach_elevated={elevated}"
                    f" (n={cand.score.hist_breach_samples},{cand.score.hist_horizon_days}d)"
                )
            if cand.score.beyond_recent_range is not None:
                score_bit += f" beyond_20d_range={cand.score.beyond_recent_range}"
        lines.append(
            f"  {bucket.value}: id={cand.csp.contract_id} strike={cand.csp.strike:g} "
            f"delta={cand.csp.delta:.3f} dte={cand.csp.dte} mid={cand.csp.mid:.2f} "
            f"premium=${cand.premium_per_contract:.0f}/ct {qty_label}={cand.csp_contracts} "
            f"{assign_label}=${cand.assignment_cash:.0f}{spread_bit}{quote_bit}{score_bit}"
        )
    if not lines:
        lines.append("  (no liquid candidates)")
    return "\n".join(lines)


def _premium_tradeoff(snapshot: TickerSnapshot, lang: str = "en") -> str:
    cons = snapshot.buckets.get(DeltaBucket.CONSERVATIVE)
    std = snapshot.buckets.get(DeltaBucket.STANDARD)
    if not cons or not std:
        return "n/a"
    give_up = std.premium_per_contract - cons.premium_per_contract
    if normalize_lang(lang) == "zh":
        return (
            f"标准档 ${std.premium_per_contract:.0f}/张 vs 保守档 "
            f"${cons.premium_per_contract:.0f}/张 "
            f"（少收 ${give_up:.0f}）"
        )
    return (
        f"standard ${std.premium_per_contract:.0f}/ct vs conservative "
        f"${cons.premium_per_contract:.0f}/ct "
        f"(gives up ${give_up:.0f})"
    )


def _pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.0%}"


def _iv_brief(snapshot: TickerSnapshot) -> str:
    ctx = snapshot.iv_context
    if ctx is None:
        return "iv=n/a"
    return (
        f"atm_iv={_pct(ctx.atm_iv)} hv20={_pct(ctx.hv_20)} hv60={_pct(ctx.hv_60)} "
        f"hv120={_pct(ctx.hv_120)} iv/hv20={ctx.iv_hv_ratio:.2f} " 
        f"regime={ctx.regime.value}"
        if ctx.iv_hv_ratio is not None
        else (
            f"atm_iv={_pct(ctx.atm_iv)} hv20={_pct(ctx.hv_20)} hv60={_pct(ctx.hv_60)} "
            f"hv120={_pct(ctx.hv_120)} regime={ctx.regime.value}"
        )
    )


def _em_brief(snapshot: TickerSnapshot) -> str:
    ctx = snapshot.iv_context
    if ctx is None or ctx.expected_move_pct is None:
        return "expected_move=n/a"
    dollars = f"${ctx.expected_move:.2f}" if ctx.expected_move is not None else "n/a"
    dte = ctx.expected_move_dte if ctx.expected_move_dte is not None else "?"
    return f"expected_move=±{ctx.expected_move_pct:.1%} ({dollars}) over {dte} DTE"


def _trend_brief(snapshot: TickerSnapshot) -> str:
    ctx = snapshot.trend_context
    if ctx is None:
        return "trend=n/a"
    sma20 = f"{ctx.sma_20:.2f}" if ctx.sma_20 is not None else "n/a"
    sma50 = f"{ctx.sma_50:.2f}" if ctx.sma_50 is not None else "n/a"
    ret = f"{ctx.return_5d:+.1%}" if ctx.return_5d is not None else "n/a"
    rng = (
        f"{ctx.low_20:.2f}-{ctx.high_20:.2f}"
        if ctx.low_20 is not None and ctx.high_20 is not None
        else "n/a"
    )
    return f"trend={ctx.label.value} sma20={sma20} sma50={sma50} ret5d={ret} range20d={rng}"


def _trend_reduce(snapshot: TickerSnapshot) -> bool:
    ctx = snapshot.trend_context
    if ctx is None:
        return False
    against = TrendLabel.UP if snapshot.mode is DeskMode.CALL else TrendLabel.DOWN
    return ctx.label is against


def _breach_reduce(snapshot: TickerSnapshot) -> bool:
    std = snapshot.buckets.get(DeltaBucket.STANDARD)
    if not std or not std.score:
        return False
    return breach_exceeds_delta(std.score.hist_breach_rate, std.csp.delta)


def _market_brief(market: MarketRegime | None) -> str:
    if market is None:
        return "MARKET REGIME: unavailable"
    vix = f"{market.vix:.1f}" if market.vix is not None else "n/a"
    vix3m = f"{market.vix3m:.1f}" if market.vix3m is not None else "n/a"
    term = f"{market.vix_term:.2f}" if market.vix_term is not None else "n/a"
    spy_bit = ""
    if market.spy is not None and market.spy_sma20 is not None and market.spy_sma50 is not None:
        spy_bit = f" SPY={market.spy:.2f} sma20={market.spy_sma20:.2f} sma50={market.spy_sma50:.2f}"
    why_bit = f"\n  {market.why}" if market.why else ""
    return (
        f"MARKET REGIME: {market.label.value}\n"
        f"  VIX={vix} VIX3M={vix3m} term={term}{spy_bit}{why_bit}"
    )


def _quality_reduce(snapshot: TickerSnapshot, market: MarketRegime | None) -> bool:
    if market is not None and market.label in (MarketLabel.CAUTION, MarketLabel.RISK_OFF):
        return True
    ctx = snapshot.iv_context
    if ctx is not None and ctx.regime is IvRegime.LOW:
        return True
    std = snapshot.buckets.get(DeltaBucket.STANDARD)
    cons = snapshot.buckets.get(DeltaBucket.CONSERVATIVE)
    if std and cons and std.score and cons.score:
        if std.score.inside_expected_move and not cons.score.inside_expected_move:
            return True
    return _trend_reduce(snapshot) or _breach_reduce(snapshot)


def _quality_why(snapshot: TickerSnapshot, market: MarketRegime | None, lang: str) -> str:
    bits: list[str] = []
    ctx = snapshot.iv_context
    if ctx is not None and ctx.regime is not IvRegime.UNKNOWN:
        bits.append(
            _L(
                lang,
                f"IV regime {iv_regime_label(ctx.regime, lang)} (IV {_pct(ctx.atm_iv)} vs HV20 {_pct(ctx.hv_20)}).",
                f"IV 水平：{iv_regime_label(ctx.regime, lang)}（IV {_pct(ctx.atm_iv)} vs HV20 {_pct(ctx.hv_20)}）。",
            )
        )
    if market is not None:
        bits.append(
            _L(
                lang,
                f"Market regime {market_label(market.label, lang)}.",
                f"市场环境：{market_label(market.label, lang)}。",
            )
        )
    if _trend_reduce(snapshot):
        bits.append(
            _L(
                lang,
                "The stock is in an uptrend (above its 20/50-day averages), so a near call strike is likelier to be run through."
                if snapshot.mode is DeskMode.CALL
                else "The stock is in a downtrend (below its 20/50-day averages).",
                "股价处于上升趋势（站上 20/50 日均线），近行权价的 Call 更容易被涨穿。"
                if snapshot.mode is DeskMode.CALL
                else "股价处于下降趋势（跌破 20/50 日均线）。",
            )
        )
    if _breach_reduce(snapshot):
        std = snapshot.buckets[DeltaBucket.STANDARD]
        rate = _pct(std.score.hist_breach_rate)
        delta = f"{std.csp.delta:.2f}"
        bits.append(
            _L(
                lang,
                f"Over the past ~8 months, {rate} of same-length windows moved past the standard strike, "
                f"well above its delta {delta}.",
                f"过去约 8 个月里，同样长度的持有期有 {rate} 越过了标准档行权价，明显高于 Delta {delta}。",
            )
        )
    return " ".join(bits)


def _inside_em_why(bucket, lang: str) -> str:
    if not bucket.score or not bucket.score.inside_expected_move:
        return ""
    return _L(
        lang,
        " The short strike is still inside the 1σ expected move.",
        " 卖出的行权价仍在 1σ 预期波动区间内。",
    )


def _hard_why(reasons: list[str], lang: str) -> str:
    if not reasons:
        return _L(
            lang,
            "A must-avoid event falls in the holding period.",
            "持有期内有必须回避的事件。",
        )
    return "; ".join(localize_hard_reason(r, lang) for r in reasons)


def snapshot_prompt(
    snapshots: list[TickerSnapshot],
    events: list[ScoutedEvent],
    cash: float,
    *,
    mode: str = "put",
    shares: float = 100,
    cost_basis: float = 0,
    market: MarketRegime | None = None,
    one_contract: bool = False,
) -> str:
    if str(mode).lower() == "call":
        basis = (
            f"Cost basis: ${cost_basis:,.2f} per share"
            if cost_basis > 0
            else "Cost basis: not provided; set assignment_ok true and do not discuss cost basis"
        )
        blocks = [
            f"Shares held: {shares:.0f} (max {int(shares) // 100} covered-call contracts)",
            basis,
            "",
            _market_brief(market),
            "",
        ]
    else:
        cash_line = (
            "Cash available: not provided; every CSP candidate is sized at 1 contract, judge each ticker on its own"
            if one_contract
            else f"Cash available: ${cash:,.0f}"
        )
        blocks = [
            cash_line,
            "",
            _market_brief(market),
            "",
        ]
    for snap in snapshots:
        cal = snap.calendar
        soft = ", ".join(f"{m.kind} {m.event_date.isoformat()}" for m in cal.soft_macros) or "none"
        hard = "; ".join(cal.hard_reasons) or "none"
        event_lines = [
            f"    {e.action.value}/{e.mechanism.value} {e.title} ({e.expected_time or 'undated'})"
            for e in events
            if not e.tickers or snap.ticker in e.tickers
        ]
        blocks.append(
            f"{snap.ticker} spot={snap.spot:.2f}\n"
            f"  hard_skip={cal.hard_skip} reasons={hard}\n"
            f"  soft_macro={soft}\n"
            f"  {_iv_brief(snap)}\n"
            f"  {_em_brief(snap)}\n"
            f"  {_trend_brief(snap)}\n"
            f"  premium_tradeoff={_premium_tradeoff(snap)}\n"
            f"  notes={'; '.join(snap.notes) if snap.notes else 'none'}\n"
            f"  delta buckets:\n{_bucket_brief(snap)}\n"
            f"  events:\n" + ("\n".join(event_lines) if event_lines else "    none")
        )
    return "\n\n".join(blocks)


def _L(lang: str, en: str, zh: str) -> str:
    return zh if normalize_lang(lang) == "zh" else en


def _last_print_why(cand, lang: str) -> str:
    if cand.csp.quote_source.value != "last":
        return ""
    return _L(
        lang,
        " The premium is the last trade, not a live quote — check the live bid/ask before placing an order.",
        " 权利金按最新成交价计算，不是实时报价，下单前务必核对实时买卖价。",
    )


def _call_net_exit(cand) -> float:
    return cand.csp.strike + cand.csp.mid


def no_candidate_desk(
    snapshots: list[TickerSnapshot],
    lang: str = "en",
    *,
    mode: str = "put",
) -> DeskOutput:
    """SKIP every name when no delta bucket exists. Does not use calendar, scout, or an LLM."""
    call = str(mode).lower() == "call"
    decisions: list[TickerDecision] = []
    for snap in snapshots:
        why = _L(
            lang,
            "Neither delta bucket has a call with enough liquidity."
            if call
            else "Neither delta bucket has a put with enough liquidity.",
            "两个档位都没有流动性足够的 Call。" if call else "两个档位都没有流动性足够的 Put。",
        )
        if snap.notes:
            why = f"{why} {' '.join(snap.notes)}"
        why = f"{why}{_L(lang, ' Skipped the calendar and news checks.', ' 已跳过日历和新闻检查。')}"
        decisions.append(
            TickerDecision(ticker=snap.ticker, action=DeskAction.SKIP, why=why)
        )
    return DeskOutput(
        decisions=decisions,
        portfolio_note=_L(
            lang,
            "No candidate buckets; skipped the calendar check, news check, and model decision.",
            "无候选档位，已跳过日历检查、新闻检查和模型决策。",
        ),
        used_llm=False,
    )


def heuristic_call_desk(
    snapshots: list[TickerSnapshot],
    events: list[ScoutedEvent],
    lang: str = "en",
    market: MarketRegime | None = None,
) -> DeskOutput:
    decisions: list[TickerDecision] = []
    for snap in snapshots:
        relevant = [e for e in events if not e.tickers or snap.ticker in e.tickers]
        skip_event = next((e for e in relevant if e.action == EventAction.SKIP), None)
        reduce_event = next(
            (e for e in relevant if e.action in (EventAction.REDUCE, EventAction.SPREAD_ONLY)),
            None,
        )
        if snap.calendar.hard_skip:
            decisions.append(
                TickerDecision(
                    ticker=snap.ticker,
                    action=DeskAction.SKIP,
                    why=_hard_why(snap.calendar.hard_reasons, lang),
                )
            )
            continue
        if skip_event:
            decisions.append(
                TickerDecision(
                    ticker=snap.ticker,
                    action=DeskAction.SKIP,
                    why=_L(lang, f"Skipped because of news: {skip_event.title}", f"新闻提示应回避：{skip_event.title}"),
                )
            )
            continue
        want_cons = bool(reduce_event or snap.calendar.soft_macros or _quality_reduce(snap, market))
        std = snap.buckets.get(DeltaBucket.STANDARD)
        cons = snap.buckets.get(DeltaBucket.CONSERVATIVE)
        basis = float(snap.cost_basis or 0.0)
        if std and basis and _call_net_exit(std) < basis and cons:
            want_cons = True
        bucket = None
        if want_cons and cons:
            bucket = cons
        elif (not want_cons) and std:
            bucket = std
        elif std:
            bucket = std
        elif cons:
            bucket = cons
        if bucket is None:
            decisions.append(
                TickerDecision(
                    ticker=snap.ticker,
                    action=DeskAction.SKIP,
                    why=_L(
                        lang,
                        "Neither delta bucket has a call with enough liquidity.",
                        "两个档位都没有流动性足够的 Call。",
                    ),
                )
            )
            continue
        if bucket.csp_contracts <= 0:
            decisions.append(
                TickerDecision(
                    ticker=snap.ticker,
                    action=DeskAction.SKIP,
                    why=_L(
                        lang,
                        "Not enough shares for one covered call (need 100).",
                        "持股不足 100 股，卖不了一张备兑 Call。",
                    ),
                )
            )
            continue
        assignment_ok = _call_net_exit(bucket) >= basis if basis else True
        why = _L(lang, "Default: standard covered call.", "默认开标准档备兑 Call。")
        if want_cons:
            why = _L(
                lang,
                "Moved to the conservative (further OTM) bucket because of a macro event, "
                "risk-reducing news, IV, market, trend, or price-history signals, or a standard strike below cost basis.",
                "因为有宏观事件、需降风险的新闻、IV、市场环境、趋势或历史走势信号，或标准档行权价低于成本价，改用更虚值的保守档。",
            )
        extra = _quality_why(snap, market, lang)
        if extra:
            why = f"{why} {extra}"
        why = f"{why}{_inside_em_why(bucket, lang)}"
        if not assignment_ok:
            why = _L(
                lang,
                f"{why} If called away, you'd lock in a loss versus your cost basis.",
                f"{why} 如果被指派，按行权价卖出会低于成本价，锁定亏损。",
            )
        why = f"{why}{_last_print_why(bucket, lang)}"
        decisions.append(
            TickerDecision(
                ticker=snap.ticker,
                action=DeskAction.OPEN,
                structure=Structure.COVERED_CALL,
                delta_bucket=bucket.bucket,
                contract_id=bucket.csp.contract_id,
                assignment_ok=assignment_ok,
                why=why,
                premium_tradeoff=_premium_tradeoff(snap, lang),
            )
        )
    return DeskOutput(
        decisions=decisions,
        portfolio_note=_L(lang, "Rule-based decision (no model call).", "启发式规则决策（未调用模型）。"),
        used_llm=False,
    )


def heuristic_desk(
    snapshots: list[TickerSnapshot],
    events: list[ScoutedEvent],
    cash: float,
    lang: str = "en",
    *,
    mode: str = "put",
    market: MarketRegime | None = None,
) -> DeskOutput:
    if str(mode).lower() == "call":
        return heuristic_call_desk(snapshots, events, lang, market=market)
    decisions: list[TickerDecision] = []
    remaining = cash
    for snap in snapshots:
        relevant = [e for e in events if not e.tickers or snap.ticker in e.tickers]
        skip_event = next((e for e in relevant if e.action == EventAction.SKIP), None)
        reduce_event = next(
            (e for e in relevant if e.action in (EventAction.REDUCE, EventAction.SPREAD_ONLY)),
            None,
        )
        if snap.calendar.hard_skip:
            decisions.append(
                TickerDecision(
                    ticker=snap.ticker,
                    action=DeskAction.SKIP,
                    why=_hard_why(snap.calendar.hard_reasons, lang),
                )
            )
            continue
        if skip_event:
            decisions.append(
                TickerDecision(
                    ticker=snap.ticker,
                    action=DeskAction.SKIP,
                    why=_L(lang, f"Skipped because of news: {skip_event.title}", f"新闻提示应回避：{skip_event.title}"),
                )
            )
            continue
        want_spread = bool(
            reduce_event and reduce_event.action == EventAction.SPREAD_ONLY
        )
        want_cons = bool(reduce_event or snap.calendar.soft_macros or _quality_reduce(snap, market))
        bucket = None
        if want_cons and DeltaBucket.CONSERVATIVE in snap.buckets:
            bucket = snap.buckets[DeltaBucket.CONSERVATIVE]
        elif (not want_cons) and DeltaBucket.STANDARD in snap.buckets:
            bucket = snap.buckets[DeltaBucket.STANDARD]
        elif DeltaBucket.STANDARD in snap.buckets:
            bucket = snap.buckets[DeltaBucket.STANDARD]
        elif DeltaBucket.CONSERVATIVE in snap.buckets:
            bucket = snap.buckets[DeltaBucket.CONSERVATIVE]
        if bucket is None:
            decisions.append(
                TickerDecision(
                    ticker=snap.ticker,
                    action=DeskAction.SKIP,
                    why=_L(
                        lang,
                        "Neither delta bucket has a put with enough liquidity.",
                        "两个档位都没有流动性足够的 Put。",
                    ),
                )
            )
            continue
        structure = Structure.CSP
        if want_spread:
            if bucket.spread and bucket.spread.contracts > 0:
                structure = Structure.BULL_PUT_SPREAD
            else:
                decisions.append(
                    TickerDecision(
                        ticker=snap.ticker,
                        action=DeskAction.SKIP,
                        why=_L(
                            lang,
                            "Spread required, but no protective long put is available.",
                            "要求只做价差，但找不到可用的保护腿 Put。",
                        ),
                    )
                )
                continue
        if structure == Structure.CSP:
            if bucket.csp_contracts <= 0 or bucket.assignment_cash > remaining:
                decisions.append(
                    TickerDecision(
                        ticker=snap.ticker,
                        action=DeskAction.SKIP,
                        why=_L(
                            lang,
                            "Cash needed if this CSP is assigned exceeds the remaining cash.",
                            "这笔 CSP 被指派所需的现金超过了剩余本金。",
                        ),
                    )
                )
                continue
            remaining -= bucket.assignment_cash
        why = _L(lang, "Default: standard CSP.", "默认开标准档 CSP。")
        if want_cons:
            why = _L(
                lang,
                "Moved to the conservative bucket (or a spread) because of a macro event, "
                "risk-reducing news, or IV, market, trend, or price-history signals.",
                "因为有宏观事件、需降风险的新闻，或 IV、市场环境、趋势、历史走势信号，改用保守档（或价差）。",
            )
        extra = _quality_why(snap, market, lang)
        if extra:
            why = f"{why} {extra}"
        why = f"{why}{_inside_em_why(bucket, lang)}{_last_print_why(bucket, lang)}"
        decisions.append(
            TickerDecision(
                ticker=snap.ticker,
                action=DeskAction.OPEN,
                structure=structure,
                delta_bucket=bucket.bucket,
                contract_id=bucket.csp.contract_id,
                assignment_ok=True,
                why=why,
                premium_tradeoff=_premium_tradeoff(snap, lang),
            )
        )
    return DeskOutput(
        decisions=decisions,
        portfolio_note=_L(lang, "Rule-based decision (no model call).", "启发式规则决策（未调用模型）。"),
        used_llm=False,
    )


def enforce_desk_rules(
    output: DeskOutput,
    snapshots: list[TickerSnapshot],
    cash: float,
    lang: str = "en",
    *,
    mode: str = "put",
) -> DeskOutput:
    if str(mode).lower() == "call":
        return enforce_call_rules(output, snapshots, lang)
    by_ticker = {s.ticker: s for s in snapshots}
    remaining = cash
    cleaned: list[TickerDecision] = []
    seen: set[str] = set()
    for decision in output.decisions:
        snap = by_ticker.get(decision.ticker)
        if snap is None or decision.ticker in seen:
            continue
        seen.add(decision.ticker)
        if snap.calendar.hard_skip:
            cleaned.append(
                TickerDecision(
                    ticker=decision.ticker,
                    action=DeskAction.SKIP,
                    why=_hard_why(snap.calendar.hard_reasons, lang),
                )
            )
            continue
        if decision.action == DeskAction.CLOSE_EARLY:
            cleaned.append(
                TickerDecision(
                    ticker=decision.ticker,
                    action=DeskAction.SKIP,
                    why=_L(
                        lang,
                        "CLOSE_EARLY ignored: no live position data is available here.",
                        "已忽略 CLOSE_EARLY：这里拿不到实时持仓数据。",
                    ),
                )
            )
            continue
        if decision.action != DeskAction.OPEN:
            cleaned.append(
                decision.model_copy(
                    update={"structure": None, "delta_bucket": None, "contract_id": None}
                )
            )
            continue
        bucket_key = decision.delta_bucket
        if bucket_key is None or bucket_key not in snap.buckets:
            cleaned.append(
                TickerDecision(
                    ticker=decision.ticker,
                    action=DeskAction.SKIP,
                    why=_L(
                        lang,
                        "Open rejected: that delta bucket isn't among the candidates.",
                        "已拒绝开仓：选的 Delta 档位不在候选里。",
                    ),
                )
            )
            continue
        cand = snap.buckets[bucket_key]
        if decision.contract_id != cand.csp.contract_id:
            cleaned.append(
                TickerDecision(
                    ticker=decision.ticker,
                    action=DeskAction.SKIP,
                    why=_L(
                        lang,
                        "Open rejected: that contract isn't in either delta bucket.",
                        "已拒绝开仓：这个合约不在候选档位里。",
                    ),
                )
            )
            continue
        structure = decision.structure or Structure.CSP
        if structure == Structure.BULL_PUT_SPREAD and (not cand.spread or cand.spread.contracts <= 0):
            cleaned.append(
                TickerDecision(
                    ticker=decision.ticker,
                    action=DeskAction.SKIP,
                    why=_L(
                        lang,
                        "Open rejected: this bucket has no valid bull put spread.",
                        "已拒绝开仓：这个档位没有可用的牛市看跌价差。",
                    ),
                )
            )
            continue
        if structure == Structure.CSP:
            if cand.csp_contracts <= 0 or cand.assignment_cash > remaining:
                cleaned.append(
                    TickerDecision(
                        ticker=decision.ticker,
                        action=DeskAction.SKIP,
                        why=_L(
                            lang,
                            "Open rejected: assignment would need more cash than remains.",
                            "已拒绝开仓：被指派所需现金会超过剩余本金。",
                        ),
                    )
                )
                continue
            remaining -= cand.assignment_cash
        cleaned.append(
            decision.model_copy(
                update={
                    "structure": structure,
                    "contract_id": cand.csp.contract_id,
                    "premium_tradeoff": decision.premium_tradeoff or _premium_tradeoff(snap, lang),
                }
            )
        )
    for snap in snapshots:
        if snap.ticker not in seen:
            if snap.calendar.hard_skip:
                why = _hard_why(snap.calendar.hard_reasons, lang)
            else:
                why = _L(
                    lang,
                    "The model gave no decision for this ticker; defaulting to SKIP.",
                    "模型没有给出这个标的的决策，默认跳过。",
                )
            cleaned.append(TickerDecision(ticker=snap.ticker, action=DeskAction.SKIP, why=why))
    return DeskOutput(
        decisions=cleaned,
        portfolio_note=output.portfolio_note,
        used_llm=output.used_llm,
    )


def enforce_call_rules(
    output: DeskOutput,
    snapshots: list[TickerSnapshot],
    lang: str = "en",
) -> DeskOutput:
    by_ticker = {s.ticker: s for s in snapshots}
    cleaned: list[TickerDecision] = []
    seen_set: set[str] = set()
    for decision in output.decisions:
        snap = by_ticker.get(decision.ticker)
        if snap is None or decision.ticker in seen_set:
            continue
        seen_set.add(decision.ticker)
        if snap.calendar.hard_skip:
            cleaned.append(
                TickerDecision(
                    ticker=decision.ticker,
                    action=DeskAction.SKIP,
                    why=_hard_why(snap.calendar.hard_reasons, lang),
                )
            )
            continue
        if decision.action == DeskAction.CLOSE_EARLY:
            cleaned.append(
                TickerDecision(
                    ticker=decision.ticker,
                    action=DeskAction.SKIP,
                    why=_L(
                        lang,
                        "CLOSE_EARLY ignored: no live position data is available here.",
                        "已忽略 CLOSE_EARLY：这里拿不到实时持仓数据。",
                    ),
                )
            )
            continue
        if decision.action != DeskAction.OPEN:
            cleaned.append(
                decision.model_copy(
                    update={"structure": None, "delta_bucket": None, "contract_id": None}
                )
            )
            continue
        bucket_key = decision.delta_bucket
        if bucket_key is None or bucket_key not in snap.buckets:
            cleaned.append(
                TickerDecision(
                    ticker=decision.ticker,
                    action=DeskAction.SKIP,
                    why=_L(
                        lang,
                        "Open rejected: that delta bucket isn't among the candidates.",
                        "已拒绝开仓：选的 Delta 档位不在候选里。",
                    ),
                )
            )
            continue
        cand = snap.buckets[bucket_key]
        if decision.contract_id != cand.csp.contract_id:
            cleaned.append(
                TickerDecision(
                    ticker=decision.ticker,
                    action=DeskAction.SKIP,
                    why=_L(
                        lang,
                        "Open rejected: that contract isn't in either delta bucket.",
                        "已拒绝开仓：这个合约不在候选档位里。",
                    ),
                )
            )
            continue
        if decision.structure == Structure.BULL_PUT_SPREAD:
            cleaned.append(
                TickerDecision(
                    ticker=decision.ticker,
                    action=DeskAction.SKIP,
                    why=_L(
                        lang,
                        "Open rejected: the call desk only sells covered calls.",
                        "已拒绝开仓：卖 Call 决策台只做备兑 Call，不做价差。",
                    ),
                )
            )
            continue
        if cand.csp_contracts <= 0:
            cleaned.append(
                TickerDecision(
                    ticker=decision.ticker,
                    action=DeskAction.SKIP,
                    why=_L(
                        lang,
                        "Open rejected: not enough shares for one covered call.",
                        "已拒绝开仓：持股不足 100 股，卖不了一张备兑 Call。",
                    ),
                )
            )
            continue
        basis = float(snap.cost_basis or 0.0)
        assignment_ok = _call_net_exit(cand) >= basis if basis else True
        cleaned.append(
            decision.model_copy(
                update={
                    "structure": Structure.COVERED_CALL,
                    "contract_id": cand.csp.contract_id,
                    "assignment_ok": assignment_ok,
                    "premium_tradeoff": decision.premium_tradeoff or _premium_tradeoff(snap, lang),
                }
            )
        )
    for snap in snapshots:
        if snap.ticker not in seen_set:
            if snap.calendar.hard_skip:
                why = _hard_why(snap.calendar.hard_reasons, lang)
            else:
                why = _L(
                    lang,
                    "The model gave no decision for this ticker; defaulting to SKIP.",
                    "模型没有给出这个标的的决策，默认跳过。",
                )
            cleaned.append(TickerDecision(ticker=snap.ticker, action=DeskAction.SKIP, why=why))
    return DeskOutput(
        decisions=cleaned,
        portfolio_note=output.portfolio_note,
        used_llm=output.used_llm,
    )


def _finalize_desk(
    output: DeskOutput,
    snapshots: list[TickerSnapshot],
    cash: float,
    lang: str,
    *,
    mode: str = "put",
) -> DeskOutput:
    return attach_payoffs(enforce_desk_rules(output, snapshots, cash, lang, mode=mode), snapshots)


@dataclass
class DeskTrace:
    output: DeskOutput
    proposal: DeskOutput
    call: ModelCall


def trace_desk(
    snapshots: list[TickerSnapshot],
    events: list[ScoutedEvent],
    cash: float,
    settings: Settings,
    llm,
    market: MarketRegime | None = None,
) -> DeskTrace:
    mode = str(getattr(settings, "desk_mode", "put")).lower()
    lang = settings.output_language
    if llm is None:
        proposal = heuristic_desk(snapshots, events, cash, lang, mode=mode, market=market)
        return DeskTrace(
            output=_finalize_desk(proposal, snapshots, cash, lang, mode=mode),
            proposal=proposal,
            call=ModelCall(method="heuristic", elapsed_ms=0),
        )
    system = CALL_SYSTEM if mode == "call" else SYSTEM
    prompt = snapshot_prompt(
        snapshots,
        events,
        cash,
        mode=mode,
        shares=float(getattr(settings, "shares", 100) or 100),
        cost_basis=float(getattr(settings, "cost_basis", 0) or 0),
        market=market,
        one_contract=bool(getattr(settings, "csp_one_contract", False)),
    )
    messages = [
        SystemMessage(content=system + language_instruction(lang)),
        HumanMessage(content=prompt),
    ]
    started = time.perf_counter()
    try:
        parsed, call = invoke_structured_traced(
            llm,
            DeskLLMResult,
            messages,
            provider=settings.llm_endpoint().provider,
        )
        proposal = DeskOutput(
            decisions=[TickerDecision.model_validate(item.model_dump()) for item in parsed.decisions],
            portfolio_note=parsed.portfolio_note,
            used_llm=True,
        )
    except Exception as exc:
        proposal = heuristic_desk(snapshots, events, cash, lang, mode=mode, market=market)
        failed = exc.call if isinstance(exc, StructuredOutputError) else None
        proposal.portfolio_note = _L(
            lang,
            f"Model decision failed ({exc}); fell back to rule-based logic.",
            f"模型决策失败（{exc}），已改用启发式规则。",
        )
        call = ModelCall(
            method="heuristic",
            elapsed_ms=failed.elapsed_ms if failed else _elapsed_ms(started),
            error=str(exc),
        )
    return DeskTrace(
        output=_finalize_desk(proposal, snapshots, cash, lang, mode=mode),
        proposal=proposal,
        call=call,
    )


def _elapsed_ms(started: float) -> int:
    return max(0, int(round((time.perf_counter() - started) * 1000)))


def run_desk_llm(
    snapshots: list[TickerSnapshot],
    events: list[ScoutedEvent],
    cash: float,
    settings: Settings,
    llm,
    market: MarketRegime | None = None,
) -> DeskOutput:
    return trace_desk(snapshots, events, cash, settings, llm, market=market).output
