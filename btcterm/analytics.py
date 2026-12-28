"""Treasury (mNAV), preferred-stock and price/volatility analytics."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .config import Config

NAN = float("nan")


def _num(x) -> float:
    try:
        v = float(x)
        return v if math.isfinite(v) else NAN
    except (TypeError, ValueError):
        return NAN


# ---------------------------------------------------------------------------
# Price / volatility statistics
# ---------------------------------------------------------------------------

def log_returns(s: pd.Series) -> pd.Series:
    return np.log(s / s.shift(1)).dropna()


def realized_vol(s: pd.Series, window: int = 20, periods: int = 252) -> float:
    r = log_returns(s).tail(window)
    return float(r.std() * math.sqrt(periods)) if len(r) > 2 else NAN


def beta_corr(asset: pd.Series, bench: pd.Series, window: int = 120) -> tuple[float, float]:
    a, b = log_returns(asset), log_returns(bench)
    df = pd.concat([a, b], axis=1, join="inner").dropna().tail(window)
    if len(df) < 20:
        return NAN, NAN
    cov = np.cov(df.iloc[:, 0], df.iloc[:, 1])
    beta = cov[0, 1] / cov[1, 1] if cov[1, 1] else NAN
    return float(beta), float(df.corr().iloc[0, 1])


def zscore_last(s: pd.Series) -> float:
    s = s.dropna()
    if len(s) < 20 or s.std() == 0:
        return NAN
    return float((s.iloc[-1] - s.mean()) / s.std())


def rsi(s: pd.Series, n: int = 14) -> float:
    d = s.diff().dropna()
    if len(d) < n + 1:
        return NAN
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = up.iloc[-1] / dn.iloc[-1] if dn.iloc[-1] else np.inf
    return float(100 - 100 / (1 + rs))


@dataclass
class TechSnapshot:
    symbol: str
    price: float
    ret_1w: float
    ret_1m: float
    ret_3m: float
    rv20: float
    rv60: float
    sma50: float
    sma200: float
    drawdown: float       # from trailing high in the window
    rsi14: float
    beta_btc: float
    corr_btc: float


def tech_snapshot(sym: str, s: pd.Series, btc: pd.Series | None, crypto: bool = False) -> TechSnapshot:
    periods = 365 if crypto else 252
    px = float(s.iloc[-1])

    def ret(n):
        return float(px / s.iloc[-n - 1] - 1) if len(s) > n else NAN

    b, c = (1.0, 1.0) if btc is None or sym == "BTC" else beta_corr(s, btc)
    return TechSnapshot(
        symbol=sym,
        price=px,
        ret_1w=ret(5),
        ret_1m=ret(21),
        ret_3m=ret(63),
        rv20=realized_vol(s, 20, periods),
        rv60=realized_vol(s, 60, periods),
        sma50=float(s.tail(50).mean()) if len(s) >= 50 else NAN,
        sma200=float(s.tail(200).mean()) if len(s) >= 200 else NAN,
        drawdown=float(px / s.max() - 1),
        rsi14=rsi(s),
        beta_btc=b,
        corr_btc=c,
    )


# ---------------------------------------------------------------------------
# Bitcoin treasury companies
# ---------------------------------------------------------------------------

STRESS_MOVES = (-0.20, -0.35, -0.50)


@dataclass
class TreasuryMetrics:
    symbol: str
    price: float
    shares: float
    market_cap: float
    btc_holdings: float
    btc_price: float
    btc_nav: float
    mnav: float                 # market cap / BTC NAV
    ev_mnav: float              # (mcap + debt + preferred - cash) / BTC NAV, if inputs known
    sats_per_share: float
    implied_btc_price: float    # BTC price at which mNAV would be 1.0
    unrealized_pnl: float
    btc_coverage: float         # BTC NAV / (debt + preferred): credit cushion for the preferreds
    as_of: str
    notes: list[str] = field(default_factory=list)
    debt_usd: float = NAN
    preferred_notional_usd: float = NAN
    cash_usd: float = NAN
    reserve_usd: float = NAN
    annual_preferred_dividends_usd: float = NAN
    pref_coverage_after_debt: float = NAN   # (BTC NAV - debt) / preferred: what's left for preferreds once debt is paid
    dividend_coverage_years: float = NAN    # (cash + reserve) / annual preferred dividends
    stress: list[dict] = field(default_factory=list)   # coverage at BTC -20/-35/-50%
    stress_flag: bool = False                          # any coverage < 1.0x in the stress cases
    provenance: dict = field(default_factory=dict)
    stale_fields: list[dict] = field(default_factory=list)


def coverage(btc_nav: float, debt: float, pref: float, cash: float = NAN, reserve: float = NAN,
             annual_divs: float = NAN, reserve_in_cash: bool = True) -> dict:
    """The coverage math on its own (no I/O), so it can be checked by hand.

    btc_coverage            = btc_nav / (debt + pref)              needs both debt and pref
    pref_coverage_after_debt = (btc_nav - debt) / pref             needs both
    dividend_coverage_years = (cash + reserve) / annual_divs       reserve not added twice when it's held in cash
    """
    def ok(x):
        return isinstance(x, (int, float)) and math.isfinite(x)

    out = {"btc_coverage": NAN, "pref_coverage_after_debt": NAN, "dividend_coverage_years": NAN}
    if ok(btc_nav) and ok(debt) and ok(pref) and debt + pref > 0:
        out["btc_coverage"] = btc_nav / (debt + pref)
    if ok(btc_nav) and ok(debt) and ok(pref) and pref > 0:
        out["pref_coverage_after_debt"] = (btc_nav - debt) / pref
    if ok(annual_divs) and annual_divs > 0 and (ok(cash) or ok(reserve)):
        c = cash if ok(cash) else 0.0
        r = reserve if ok(reserve) else 0.0
        liquid = max(c, r) if reserve_in_cash else c + r
        out["dividend_coverage_years"] = liquid / annual_divs
    return out


def treasury_metrics(sym: str, inst: dict, quote: dict, btc_price: float, resolved: dict | None = None,
                     today=None) -> TreasuryMetrics:
    """`resolved` comes from fundamentals.resolve() (fetched + manual values with provenance).
    Without it, the plain config values are used."""
    from . import fundamentals as F

    if resolved is None:
        resolved = {k: F._cfg_fact(inst, k) for k in ("btc_holdings", "shares_outstanding", "debt_usd", "cash_usd",
                                                        "reserve_usd", "preferred_notional_usd",
                                                        "annual_preferred_dividends_usd")}
        resolved["series"] = {}
        resolved["reserve_in_cash"] = bool(inst.get("reserve_in_cash", True))

    def val(key):
        f = resolved.get(key)
        return _num(f.value) if f is not None else NAN

    notes = []
    price = _num(quote.get("price"))
    shares = val("shares_outstanding")
    shares_from_feed = False
    if not shares > 0:
        shares = _num(quote.get("shares_outstanding"))
        shares_from_feed = shares > 0
        if not shares_from_feed:
            notes.append("share count unavailable: set shares_outstanding in config")
    mcap = price * shares
    holdings = val("btc_holdings")
    nav = holdings * btc_price
    debt, pref, cash = val("debt_usd"), val("preferred_notional_usd"), val("cash_usd")
    reserve, divs = val("reserve_usd"), val("annual_preferred_dividends_usd")

    ev_mnav = NAN
    if debt == debt and pref == pref:
        ev = mcap + debt + pref - (cash if cash == cash else 0.0)
        ev_mnav = ev / nav if nav else NAN
        if cash != cash:
            notes.append("EV-mNAV counts cash as $0: cash isn't known")
    else:
        missing = [n for n, v in (("debt", debt), ("preferred notional", pref)) if v != v]
        notes.append(f"EV-mNAV and BTC coverage need {' and '.join(missing)} (refresh data or add a manual override)")

    cov = coverage(nav, debt, pref, cash, reserve, divs, resolved.get("reserve_in_cash", True))
    stress = []
    for m in STRESS_MOVES:
        c = coverage(nav * (1 + m), debt, pref)
        stress.append({"btc_move": m, "btc_price": btc_price * (1 + m), **{k: c[k] for k in ("btc_coverage", "pref_coverage_after_debt")}})
    flag = any(v == v and v < 1.0 for row in stress for v in (row["btc_coverage"], row["pref_coverage_after_debt"]))

    prov = F.provenance(resolved, today)
    stale_list = F.stale_fields(sym, resolved, today)
    if shares_from_feed:  # the price feed's share count stands in for a missing filing value
        prov["shares_outstanding"] = {"value": shares, "as_of": None, "age_days": None, "source": "price feed (Yahoo)",
                                      "manual": False, "note": "latest share count reported by the quote feed",
                                      "url": "", "fetched_at": None}
        stale_list = [f for f in stale_list if f["field"] != "shares_outstanding"]

    btc_fact = resolved.get("btc_holdings")
    cost = _num(inst.get("btc_cost_basis_usd"))
    return TreasuryMetrics(
        symbol=sym,
        price=price,
        shares=shares,
        market_cap=mcap,
        btc_holdings=holdings,
        btc_price=btc_price,
        btc_nav=nav,
        mnav=mcap / nav if nav else NAN,
        ev_mnav=ev_mnav,
        sats_per_share=holdings / shares * 1e8 if shares > 0 else NAN,
        implied_btc_price=mcap / holdings if holdings else NAN,
        unrealized_pnl=nav - cost if cost == cost else NAN,
        btc_coverage=cov["btc_coverage"],
        as_of=(btc_fact.as_of if btc_fact and btc_fact.as_of else str(inst.get("as_of", ""))),
        notes=notes,
        debt_usd=debt,
        preferred_notional_usd=pref,
        cash_usd=cash,
        reserve_usd=reserve,
        annual_preferred_dividends_usd=divs,
        pref_coverage_after_debt=cov["pref_coverage_after_debt"],
        dividend_coverage_years=cov["dividend_coverage_years"],
        stress=stress,
        stress_flag=flag,
        provenance=prov,
        stale_fields=stale_list,
    )


# ---------------------------------------------------------------------------
# Perpetual preferreds
# ---------------------------------------------------------------------------

@dataclass
class PreferredMetrics:
    symbol: str
    issuer: str
    price: float
    par: float
    rate: float
    rate_type: str
    cumulative: bool
    seniority: int
    annual_dividend: float
    current_yield: float
    effective_yield: float       # compounded at the payment frequency
    discount_to_par: float       # negative = below par
    spread_bps: float            # current yield over the risk-free rate
    upside_to_par: float
    total_return_to_par_1y: float  # yield + pull-to-par if it reverts to par in a year
    conversion_value: float      # STRK only
    conversion_premium: float
    feed_name: str
    warnings: list[str] = field(default_factory=list)
    issuer_btc_coverage: float = NAN            # issuer's BTC NAV / (debt + preferred)
    issuer_pref_coverage_after_debt: float = NAN
    issuer_dividend_coverage_years: float = NAN
    issuer_stress_flag: bool = False            # coverage < 1.0x somewhere in the BTC -20/-35/-50% cases
    shares_outstanding: float = NAN             # this series, from filings or a manual override
    notional_usd: float = NAN
    annual_dividends_usd: float = NAN


def preferred_metrics(sym: str, inst: dict, quote: dict, rf: float, common_price: float = NAN) -> PreferredMetrics:
    price = _num(quote.get("price"))
    par = _num(inst.get("par", 100))
    rate = _num(inst.get("rate"))
    n = int(inst.get("payments_per_year", 4))
    div = par * rate
    cy = div / price if price > 0 else NAN
    eff = (1 + cy / n) ** n - 1 if cy == cy else NAN
    warnings = []
    feed_name = str(quote.get("name", ""))
    must = inst.get("name_must_contain")
    if must and "[demo]" not in feed_name and must.lower() not in feed_name.lower():
        warnings.append(f"feed name '{feed_name}' doesn't contain '{must}': symbol may map to a different security")
    if price == price and not (par * 0.2 < price < par * 3):
        warnings.append(f"price {price:.2f} is far from par {par:.0f}: check the symbol mapping")
    conv_val, conv_prem = NAN, NAN
    ratio = _num(inst.get("conversion_ratio"))
    if ratio == ratio and common_price == common_price:
        conv_val = ratio * common_price
        conv_prem = price / conv_val - 1 if conv_val else NAN
    return PreferredMetrics(
        symbol=sym,
        issuer=str(inst.get("issuer", "")),
        price=price,
        par=par,
        rate=rate,
        rate_type=str(inst.get("rate_type", "fixed")),
        cumulative=bool(inst.get("cumulative", True)),
        seniority=int(inst.get("seniority", 9)),
        annual_dividend=div,
        current_yield=cy,
        effective_yield=eff,
        discount_to_par=price / par - 1 if par else NAN,
        spread_bps=(cy - rf) * 1e4 if cy == cy else NAN,
        upside_to_par=par / price - 1 if price else NAN,
        total_return_to_par_1y=(div + par - price) / price if price else NAN,
        conversion_value=conv_val,
        conversion_premium=conv_prem,
        feed_name=feed_name,
        warnings=warnings,
    )


def preferred_table(cfg: Config, quotes: dict[str, dict]) -> list[PreferredMetrics]:
    out = []
    for sym in cfg.by_kind("preferred"):
        q = quotes.get(sym, {})
        if "error" in q or not q:
            continue
        inst = cfg.inst(sym)
        common = _num(quotes.get(inst.get("issuer", ""), {}).get("price"))
        out.append(preferred_metrics(sym, inst, q, cfg.risk_free, common))
    return sorted(out, key=lambda p: (p.issuer, p.seniority))


def seniority_inversions(prefs: list[PreferredMetrics]) -> list[tuple[str, str, float]]:
    """Pairs (senior, junior, gap) where a more senior preferred of the same
    issuer yields MORE than a junior one: the market is paying you more to
    take less risk, which is worth a look."""
    out = []
    by_issuer: dict[str, list[PreferredMetrics]] = {}
    for p in prefs:
        by_issuer.setdefault(p.issuer, []).append(p)
    for lst in by_issuer.values():
        lst.sort(key=lambda p: p.seniority)
        for i, sen in enumerate(lst):
            for jun in lst[i + 1:]:
                # STRK's yield is depressed by its conversion option, so skip it
                if not math.isnan(jun.conversion_value):
                    continue
                if sen.current_yield > jun.current_yield:
                    out.append((sen.symbol, jun.symbol, sen.current_yield - jun.current_yield))
    return out
