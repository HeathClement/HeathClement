"""Suggested moves: turns the analytics into a ranked list of concrete actions.

Every run includes two baseline moves, "Keep cash" and "Do nothing / stay
the course". They score highest when nothing else has a clear edge, when the
trend is hostile, or when the portfolio is already where it should be. A move
only beats them when its edge is strong enough.

Conviction is a 0-100 heuristic built from the scanner's inputs. It is not a
probability or a forecast.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field

import pandas as pd

from .analytics import _num
from .config import Config
from .engine import Snapshot

NAN = float("nan")


@dataclass
class Move:
    id: str
    action: str             # short verb phrase shown on the chip
    kind: str               # accumulate | income | options | rebalance | hedge | hold
    instrument: str
    title: str
    conviction: int         # 0-100
    size: str               # human-readable sizing suggestion
    size_usd: float = NAN
    payoff: str = ""        # what you get: income, discount, protection...
    horizon: str = ""
    why: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    invalidation: str = ""  # what would make this the wrong move
    details: dict = field(default_factory=dict)

    def to_dict(self):
        return asdict(self)


def _clamp(x: float) -> int:
    return int(max(3, min(97, round(x))))


def _ok(x) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(x)


def _usd(x: float) -> str:
    if not _ok(x):
        return "—"
    return f"${x:,.0f}" if abs(x) < 1e6 else f"${x/1e6:,.2f}M"


def _pick(screen: pd.DataFrame | None, typ: str, lo=0.15, hi=0.30, dmin=21, dmax=50) -> pd.Series | None:
    """The best-yielding contract in a sensible delta/DTE window."""
    if screen is None or screen.empty:
        return None
    d = screen[(screen["type"] == typ) & screen["delta"].abs().between(lo, hi) & screen["dte"].between(dmin, dmax)]
    if d.empty:
        d = screen[screen["type"] == typ]
    if d.empty:
        return None
    return d.sort_values("ann_yield", ascending=False).iloc[0]


GOAL_LABELS = {"income": "maximum income", "growth": "growth", "btc": "accumulate bitcoin exposure",
               "balanced": "balanced"}


def _f_or_nan(x) -> float:
    try:
        v = float(x)
        return v if math.isfinite(v) else NAN
    except (TypeError, ValueError):
        return NAN


def suggest_moves(snap: Snapshot, cfg: Config, report=None, pf: dict | None = None,
                  screens: dict[str, pd.DataFrame] | None = None, era: dict | None = None) -> list[Move]:
    """`era`: optional bank context from Era: bank_cash, card_debt, monthly_surplus,
    monthly_expense, reserve_months, use_bank_cash (bool)."""
    screens = screens or {}
    era = era or {}
    from .portfolio import get_limit, normalize_allocation, set_targets

    pf = normalize_allocation(pf)
    targets = set_targets(pf)             # only sleeves with a real target; null = never rebalanced
    goals = pf.get("goals") or {}
    objective = str(goals.get("objective") or "balanced")
    moves: list[Move] = []

    # ---- context --------------------------------------------------------
    btc = snap.tech.get("BTC")
    mstr = snap.tech.get("MSTR")
    btc_up = bool(btc and _ok(btc.sma200) and btc.price > btc.sma200)
    btc_down = bool(btc and _ok(btc.sma200) and _ok(btc.sma50) and btc.price < btc.sma200 and btc.price < btc.sma50)
    btc_rsi = btc.rsi14 if btc else NAN
    oversold = _ok(btc_rsi) and btc_rsi < 32
    tm = snap.treasury.get("MSTR")
    mnav = tm.mnav if tm else NAN
    rf = cfg.risk_free
    vm = snap.vol.get("MSTR")
    iv = vm.summary.atm_iv if vm else NAN
    rv = mstr.rv20 if mstr else NAN
    vrp = iv - rv if _ok(iv) and _ok(rv) else NAN
    skew = vm.summary.skew_25d if vm else NAN
    ratio_z = NAN
    h = snap.history
    if "MSTR" in h and "BTC" in h:
        r = (h["MSTR"] / h["BTC"]).dropna()
        if len(r) > 30 and r.std():
            ratio_z = float((r.iloc[-1] - r.mean()) / r.std())

    has_pf = report is not None
    nav = report.nav if has_pf else NAN
    cash = report.cash if has_pf else NAN
    min_cash_pct = get_limit(pf, "min_cash_pct")   # None = no cash reserve set
    reserve_cash = nav * min_cash_pct if has_pf and min_cash_pct is not None else 0.0
    deployable = max(cash - reserve_cash, 0.0) if has_pf else NAN

    # Bank context from Era: cash above an emergency reserve can fund moves
    bank_cash = float(era.get("bank_cash", NAN)) if era else NAN
    m_exp = float(era.get("monthly_expense", NAN)) if era else NAN
    m_surplus = float(era.get("monthly_surplus", NAN)) if era else NAN
    reserve_months = float(era.get("reserve_months", 6)) if era else 6
    card_debt = float(era.get("card_debt", 0) or 0) if era else 0.0
    reserve_need = reserve_months * m_exp + card_debt if _ok(m_exp) else NAN
    bank_excess = bank_cash - reserve_need if _ok(bank_cash) and _ok(reserve_need) else NAN
    months_covered = (bank_cash - card_debt) / m_exp if _ok(bank_cash) and _ok(m_exp) and m_exp > 0 else NAN
    if has_pf and era.get("use_bank_cash") and _ok(bank_excess) and bank_excess > 0:
        deployable += bank_excess
    max_beta = get_limit(pf, "max_btc_beta_exposure")  # None = no beta limit
    beta_lev = report.btc_equiv_usd / nav if has_pf and nav else NAN
    w = report.weights if has_pf else pd.DataFrame()

    def weight(name):
        return float(w.loc[name, "weight"]) if has_pf and name in w.index and _ok(w.loc[name, "weight"]) else 0.0

    def gap(name):
        """Shortfall vs target as a fraction of NAV (positive = under target)."""
        if name not in targets:
            return NAN
        return targets[name] - weight(name)

    held = {}
    short_calls = 0.0
    if has_pf:
        for x in report.holdings:
            if x.kind == "option":
                if x.symbol == "MSTR" and x.opt and x.opt["type"] == "call" and x.qty < 0:
                    short_calls += -x.qty
            else:
                held[x.symbol] = held.get(x.symbol, 0.0) + x.qty
    over_beta = max_beta is not None and _ok(beta_lev) and beta_lev > max_beta

    # Per-idea size when a sleeve has no target: scaled by the stated risk tolerance.
    risk_cap = {"low": 0.05, "medium": 0.10, "high": 0.15}.get(str(goals.get("risk") or ""), 0.05)

    def tranche(target_gap: float, cap_pct: float = 0.05, need: float = NAN, income_idea: bool = False) -> tuple[float, str]:
        """Size a buy. With a target: the shortfall vs target (unchanged behaviour). Without one: from
        the goals: `need` (e.g. capital to close an income gap), the risk tolerance, and the objective
        (growth buys stay small when the goal is income). Always capped by spare cash."""
        cap = cap_pct if (objective == "income" and not income_idea) else max(cap_pct, risk_cap)
        if not has_pf:
            return NAN, f"Up to {cap*100:.0f}% of portfolio per tranche"
        if _ok(target_gap):
            want, limit = max(target_gap, 0) * nav, cap_pct * nav * 2
        else:
            limit = cap * nav  # one idea; the income ladder spreads larger amounts across issues
            want = min(need, limit) if _ok(need) and need > 0 else limit
        amt = min(want, deployable, limit)
        if amt > 0:
            return amt, f"{_usd(amt)} ({amt/nav*100:.1f}% of NAV)"
        if _ok(target_gap) and target_gap <= 0:
            return 0.0, "Already at or above your target for this sleeve"
        return 0.0, ("No spare cash above your reserve" if min_cash_pct is not None else "No spare cash to deploy")

    # ---- 1. BTC exposure: cheapest route --------------------------------
    if _ok(mnav):
        if mnav < 1.0:
            score = 55 + (1 - mnav) * 60 + (10 if _ok(ratio_z) and ratio_z < -1 else 0)
            score += 8 if btc_up else (-15 if btc_down and not oversold else 0)
            score -= 30 if over_beta else 0
            amt, size = tranche(gap("MSTR"))
            moves.append(Move(
                "buy-mstr", "Buy", "accumulate", "MSTR", f"Buy MSTR below BTC NAV ({mnav:.2f}x mNAV)", _clamp(score),
                size + (". Scale in over 3 tranches" if btc_down else ""), amt,
                payoff=f"BTC exposure at a {(1-mnav)*100:.0f}% discount to the coins it owns",
                horizon="6-24 months",
                why=[f"Market cap is {mnav:.2f}x the value of its {tm.btc_holdings:,.0f} BTC: you pay less than spot for each coin.",
                     *( [f"MSTR/BTC ratio is {ratio_z:+.1f}σ vs its 1-year range: historically cheap relative to BTC."] if _ok(ratio_z) and ratio_z < -1 else []),
                     *( ["BTC is above its 200-day average: the tide is with you."] if btc_up else [])],
                risks=["The discount can widen further. Below-NAV treasuries have no automatic floor.",
                       "Leverage from converts and preferreds magnifies BTC drawdowns (β to BTC ~"
                       f"{mstr.beta_btc:.1f}x)." if mstr and _ok(mstr.beta_btc) else "High beta to BTC.",
                       *(["BTC is in a downtrend: buying all at once risks catching a falling knife."] if btc_down else []),
                       *(["Your BTC-beta exposure is already above your limit."] if over_beta else [])],
                invalidation="mNAV back above ~1.3x, or BTC losing its cycle low.",
            ))
        elif mnav > 1.75:
            score = 45 + (mnav - 1.75) * 30 + (8 if btc_up else 0) - (30 if over_beta else 0)
            amt, size = tranche(gap("BTC"))
            moves.append(Move(
                "buy-btc", "Buy", "accumulate", "BTC", f"Add BTC directly instead of MSTR (mNAV {mnav:.2f}x)", _clamp(score),
                size, amt, payoff="Same underlying exposure without paying the equity premium", horizon="6-24 months",
                why=[f"MSTR trades at {mnav:.2f}x its BTC. Spot (or a spot ETF) is the cheaper way to own the asset."],
                risks=["You give up MSTR's leverage and its ability to issue at a premium (accretive 'BTC yield')."],
                invalidation="mNAV compressing back toward 1.0-1.3x.",
            ))

    # ---- 2. Cash-secured puts: get paid to wait --------------------------
    put = _pick(screens.get("MSTR"), "put")
    if put is not None and _ok(vrp):
        want_mstr = (_ok(mnav) and mnav < 1.3) or (_ok(gap("MSTR")) and gap("MSTR") > 0.02)
        score = 35 + max(vrp, 0) * 120 + (12 if want_mstr else -10) + (6 if _ok(skew) and skew > 0.05 else 0)
        score -= 20 if over_beta else 0
        per = put["strike"] * 100
        n = int(deployable // per) if has_pf else 1
        if has_pf and n == 0:
            score -= 25
        prem_total = put["premium"] * 100 * max(n, 1)
        moves.append(Move(
            "csp-mstr", "Sell put", "options", "MSTR",
            f"Sell MSTR {put['expiry']} ${put['strike']:,.0f} put (cash-secured)", _clamp(score),
            (f"{n} contract{'s' if n != 1 else ''}, {_usd(per * n)} cash secured" if has_pf and n else
             f"{_usd(per)} cash per contract" + (" (more than your deployable cash)" if has_pf else "")),
            per * n if has_pf else NAN,
            payoff=f"${put['premium']:.2f}/sh premium ({put['period_yield']*100:.1f}% in {int(put['dte'])}d, "
                   f"{put['ann_yield']*100:.0f}% annualized). Total ≈ {_usd(prem_total)}",
            horizon=f"{int(put['dte'])} days",
            why=[f"MSTR implied vol {iv*100:.0f}% vs {rv*100:.0f}% realized: options are {'rich' if vrp > 0 else 'not rich'} "
                 f"by {vrp*100:+.0f} pts, so you're selling them at a premium." ,
                 f"If assigned you buy at an effective ${put['breakeven']:,.2f}, {put['cushion']*100:.1f}% below today.",
                 f"Model probability of keeping the full premium: {put['p_profit']*100:.0f}%."],
            risks=["Assignment in a sharp selloff: you own MSTR at the strike while it trades lower.",
                   "Upside is capped at the premium: you miss a rally if you were going to buy outright."],
            invalidation="IV falling below realized vol, or you no longer want to own MSTR at that price.",
            details={k: (float(put[k]) if isinstance(put[k], (int, float)) else str(put[k]))
                     for k in ("strike", "expiry", "dte", "delta", "iv", "premium", "ann_yield", "breakeven")},
        ))

    # ---- 3. Covered calls on held MSTR ----------------------------------
    shares = held.get("MSTR", 0.0)
    free_lots = int(shares // 100 - short_calls) if has_pf else 0
    call = _pick(screens.get("MSTR"), "call", 0.12, 0.28)
    if call is not None and (free_lots > 0 or not has_pf):
        overweight = _ok(gap("MSTR")) and gap("MSTR") < -0.03
        rsi_hot = mstr and _ok(mstr.rsi14) and mstr.rsi14 > 65
        score = 30 + max(vrp, 0) * 110 + (12 if overweight else 0) + (8 if rsi_hot else 0)
        score -= 12 if _ok(mnav) and mnav < 0.9 and btc_up else 0  # don't cap a cheap, trending stock
        if not has_pf:
            score -= 10
        n = max(free_lots, 1)
        moves.append(Move(
            "cc-mstr", "Sell call", "options", "MSTR",
            f"Sell MSTR {call['expiry']} ${call['strike']:,.0f} covered call", _clamp(score),
            f"{n} contract{'s' if n != 1 else ''} against {n*100} shares" if has_pf else "1 contract per 100 shares held",
            payoff=f"${call['premium']:.2f}/sh ({call['period_yield']*100:.1f}% in {int(call['dte'])}d, "
                   f"{call['ann_yield']*100:.0f}% annualized). Total ≈ {_usd(call['premium']*100*n)}",
            horizon=f"{int(call['dte'])} days",
            why=[f"Implied vol {iv*100:.0f}% vs {rv*100:.0f}% realized: you're paid {vrp*100:+.0f} pts over what the stock has delivered."
                 if _ok(vrp) else "Monetizes MSTR's high implied volatility.",
                 f"Upside room to strike: {call['cushion']*100:.1f}% before shares get called away.",
                 *(["MSTR is above your target weight: getting called away is a rebalance you'd want anyway."] if overweight else [])],
            risks=["Caps upside above the strike in a squeeze. MSTR can move 30%+ in a month.",
                   "Premium is small protection in a real drawdown."],
            invalidation="A breakout with IV falling (calls cheap): buy back and let it run.",
            details={k: (float(call[k]) if isinstance(call[k], (int, float)) else str(call[k]))
                     for k in ("strike", "expiry", "dte", "delta", "iv", "premium", "ann_yield")},
        ))

    # ---- 4. Income: preferreds ------------------------------------------
    def coverage_check(p) -> tuple[float, list[str], str, int]:
        """The issuer's BTC coverage for one preferred: (coverage, risk lines, invalidation text, score delta).
        Uses that preferred's own issuer (Strategy for STRx, Strive for SATA/SATS)."""
        cv, after, yrs = p.issuer_btc_coverage, p.issuer_pref_coverage_after_debt, p.issuer_dividend_coverage_years
        risks, delta = [], 0
        if _ok(cv):
            if cv < 2:
                risks.append(f"Invalidation already hit: {p.issuer}'s BTC covers its debt plus preferreds only {cv:.1f}x (under 2x).")
                delta -= 15
            elif cv < 3:
                risks.append(f"{p.issuer}'s BTC covers debt plus preferreds {cv:.1f}x.")
            if _ok(after) and after < 1.5:
                risks.append(f"After paying debt, {p.issuer}'s BTC covers its preferreds {after:.1f}x.")
            if p.issuer_stress_flag:
                risks.append(f"In a 20-50% BTC drawdown, {p.issuer}'s coverage falls below 1.0x.")
                delta -= 5
            inval = f"BTC coverage falling under ~2x (now {cv:.1f}x)"
        else:
            inval = f"BTC coverage falling under ~2x (can't check yet: {p.issuer}'s debt or preferred totals are missing)"
        if _ok(yrs):
            risks.append(f"{p.issuer}'s cash and reserve cover {yrs:.1f} years of preferred dividends.")
            if yrs < 1:
                delta -= 5
        return cv, risks, inval, delta

    income_gap = gap("income")
    prefs = [p for p in snap.prefs if _ok(p.current_yield) and not p.warnings]
    ranked = sorted(prefs, key=lambda p: (p.total_return_to_par_1y if p.rate_type == "variable" else p.current_yield)
                    - (0.02 if not p.cumulative else 0) - 0.005 * (p.seniority - 1), reverse=True)
    # Goal-based sizing for income ideas when there's no income target: the capital that would
    # close the monthly income goal at the top preferreds' blended yield.
    income_need_capital = NAN
    _tgt_m = _f_or_nan(goals.get("income_target_monthly"))
    _top3 = [p for p in ranked if p.cumulative][:3] or ranked[:3]
    if _ok(_tgt_m) and _tgt_m > 0 and _top3:
        _y = sum(p.current_yield for p in _top3) / len(_top3)
        _cur = report.annual_income if has_pf else 0.0
        if _y > 0 and _tgt_m * 12 > _cur:
            income_need_capital = (_tgt_m * 12 - _cur) / _y
    for i, p in enumerate(ranked[:2]):
        spread = p.current_yield - rf
        score = 30 + spread * 250 + (max(-p.discount_to_par, 0) * 120 if p.rate_type == "variable" else 0)
        score += -12 if not p.cumulative else 0
        cov, cov_risks, cov_inval, cov_delta = coverage_check(p)
        score += cov_delta
        income_full = _ok(income_gap) and income_gap < -0.03   # only possible when an income target is set
        score += 8 if _ok(income_gap) and income_gap > 0.03 else (-30 if income_full else 0)
        score -= 8 * i
        if p.conversion_value == p.conversion_value:
            score -= 5  # STRK: you pay for an option, so it's less of a pure yield play
        amt, size = tranche(income_gap if _ok(income_gap) else NAN, 0.05, need=income_need_capital, income_idea=True)
        if income_full:
            amt, size = NAN, "Only by switching within your income sleeve, which is already over target"
        inc = amt * p.current_yield if _ok(amt) and amt > 0 else NAN
        moves.append(Move(
            f"buy-{p.symbol.lower()}", "Buy", "income", p.symbol,
            f"Buy {p.symbol} for {p.current_yield*100:.1f}% income"
            + (f" ({p.discount_to_par*100:+.1f}% vs par)" if abs(p.discount_to_par) > 0.02 else ""),
            _clamp(score), size, amt,
            payoff=(f"≈ {_usd(inc)}/yr income" if _ok(inc) else f"{p.current_yield*100:.2f}% current yield")
                   + (f", plus {p.upside_to_par*100:.1f}% upside if it returns to par" if p.discount_to_par < -0.02 else ""),
            horizon="12+ months",
            why=[f"{p.current_yield*100:.2f}% yield is {spread*1e4:,.0f}bp over the {rf*100:.1f}% risk-free rate.",
                 f"{'Cumulative' if p.cumulative else 'NON-cumulative'}, seniority rank {p.seniority} at {p.issuer}; "
                 f"{'variable rate the issuer manages toward $100 par' if p.rate_type == 'variable' else 'fixed rate'}.",
                 *([f"Below par: total return to par in a year ≈ {p.total_return_to_par_1y*100:.1f}%."] if p.discount_to_par < -0.02 else [])],
            risks=["Dividends depend on the issuer's ability to raise capital or hold cash. A long BTC bear market strains that.",
                   *(["Variable rate can be cut once it trades back near par."] if p.rate_type == "variable" else []),
                   *(["Non-cumulative: a skipped dividend is gone for good."] if not p.cumulative else []),
                   *cov_risks,
                   "Perpetual: no maturity to pull you back to par."],
            invalidation=f"Rate cut below market, dividend suspension, or {cov_inval}.",
            details={"issuer_btc_coverage": cov if _ok(cov) else None,
                     "issuer_pref_coverage_after_debt": p.issuer_pref_coverage_after_debt if _ok(p.issuer_pref_coverage_after_debt) else None,
                     "issuer_dividend_coverage_years": p.issuer_dividend_coverage_years if _ok(p.issuer_dividend_coverage_years) else None},
        ))

    # ---- 4b. Income-first goal --------------------------------------------
    if objective == "income":
        cur_income = report.annual_income if has_pf else 0.0
        top = [p for p in ranked if p.cumulative][:3] or ranked[:3]
        if top:
            wts = [max(p.current_yield, 0.0001) for p in top]
            tot_w = sum(wts)
            split = [(p, w / tot_w) for p, w in zip(top, wts)]
            blended = sum(p.current_yield * w for p, w in split)
            budget = deployable if has_pf and _ok(deployable) else NAN
            mix = ", ".join(f"{p.symbol} {w*100:.0f}%" for p, w in split)
            if _ok(budget) and budget > 0:
                add_inc = budget * blended
                moves.append(Move("income-ladder", "Build income", "income", " / ".join(p.symbol for p, _ in split),
                                  f"Put {_usd(budget)} of spare cash into a preferred income ladder ({blended*100:.1f}% blended)",
                                  _clamp(62 + blended * 100), f"{_usd(budget)}: {mix}", budget,
                                  payoff=f"≈ {_usd(add_inc)}/yr more income (≈ {_usd(add_inc/12)}/month)",
                                  horizon="Now, in 2-3 buys",
                                  why=["Your goal is maximum income.",
                                       f"Splits across the best risk-adjusted preferreds rather than chasing the single highest yield: "
                                       f"{', '.join(f'{p.symbol} {p.current_yield*100:.1f}% (rank {p.seniority} at {p.issuer})' for p, _ in split)}.",
                                       "Mixing issuers (Strategy and Strive) and seniority spreads the dividend risk."],
                                  risks=["All of these depend on bitcoin treasury companies; a deep BTC bear market is the shared risk.",
                                         "Variable rates can be cut; prices can fall below what you paid.",
                                         *sorted({r for q, _ in split for r in coverage_check(q)[1]})],
                                  invalidation="Any issuer's BTC coverage falling under ~2x ("
                                               + ", ".join(f"{q.issuer} {q.issuer_btc_coverage:.1f}x" if _ok(q.issuer_btc_coverage)
                                                           else f"{q.issuer} unknown" for q in {q.issuer: q for q, _ in split}.values())
                                               + "), or a rate cut."))
            tgt_m = _f_or_nan(goals.get("income_target_monthly"))
            if _ok(tgt_m) and tgt_m > 0:
                gap_yr = tgt_m * 12 - cur_income
                if gap_yr > 0:
                    need = gap_yr / blended if blended else NAN
                    moves.append(Move("income-target", "Income gap", "income", "Income target",
                                      f"You're {_usd(gap_yr/12)}/month short of your {_usd(tgt_m)}/month income target",
                                      _clamp(55 + min(gap_yr / max(tgt_m * 12, 1), 1) * 25),
                                      f"≈ {_usd(need)} more invested at {blended*100:.1f}% would close it",
                                      need, payoff=f"From {_usd(cur_income/12)}/month today to {_usd(tgt_m)}/month",
                                      horizon="Plan over the next months",
                                      why=[f"Preferred dividends today: {_usd(cur_income)}/yr ({_usd(cur_income/12)}/month).",
                                           "Option premium (covered calls, cash-secured puts) can add to this but varies month to month."
                                           + (f" Era shows a ≈ {_usd(m_surplus)}/month surplus you could direct here." if _ok(m_surplus) and m_surplus > 0 else "")],
                                      risks=["Reaching for yield concentrates risk in the most junior or least covered issues."],
                                      invalidation="A change in your income need."))
        # Turn growth shares into income without giving up all the upside
        strk = next((p for p in snap.prefs if p.symbol == "STRK" and _ok(p.current_yield)), None)
        mstr_sh = held.get("MSTR", 0.0) if has_pf else 0.0
        mstr_px = _f_or_nan(snap.quotes.get("MSTR", {}).get("price"))
        if strk and mstr_sh >= 20 and _ok(mstr_px):
            amt = mstr_sh * mstr_px * 0.25
            moves.append(Move("mstr-to-strk", "Swap", "income", "MSTR → STRK",
                              f"Swap a quarter of your MSTR common into STRK ({strk.current_yield*100:.1f}% yield, convertible)",
                              _clamp(58 + (10 if _ok(strk.conversion_premium) and strk.conversion_premium < 1 else 0)),
                              f"≈ {_usd(amt)} ({mstr_sh*0.25:,.0f} shares)", amt,
                              payoff=f"≈ {_usd(amt * strk.current_yield)}/yr of dividends from shares that pay none today",
                              horizon="Now",
                              why=["MSTR common pays no dividend; STRK pays 8% on $100 par and converts into 0.1 MSTR shares, "
                                   "so you keep some upside if MSTR rallies hard.",
                                   f"STRK is senior to MSTR common. Conversion premium today: {strk.conversion_premium*100:.0f}%."
                                   if _ok(strk.conversion_premium) else "STRK is senior to MSTR common."],
                              risks=["A taxable sale of MSTR if it's in a taxable account.",
                                     "Less upside than common in a big rally (the conversion premium)."],
                              invalidation="MSTR far below your cost basis (harvest the loss first) or STRK yield falling below ~7%."))

    # ---- 5. Swaps up the capital stack -----------------------------------
    by_sym = {p.symbol: p for p in snap.prefs}
    for sig in snap.signals:
        if sig.category == "credit" and "Seniority inversion" in sig.headline:
            sen, jun = sig.headline.split(": ")[1].split(" yields")[0], sig.headline.split("junior ")[-1]
            if not has_pf or held.get(jun):
                moves.append(Move(f"swap-{jun}-{sen}".lower(), "Swap", "rebalance", f"{jun} → {sen}",
                                  f"Swap {jun} into {sen}: more yield, more senior", 70 if held.get(jun) else 50,
                                  f"All {held.get(jun, 0):,.0f} shares of {jun}" if held.get(jun) else "If you hold the junior",
                                  payoff=sig.headline, horizon="Now", why=[sig.detail],
                                  risks=["Spreads/commissions on illiquid preferreds; check the bid/ask."],
                                  invalidation="The gap closing before you trade."))
    strd, strf = by_sym.get("STRD"), by_sym.get("STRF")
    if strd and strf and _ok(strd.current_yield) and _ok(strf.current_yield) and held.get("STRD"):
        pick = strd.current_yield - strf.current_yield
        if pick < 0.025:
            moves.append(Move("swap-strd-strf", "Swap", "rebalance", "STRD → STRF",
                              "Swap non-cumulative STRD into cumulative STRF", _clamp(55 + (0.025 - pick) * 1500),
                              f"{held['STRD']:,.0f} shares", payoff=f"Give up {pick*100:.2f}pp of yield for cumulative, senior claims",
                              horizon="Now", why=[f"STRD pays only {pick*100:.2f}pp more than STRF despite being junior and non-cumulative."],
                              risks=["Lower headline yield."], invalidation="The STRD-STRF spread widening past ~3pp."))

    # ---- 6. Rebalance / trim --------------------------------------------
    if has_pf:
        for name, row in w.iterrows():
            if name in ("cash",) or not _ok(row.get("drift")):
                continue
            if row["drift"] > 0.05:
                rich = name == "MSTR" and ((_ok(mnav) and mnav > 1.75) or (_ok(ratio_z) and ratio_z > 1.5))
                amt = row["drift"] * nav
                label = "Preferreds" if name == "income" else name
                moves.append(Move(f"trim-{name.lower()}", "Trim", "rebalance", label,
                                  f"Trim {label.lower() if name == 'income' else name} back to target ({row['weight']*100:.0f}% vs {row['target']*100:.0f}%)",
                                  _clamp(45 + row["drift"] * 250 + (15 if rich else 0)),
                                  f"Sell ≈ {_usd(amt)}", amt, payoff="Restores your intended risk mix",
                                  horizon="Now / next strength",
                                  why=[f"{label} {'are' if name == 'income' else 'is'} {row['drift']*100:+.0f}pp over target."]
                                      + (["It's also rich vs BTC on valuation."] if rich else []),
                                  risks=["Selling into momentum; consider covered calls as a softer trim."],
                                  invalidation="You deliberately raised your target."))

    # ---- 7. Hedge ---------------------------------------------------------
    if has_pf and (over_beta or (btc_down and _ok(beta_lev) and beta_lev > 0.7)):
        hedge_put = None
        sc = screens.get("MSTR")
        if sc is not None and not sc.empty:
            cand = sc[(sc["type"] == "put") & sc["dte"].between(45, 120)]
            if not cand.empty:
                hedge_put = cand.iloc[(cand["delta"] + 0.25).abs().argsort()].iloc[0]
        collar = _ok(skew) and skew > 0.06
        score = 40 + (max(beta_lev - max_beta, 0) * 60 if over_beta else 0) + (15 if btc_down else 0)
        moves.append(Move("hedge", "Hedge", "hedge", "MSTR / BTC",
                          ("Collar MSTR: buy a put, sell a call to pay for it" if collar else "Buy MSTR protective put spread"),
                          _clamp(score),
                          (f"Cover ≈ {_usd(report.btc_equiv_usd - max_beta * nav)} of excess BTC-beta" if over_beta
                           else "Cover 25-50% of MSTR delta"),
                          payoff="Caps the downside of a BTC drawdown on a book that's over its risk budget",
                          horizon="45-120 days",
                          why=[f"BTC-beta exposure is {beta_lev:.2f}x NAV vs your {max_beta:.2f}x limit." if over_beta
                               else f"BTC is below its 50- and 200-day averages with {beta_lev:.2f}x NAV of BTC-beta."]
                              + ([f"Puts are expensive (25Δ skew {skew*100:+.0f} pts), so finance them with calls."] if collar else [])
                              + ([f"Reference put: {hedge_put['expiry']} ${hedge_put['strike']:,.0f} (Δ {hedge_put['delta']:.2f}, "
                                  f"${hedge_put['premium']:.2f})"] if hedge_put is not None else []),
                          risks=["Hedges cost carry if the market rallies.", "A collar gives up upside above the call strike."],
                          invalidation="BTC reclaiming its 200-day average and exposure back inside limits.",
                          ))

    # ---- 8. Long optionality when vol is cheap ----------------------------
    if _ok(vrp) and vrp < -0.05 and btc_up:
        moves.append(Move("call-spread", "Buy calls", "options", "MSTR",
                          "Buy an MSTR call spread instead of stock", _clamp(45 + (-vrp) * 150),
                          "Risk 0.5-1% of NAV in premium", payoff="Defined-risk upside at below-realized vol",
                          horizon="60-120 days",
                          why=[f"Implied vol {iv*100:.0f}% is below realized {rv*100:.0f}%: options are cheap.",
                               "BTC is in an uptrend."],
                          risks=["Premium can expire worthless."], invalidation="IV back above realized."))

    # ---- 9. Position maintenance -----------------------------------------
    if has_pf:
        for a in report.alerts:
            if not a.startswith(("Short ", "Long ")):
                continue  # data alerts (unpriced ticker, double count) stay on the Portfolio page
            moves.append(Move(f"alert-{len(moves)}", "Roll / close", "options", a.split(" ")[1] if " " in a else "",
                              a.split(":")[0], 80, "That position", payoff="Avoids an unwanted assignment or decay",
                              horizon="This week", why=[a], risks=["Rolling locks in a loss on the short leg."]))

    # ---- 9b. Bank cash & monthly surplus (from Era) -----------------------
    if _ok(months_covered) and months_covered < reserve_months:
        short = reserve_need - bank_cash
        moves.append(Move("build-reserve", "Build reserve", "hold", "Bank cash",
                          f"Top up your emergency reserve ({months_covered:.1f} of {reserve_months:.0f} months)",
                          _clamp(70 + (reserve_months - months_covered) * 4),
                          f"Add ≈ {_usd(short)} before investing more",
                          payoff="Keeps a bad month from forcing you to sell BTC-linked assets at the lows",
                          horizon="Next 1-3 months",
                          why=[f"Bank cash covers {months_covered:.1f} months of spending (net of card balances), "
                               f"below your {reserve_months:.0f}-month target. Source: Era."],
                          risks=["Slower portfolio growth while you build it."],
                          invalidation="Reserve back above target."))
    elif _ok(bank_excess) and bank_excess > 0:
        trend_ok = not btc_down
        best_signal = max((sg.score for sg in snap.signals), default=0)
        score = 45 + (10 if trend_ok else -10) + (10 if best_signal >= 2 else 0)
        tranche_amt = bank_excess / 3
        moves.append(Move("deploy-bank-cash", "Deploy cash", "accumulate", "Bank → portfolio",
                          f"Move idle bank cash into the portfolio in tranches",
                          _clamp(score), f"{_usd(bank_excess)} above your {reserve_months:.0f}-month reserve; "
                          f"≈ {_usd(tranche_amt)} a month over 3 months",
                          payoff="Puts idle cash to work toward your targets without timing the market in one shot",
                          horizon="3 months",
                          why=[f"Era shows {_usd(bank_cash)} in checking/savings and ≈ {_usd(m_exp)}/month of spending, "
                               f"so {_usd(bank_excess)} sits above a {reserve_months:.0f}-month reserve"
                               + (f" after {_usd(card_debt)} of card balances." if card_debt else "."),
                               "Spread it across the moves above, starting with the highest-conviction one."],
                          risks=["Cash in checking may be earmarked (taxes, a purchase). Leave that out.",
                                 "BTC-linked assets can fall 50%+; only deploy what you won't need."],
                          invalidation="A big planned expense, or BTC breaking down."))
    if _ok(m_surplus) and m_surplus > 0 and not (_ok(months_covered) and months_covered < reserve_months):
        tg = {"income": 1.0} if objective == "income" else (targets or {"BTC": 0.4, "MSTR": 0.3, "income": 0.3})
        tot = sum(v for k, v in tg.items() if k != "cash") or 1
        split = ", ".join(f"{('Preferreds' if k == 'income' else k)} {_usd(m_surplus * v / tot)}"
                          for k, v in tg.items() if k != "cash" and v > 0)
        moves.append(Move("dca-surplus", "Invest monthly", "accumulate", "Monthly surplus",
                          f"Automate a monthly buy from your ≈ {_usd(m_surplus)}/month surplus",
                          _clamp(50 + (8 if not btc_down else -5)),
                          f"Up to {_usd(m_surplus)}/month: {split}",
                          payoff="Dollar-cost averaging removes timing risk and steadily builds the positions",
                          horizon="Ongoing, review quarterly",
                          why=([f"Your goal is maximum income, so all of it goes to the preferred income sleeve."] if objective == "income" else []) + [f"Era's last 90 days: income {_usd(era.get('income_90d'))}, spending {_usd(era.get('expense_90d'))}, "
                               f"net ≈ {_usd(m_surplus)} a month.",
                               "The split follows your portfolio targets" + ("." if targets else " (defaults until you set targets).")],
                          risks=["The surplus may be overstated if transfers or card payments are counted as income in Era. "
                                 "Check the Settings page warning.", "Irregular income makes a fixed amount risky; start with half."],
                          invalidation="Surplus turning negative, or a large planned expense."))

    # ---- Goal tilt ---------------------------------------------------------
    TILT = {
        "income": {"income": 15, "accumulate": -15, "options_sell": 10, "options_buy": -10},
        "growth": {"income": -10, "accumulate": 10, "options_buy": 5},
        "btc": {"income": -10, "accumulate": 15, "options_sell": -5},
    }.get(objective, {})
    label = GOAL_LABELS.get(objective, objective)
    for m in moves:
        k = m.kind
        if k == "options":
            k = "options_sell" if m.action.startswith("Sell") else "options_buy" if m.action.startswith("Buy") else k
        d = TILT.get(k, 0)
        if d:
            m.conviction = _clamp(m.conviction + d)
            if not any("your goal" in w.lower() for w in m.why):
                m.why.append(f"{'Fits' if d > 0 else 'Less aligned with'} your goal: {label}.")

    # ---- 10. Baselines: keep cash / do nothing ----------------------------
    best_other = max([m.conviction for m in moves], default=0)
    rv_btc = btc.rv20 if btc else NAN
    cash_pct = cash / nav if has_pf and nav else NAN
    hold_score = 72 - best_other * 0.55
    why_cash = [f"Cash earns ≈ {rf*100:.1f}% risk-free while you wait. Optionality has value."]
    if _ok(months_covered):
        why_cash.append(f"Bank cash covers {months_covered:.1f} months of spending (Era).")
    if btc_down and not oversold:
        hold_score += 18
        why_cash.append("BTC is below its 50- and 200-day averages and not yet oversold. No rush to catch a falling knife.")
    if _ok(rv_btc) and rv_btc > 0.65:
        hold_score += 8
        why_cash.append(f"BTC realized vol is elevated ({rv_btc*100:.0f}%), so better entries often come with patience.")
    if snap.stale:
        hold_score += 4
        why_cash.append("Some config inputs (holdings/rates) are stale. Refresh them before acting on valuation signals.")
    if best_other < 55:
        why_cash.append("No other move has a strong edge right now.")
    build = has_pf and min_cash_pct is not None and _ok(cash_pct) and cash_pct < min_cash_pct
    if build:
        hold_score += 25
        why_cash.insert(0, f"Cash is {cash_pct*100:.1f}% of NAV, below your {min_cash_pct*100:.0f}% reserve.")
    moves.append(Move("keep-cash", "Build cash" if build else "Keep cash", "hold", "Cash",
                      "Raise cash to your reserve" if build else "Keep cash on the sidelines", _clamp(hold_score),
                      (f"Raise ≈ {_usd(nav*min_cash_pct - cash)}" if build else
                       (f"Hold {_usd(cash)} ({cash_pct*100:.0f}% of NAV)" if has_pf else "Hold your dry powder")),
                      payoff=f"{rf*100:.1f}% yield, zero drawdown, and the ability to act on the next dislocation",
                      horizon="Until a signal strengthens", why=why_cash,
                      risks=["Opportunity cost if BTC rallies.", "Cash loses to inflation over long horizons."],
                      invalidation="A move above scoring 70+, or BTC reclaiming its trend."))

    has_targets = bool(targets)
    in_band = has_pf and has_targets and all(not _ok(r.get("drift")) or abs(r["drift"]) <= 0.05 for _, r in w.iterrows())
    nothing_score = 60 - best_other * 0.45 + (15 if in_band else (0 if not has_targets else -10)) \
        - (10 if report and report.alerts else 0)
    why_nothing = (["Your allocation is within 5pp of every target."] if in_band else
                   ["You haven't set allocation targets, so there's nothing to rebalance against."] if has_pf and not has_targets else [])
    if not has_pf:
        why_nothing.append("Load a portfolio to see whether your positioning already fits the signals.")
    if best_other < 60:
        why_nothing.append("The strongest alternative has only moderate conviction, so trading costs and taxes eat a thin edge.")
    why_nothing.append("Doing nothing is a position: the thesis on each holding still has to be wrong before you change it.")
    moves.append(Move("do-nothing", "Do nothing", "hold", "Portfolio", "Stay the course: no changes",
                      _clamp(nothing_score), "No trades", payoff="No costs, no taxes, no regret from overtrading",
                      horizon="Review next week", why=why_nothing,
                      risks=["Drift accumulates if markets keep moving the same way."],
                      invalidation="Any move scoring 70+, or an allocation drifting >5pp."))

    moves.sort(key=lambda m: -m.conviction)
    return moves
