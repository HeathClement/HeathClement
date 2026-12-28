"""Gathers market data once and computes every analytic the views need."""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field

import pandas as pd

from . import analytics as A
from . import options as O
from .config import Config
from .data import Provider

NAN = float("nan")


@dataclass
class OptionView:
    symbol: str
    expiry: str
    spot: float
    chain: pd.DataFrame
    summary: O.ChainSummary
    multiplier: float


@dataclass
class Snapshot:
    asof: dt.datetime
    quotes: dict[str, dict]
    tech: dict[str, A.TechSnapshot]
    treasury: dict[str, A.TreasuryMetrics]
    prefs: list[A.PreferredMetrics]
    vol: dict[str, OptionView]           # ~30-DTE chain per optionable underlying
    signals: list["Signal"] = field(default_factory=list)
    stale: list[tuple[str, str, int]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    history: dict[str, pd.Series] = field(default_factory=dict)


@dataclass
class Signal:
    asset: str
    category: str          # valuation | volatility | income | trend | credit
    score: int             # -2 (bearish / avoid / rich) ... +2 (bullish / attractive / cheap)
    headline: str
    detail: str


def pick_expiry(expiries: list[str], target_days: int = 30, today: dt.date | None = None) -> str | None:
    today = today or dt.date.today()
    best, best_d = None, 1e9
    for e in expiries:
        d = (dt.date.fromisoformat(e) - today).days
        if d < 5:
            continue
        if abs(d - target_days) < best_d:
            best, best_d = e, abs(d - target_days)
    return best or (expiries[0] if expiries else None)


def option_view(p: Provider, cfg: Config, sym: str, expiry: str | None = None,
                today: dt.date | None = None) -> OptionView | None:
    exps = p.expirations(sym)
    if not exps:
        return None
    expiry = expiry or pick_expiry(exps, 30, today)
    spot = p.option_spot(sym)
    raw = p.chain(sym, expiry)
    if raw.empty:
        return None
    df = O.enrich_chain(raw, spot, expiry, cfg.risk_free, today)
    mult = O.multiplier(sym, p)
    return OptionView(sym, expiry, spot, df, O.summarize_chain(df, spot, expiry, cfg.risk_free, mult, today), mult)


def build_snapshot(p: Provider, cfg: Config, with_options: bool = True,
                   today: dt.date | None = None, store="auto") -> Snapshot:
    """`store`: a fundamentals.FundamentalsStore with fetched treasury data, None for config only,
    or "auto" (the saved store for live data, config only for the demo)."""
    from . import fundamentals as F
    if store == "auto":
        store = F.FundamentalsStore() if p.name == "live" else None
    syms = list(cfg.instruments)
    errors: list[str] = []
    quotes = p.quotes(syms)
    for s, q in quotes.items():
        if "error" in q:
            errors.append(f"{s}: {q['error']}")

    hist: dict[str, pd.Series] = {}
    for s in syms:
        try:
            hist[s] = p.history(s)
        except Exception as e:
            errors.append(f"{s} history: {e}")
    btc_h = hist.get("BTC")
    tech = {}
    for s, h in hist.items():
        if len(h) > 5:
            tech[s] = A.tech_snapshot(s, h, btc_h, crypto=cfg.inst(s).get("kind") == "crypto")

    btc_px = A._num(quotes.get("BTC", {}).get("price"))
    treasury = {}
    resolved = {}
    for s in cfg.by_kind("treasury_equity"):
        resolved[s] = F.resolve(s, cfg, store, today)
        if "error" not in quotes.get(s, {"error": 1}):
            treasury[s] = A.treasury_metrics(s, cfg.inst(s), quotes[s], btc_px, resolved[s], today)

    prefs = A.preferred_table(cfg, quotes)
    for pm in prefs:  # each preferred carries its own issuer's coverage and its series size
        t = treasury.get(pm.issuer)
        if t:
            pm.issuer_btc_coverage = t.btc_coverage
            pm.issuer_pref_coverage_after_debt = t.pref_coverage_after_debt
            pm.issuer_dividend_coverage_years = t.dividend_coverage_years
            pm.issuer_stress_flag = t.stress_flag
        ser = resolved.get(pm.issuer, {}).get("series", {}).get(pm.symbol)
        if ser:
            if ser["shares"] is not None and ser["shares"].value is not None:
                pm.shares_outstanding = float(ser["shares"].value)
            if ser["notional"] is not None:
                pm.notional_usd = ser["notional"]
            if ser["annual_dividends"] is not None:
                pm.annual_dividends_usd = ser["annual_dividends"]

    # Stale warnings: preferreds keep their config as_of check; treasury issuers are judged
    # field by field (BTC holdings > 7 days, balance sheet > 100 days, or missing).
    stale = [x for x in cfg.stale_items(today) if cfg.inst(x[0]).get("kind") != "treasury_equity"]
    for s, t in treasury.items():
        for f in t.stale_fields:
            stale.append((f"{s} {f['field']}", f["as_of"] or "missing", f["age"]))

    vol: dict[str, OptionView] = {}
    if with_options:
        for s in ("MSTR", "BTC", "ASST"):
            if s not in cfg.instruments:
                continue
            try:
                v = option_view(p, cfg, s, today=today)
                if v:
                    vol[s] = v
            except Exception as e:
                errors.append(f"{s} options: {e}")

    snap = Snapshot(
        asof=dt.datetime.now(),
        quotes=quotes,
        tech=tech,
        treasury=treasury,
        prefs=prefs,
        vol=vol,
        stale=stale,
        errors=errors,
        history=hist,
    )
    snap.signals = scan(snap, hist, cfg)
    return snap


# ---------------------------------------------------------------------------
# Opportunity scanner
# ---------------------------------------------------------------------------

def _pct(x):
    return f"{x * 100:+.1f}%" if x == x else "n/a"


def scan(snap: Snapshot, hist: dict[str, pd.Series], cfg: Config) -> list[Signal]:
    sig: list[Signal] = []
    add = lambda *a: sig.append(Signal(*a))  # noqa: E731

    # --- Treasury valuation -------------------------------------------------
    btc_h = hist.get("BTC")
    for s, t in snap.treasury.items():
        if t.mnav == t.mnav:
            if t.mnav < 1.0:
                add(s, "valuation", 2, f"{s} trades below its BTC NAV (mNAV {t.mnav:.2f}x)",
                    f"Market cap ${t.market_cap/1e9:.1f}B vs BTC held ${t.btc_nav/1e9:.1f}B. Buying {s} gets "
                    f"BTC exposure at a {(1 - t.mnav) * 100:.0f}% discount, plus the risk that the discount widens. "
                    f"A discount also makes new equity issuance dilutive, which pushes the company toward "
                    f"preferred and debt funding.")
            elif t.mnav > 2.5:
                add(s, "valuation", -2, f"{s} mNAV is rich at {t.mnav:.2f}x",
                    "A high premium makes issuance accretive for the company but means you pay well over "
                    "spot for BTC exposure. Spot BTC or an ETF is cheaper beta.")
            elif t.mnav > 1.75:
                add(s, "valuation", -1, f"{s} mNAV elevated at {t.mnav:.2f}x",
                    "Premium above typical ranges, so lean toward spot BTC for marginal exposure.")
        # Ratio of the stock to BTC: a regime-free cheap/rich gauge
        h = hist.get(s)
        if h is not None and btc_h is not None:
            ratio = (h / btc_h).dropna()
            z = A.zscore_last(ratio)
            if z == z and abs(z) >= 1.5:
                add(s, "valuation", 1 if z < 0 else -1,
                    f"{s}/BTC ratio {'cheap' if z < 0 else 'rich'} at {z:+.1f}σ vs its 1y range",
                    f"The stock has {'under' if z < 0 else 'out'}performed BTC by an unusual amount. "
                    f"Mean reversion favors {'rotating BTC into ' + s if z < 0 else 'rotating ' + s + ' into BTC'}, "
                    f"but holdings changes shift this ratio too.")

    # --- Trend --------------------------------------------------------------
    for s in ("BTC", "MSTR", "ASST"):
        t = snap.tech.get(s)
        if not t:
            continue
        if t.sma200 == t.sma200:
            above50, above200 = t.price > t.sma50, t.price > t.sma200
            if above50 and above200:
                add(s, "trend", 1, f"{s} above 50d and 200d averages", f"Uptrend intact. RSI {t.rsi14:.0f}.")
            elif not above50 and not above200:
                add(s, "trend", -1, f"{s} below 50d and 200d averages",
                    f"Downtrend. {t.drawdown*100:.0f}% off the 1y high. RSI {t.rsi14:.0f}.")
        if t.rsi14 == t.rsi14 and t.rsi14 < 30:
            add(s, "trend", 1, f"{s} oversold (RSI {t.rsi14:.0f})", "Short-term bounce odds elevated. Scale in rather than chase.")
        elif t.rsi14 == t.rsi14 and t.rsi14 > 70:
            add(s, "trend", -1, f"{s} overbought (RSI {t.rsi14:.0f})", "Consider trimming or overwriting calls into strength.")

    # --- Volatility ---------------------------------------------------------
    for s, v in snap.vol.items():
        t = snap.tech.get(s)
        sm = v.summary
        if sm.quoted_share < 0.3:
            add(s, "data", 0, f"{s} options: no live quotes (market closed?)",
                "Bids and asks are empty, so implied vol comes from last trades, which can be hours or days old. "
                "Volatility signals are paused until the market reopens.")
            continue
        if t and sm.atm_iv == sm.atm_iv and t.rv20 == t.rv20:
            vrp = sm.atm_iv - t.rv20
            if vrp > 0.15:
                add(s, "volatility", 1, f"{s} options rich: IV {sm.atm_iv*100:.0f}% vs 20d RV {t.rv20*100:.0f}%",
                    f"Implied is {vrp*100:.0f} vol points over realized. That favors selling premium: covered calls on "
                    f"stock you hold, or cash-secured puts at levels you'd own it. See the screener ({sm.expiry}).")
            elif vrp < -0.05:
                add(s, "volatility", 1, f"{s} options cheap: IV {sm.atm_iv*100:.0f}% vs 20d RV {t.rv20*100:.0f}%",
                    "Implied is below realized. That favors buying optionality: long calls or call spreads instead of "
                    "stock, or protective puts on existing positions.")
        if sm.skew_25d == sm.skew_25d:
            if sm.skew_25d > 0.08:
                add(s, "volatility", 0, f"{s} put skew steep ({sm.skew_25d*100:+.0f} vol pts 25Δ)",
                    "Downside protection is expensive. Put spreads or collars financed with calls are cheaper than outright puts. "
                    "Selling puts gets paid extra.")
            elif sm.skew_25d < -0.03:
                add(s, "volatility", 0, f"{s} call skew ({sm.skew_25d*100:+.0f} vol pts 25Δ)",
                    "Upside calls are bid over puts, a sign of speculative demand. Overwriting calls gets paid extra, "
                    "and puts are relatively cheap hedges.")
        if sm.put_call_oi == sm.put_call_oi and sm.put_call_oi > 1.3:
            add(s, "volatility", 0, f"{s} put/call OI {sm.put_call_oi:.2f}", "Heavy put positioning (hedged or bearish).")
        if sm.max_pain == sm.max_pain and sm.spot:
            gap = sm.max_pain / sm.spot - 1
            if abs(gap) > 0.10 and sm.dte <= 14:
                add(s, "volatility", 0, f"{s} max pain {sm.max_pain:,.0f} ({_pct(gap)}) into {sm.expiry}",
                    "Weak magnet effect near expiry. Treat it as context, not a signal on its own.")

    # --- Preferreds / income ------------------------------------------------
    for p in snap.prefs:
        for w in p.warnings:
            add(p.symbol, "data", 0, f"{p.symbol} data warning", w)
        if p.rate_type == "variable" and p.discount_to_par < -0.05:
            add(p.symbol, "income", 2,
                f"{p.symbol} {_pct(p.discount_to_par)} below par at a {p.current_yield*100:.1f}% current yield",
                f"Variable-rate preferreds are managed to trade near ${p.par:.0f}. The issuer's lever is raising the rate, "
                f"so a discount means extra yield now plus {p.upside_to_par*100:.1f}% pull-to-par if the "
                f"peg is restored. The risk is the issuer cutting the rate or being unable to fund dividends in a BTC drawdown.")
        elif p.rate_type == "variable" and p.discount_to_par > 0.02:
            add(p.symbol, "income", -1, f"{p.symbol} above par ({_pct(p.discount_to_par)})",
                "The issuer is likely to cut the rate or sell more at the market, so upside is capped.")
        if p.conversion_premium == p.conversion_premium:
            if p.conversion_premium < 0.25:
                add(p.symbol, "income", 1, f"{p.symbol} conversion premium only {p.conversion_premium*100:.0f}%",
                    f"Trades close to its MSTR conversion value (${p.conversion_value:.2f}), so it acts like MSTR with "
                    f"an {p.current_yield*100:.1f}% yield and a preferred floor. It can replace common for income-minded upside.")
            elif p.conversion_premium > 3:
                add(p.symbol, "income", 0, f"{p.symbol} conversion option far OTM ({p.conversion_premium*100:.0f}% premium)",
                    "It trades as a pure credit/yield instrument. The equity kicker is worth little.")
        if not p.cumulative and p.current_yield == p.current_yield:
            peers = [q for q in snap.prefs if q.issuer == p.issuer and q.cumulative and q.rate_type == "fixed"
                     and q.conversion_value != q.conversion_value]
            for q in peers:
                gap = p.current_yield - q.current_yield
                if gap < 0.015:
                    add(p.symbol, "credit", -1,
                        f"{p.symbol} (non-cumulative) yields only {gap*100:.1f}pp over {q.symbol}",
                        "Skipped dividends on a non-cumulative preferred are lost forever. That pickup is thin "
                        f"compensation; {q.symbol} is the better risk-adjusted holding.")
    for sen, jun, gap in A.seniority_inversions(snap.prefs):
        add(sen, "credit", 2, f"Seniority inversion: {sen} yields {gap*100:.2f}pp more than junior {jun}",
            f"{sen} ranks ahead of {jun} yet pays more. Swapping {jun} for {sen} picks up yield AND moves up the capital stack.")

    # Credit cushion
    for s, t in snap.treasury.items():
        if t.stress_flag:
            worst = min((r["btc_move"] for r in t.stress
                         if any(v == v and v < 1.0 for v in (r["btc_coverage"], r["pref_coverage_after_debt"]))),
                        default=None)
            add(s, "credit", -1, f"{s} preferreds under-covered if BTC falls {abs(worst)*100:.0f}%",
                f"At BTC −{abs(worst)*100:.0f}% (${t.btc_price*(1+worst):,.0f}), the issuer's BTC would no longer cover "
                "its debt plus preferreds 1:1 (or what's left after debt wouldn't cover the preferreds).")
        if t.btc_coverage == t.btc_coverage and t.btc_coverage < 3:
            add(s, "credit", -2 if t.btc_coverage < 2 else -1,
                f"{s} BTC covers senior claims only {t.btc_coverage:.1f}x",
                "Thin asset coverage for debt plus preferreds. A deep BTC drawdown puts dividend capacity at risk; size preferreds accordingly.")

    sig.sort(key=lambda x: (-abs(x.score), x.category, x.asset))
    return sig
