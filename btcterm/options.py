"""Options analytics: Black-Scholes, implied vol, greeks, chain summaries,
gamma exposure, max pain, term structure and premium-yield screening."""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy.optimize import brentq
from scipy.stats import norm

CONTRACT = 100  # shares per listed equity option; Deribit BTC options are 1 BTC


def year_frac(expiry: str, today: dt.date | None = None) -> float:
    today = today or dt.date.today()
    days = (dt.date.fromisoformat(expiry) - today).days
    # expiring today still has a few hours left
    return max(days, 0.25) / 365.0


def _d1d2(S, K, T, r, sigma, q=0.0):
    sq = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / sq
    return d1, d1 - sq


def bs_price(S, K, T, r, sigma, typ="call", q=0.0) -> float:
    if T <= 0 or sigma <= 0:
        intrinsic = max(S - K, 0) if typ == "call" else max(K - S, 0)
        return float(intrinsic)
    d1, d2 = _d1d2(S, K, T, r, sigma, q)
    if typ == "call":
        return S * math.exp(-q * T) * norm.cdf(d1) - K * math.exp(-r * T) * norm.cdf(d2)
    return K * math.exp(-r * T) * norm.cdf(-d2) - S * math.exp(-q * T) * norm.cdf(-d1)


def bs_greeks(S, K, T, r, sigma, typ="call", q=0.0) -> dict:
    """delta, gamma, theta (per calendar day), vega (per 1 vol point), prob ITM."""
    if T <= 0 or sigma <= 0 or not (S > 0 and K > 0):
        return dict(delta=float("nan"), gamma=float("nan"), theta=float("nan"), vega=float("nan"), p_itm=float("nan"))
    d1, d2 = _d1d2(S, K, T, r, sigma, q)
    pdf = norm.pdf(d1)
    gamma = math.exp(-q * T) * pdf / (S * sigma * math.sqrt(T))
    vega = S * math.exp(-q * T) * pdf * math.sqrt(T) / 100.0
    common = -S * math.exp(-q * T) * pdf * sigma / (2 * math.sqrt(T))
    if typ == "call":
        delta = math.exp(-q * T) * norm.cdf(d1)
        theta = common - r * K * math.exp(-r * T) * norm.cdf(d2) + q * S * math.exp(-q * T) * norm.cdf(d1)
        p_itm = norm.cdf(d2)
    else:
        delta = -math.exp(-q * T) * norm.cdf(-d1)
        theta = common + r * K * math.exp(-r * T) * norm.cdf(-d2) - q * S * math.exp(-q * T) * norm.cdf(-d1)
        p_itm = norm.cdf(-d2)
    return dict(delta=delta, gamma=gamma, theta=theta / 365.0, vega=vega, p_itm=p_itm)


def greeks_vec(S, K, T, r, sigma, is_call) -> dict:
    """Vectorized bs_greeks over numpy arrays (S may be scalar or array)."""
    S, K, sigma = np.asarray(S, float), np.asarray(K, float), np.asarray(sigma, float)
    is_call = np.asarray(is_call, bool)
    with np.errstate(all="ignore"):
        sq = sigma * np.sqrt(T)
        d1 = (np.log(S / K) + (r + 0.5 * sigma * sigma) * T) / sq
        d2 = d1 - sq
        pdf = norm.pdf(d1)
        gamma = pdf / (S * sq)
        vega = S * pdf * np.sqrt(T) / 100.0
        common = -S * pdf * sigma / (2 * np.sqrt(T))
        disc = K * np.exp(-r * T)
        delta = np.where(is_call, norm.cdf(d1), norm.cdf(d1) - 1)
        theta = np.where(is_call, common - r * disc * norm.cdf(d2), common + r * disc * norm.cdf(-d2)) / 365.0
        p_itm = np.where(is_call, norm.cdf(d2), norm.cdf(-d2))
    return dict(delta=delta, gamma=gamma, theta=theta, vega=vega, p_itm=p_itm)


def implied_vol(price, S, K, T, r, typ="call", q=0.0) -> float:
    if not (price > 0 and S > 0 and K > 0 and T > 0):
        return float("nan")
    intrinsic = max(S - K * math.exp(-r * T), 0) if typ == "call" else max(K * math.exp(-r * T) - S, 0)
    if price <= intrinsic + 1e-9:
        return float("nan")
    f = lambda v: bs_price(S, K, T, r, v, typ, q) - price  # noqa: E731
    try:
        return brentq(f, 1e-4, 10.0, maxiter=200)
    except (ValueError, RuntimeError):
        return float("nan")


def enrich_chain(chain: pd.DataFrame, spot: float, expiry: str, r: float, today: dt.date | None = None) -> pd.DataFrame:
    """Add mid, a cleaned IV, greeks, moneyness and OTM flag to a raw chain."""
    df = chain.copy()
    T = year_frac(expiry, today)
    df["dte"] = int(round(T * 365))
    bid, ask, last = df["bid"].fillna(0), df["ask"].fillna(0), df["last"].fillna(0)
    # Outside market hours Yahoo reports bid = ask = 0 and placeholder IVs. Fall back to the
    # last trade and recompute IV from it, and record which basis each row uses.
    quoted = (bid > 0) & (ask > 0)
    df["quoted"] = quoted
    df["mid"] = np.where(quoted, (bid + ask) / 2, np.where(last > 0, last, np.nan))
    ivs = []
    for row in df.itertuples():
        iv = row.iv if row.quoted and isinstance(row.iv, float) and 0.03 < row.iv < 5 else float("nan")
        if math.isnan(iv):
            iv = implied_vol(row.mid, spot, row.strike, T, r, row.type)
        ivs.append(iv)
    df["iv"] = ivs
    g = greeks_vec(spot, df["strike"].values, T, r, df["iv"].values, (df["type"] == "call").values)
    for col in ("delta", "gamma", "theta", "vega", "p_itm"):
        df[col] = g[col]
    df["moneyness"] = df["strike"] / spot - 1
    df["otm"] = np.where(df["type"] == "call", df["strike"] > spot, df["strike"] < spot)
    df["vol_oi"] = df["volume"] / df["open_interest"].replace(0, np.nan)
    return df


@dataclass
class ChainSummary:
    expiry: str
    dte: int
    spot: float
    atm_iv: float
    expected_move: float          # $ one-sigma move to expiry from the ATM straddle
    expected_move_pct: float
    put_call_oi: float
    put_call_volume: float
    max_pain: float
    skew_25d: float               # 25-delta put IV minus 25-delta call IV (vol points, decimal)
    call_wall: float              # strike with the most call OI
    put_wall: float
    net_gex: float                # $ dealer gamma per 1% move (dealers long calls / short puts convention)
    gamma_flip: float             # spot level where net GEX changes sign (NaN if none in range)
    total_oi: float
    total_volume: float
    quoted_share: float = 1.0     # share of contracts with a live bid and ask (low = market closed)


def _interp_at_delta(side: pd.DataFrame, target: float) -> float:
    s = side.dropna(subset=["delta", "iv"]).sort_values("delta")
    if len(s) < 2 or not (s["delta"].min() <= target <= s["delta"].max()):
        return float("nan")
    return float(np.interp(target, s["delta"], s["iv"]))


def max_pain(df: pd.DataFrame) -> float:
    strikes = np.sort(df["strike"].unique())
    if len(strikes) == 0:
        return float("nan")
    calls = df[df["type"] == "call"]
    puts = df[df["type"] == "put"]
    pain = []
    for s in strikes:
        c = ((s - calls["strike"]).clip(lower=0) * calls["open_interest"].fillna(0)).sum()
        p = ((puts["strike"] - s).clip(lower=0) * puts["open_interest"].fillna(0)).sum()
        pain.append(c + p)
    return float(strikes[int(np.argmin(pain))])


def gex_profile(df: pd.DataFrame, spot: float, expiry: str, r: float, mult: float = CONTRACT,
                today: dt.date | None = None, n: int = 41) -> pd.DataFrame:
    """Net dealer gamma ($ per 1% move) across a grid of hypothetical spots.

    Convention: customers are net long calls and net short puts, so dealers are
    long call gamma and short put gamma. It's a heuristic, not a measurement
    of actual dealer positioning."""
    T = year_frac(expiry, today)
    grid = np.linspace(spot * 0.7, spot * 1.3, n)
    d = df.dropna(subset=["iv"])
    sign = np.where(d["type"] == "call", 1.0, -1.0)
    out = []
    K, iv, oi = d["strike"].values, d["iv"].values, d["open_interest"].fillna(0).values
    calls = (d["type"] == "call").values
    for S in grid:
        gam = greeks_vec(S, K, T, r, iv, calls)["gamma"]
        out.append((S, float(np.nansum(sign * gam * oi * mult * S * S * 0.01))))
    return pd.DataFrame(out, columns=["spot", "gex"])


def summarize_chain(df: pd.DataFrame, spot: float, expiry: str, r: float, mult: float = CONTRACT,
                    today: dt.date | None = None) -> ChainSummary:
    calls = df[df["type"] == "call"]
    puts = df[df["type"] == "put"]
    T = year_frac(expiry, today)

    # ATM: strike closest to spot that has both legs
    both = sorted(set(calls["strike"]) & set(puts["strike"]), key=lambda k: abs(k - spot))
    atm_iv, straddle = float("nan"), float("nan")
    if both:
        k = both[0]
        c = calls[calls["strike"] == k].iloc[0]
        p = puts[puts["strike"] == k].iloc[0]
        atm_iv = float(np.nanmean([c["iv"], p["iv"]]))
        straddle = float(c["mid"] + p["mid"])
    if not straddle > 0 and atm_iv == atm_iv:
        straddle = spot * atm_iv * math.sqrt(T) * 0.8
    # straddle ~ 0.8 sigma-move; scale so the reported number is a 1-sigma move
    em = straddle / 0.7979 if straddle == straddle else float("nan")

    oi_c, oi_p = calls["open_interest"].sum(), puts["open_interest"].sum()
    v_c, v_p = calls["volume"].sum(), puts["volume"].sum()

    sign = np.where(df["type"] == "call", 1.0, -1.0)
    net_gex = float(np.nansum(sign * df["gamma"] * df["open_interest"].fillna(0) * mult * spot * spot * 0.01))
    prof = gex_profile(df, spot, expiry, r, mult, today, n=31)
    flip = float("nan")
    g = prof["gex"].values
    for i in range(1, len(g)):
        if np.sign(g[i - 1]) != np.sign(g[i]) and g[i - 1] != 0:
            s0, s1 = prof["spot"].iloc[i - 1], prof["spot"].iloc[i]
            flip = float(s0 + (s1 - s0) * (-g[i - 1]) / (g[i] - g[i - 1]))
            if abs(flip - spot) < abs(spot * 0.3):
                break

    def wall(side):
        if side.empty or side["open_interest"].fillna(0).sum() == 0:
            return float("nan")
        return float(side.loc[side["open_interest"].fillna(0).idxmax(), "strike"])

    return ChainSummary(
        expiry=expiry,
        dte=int(round(T * 365)),
        spot=spot,
        atm_iv=atm_iv,
        expected_move=em,
        expected_move_pct=em / spot if spot else float("nan"),
        put_call_oi=float(oi_p / oi_c) if oi_c else float("nan"),
        put_call_volume=float(v_p / v_c) if v_c else float("nan"),
        max_pain=max_pain(df),
        skew_25d=_interp_at_delta(puts, -0.25) - _interp_at_delta(calls, 0.25),
        call_wall=wall(calls),
        put_wall=wall(puts),
        net_gex=net_gex,
        gamma_flip=flip,
        total_oi=float(oi_c + oi_p),
        total_volume=float(v_c + v_p),
        quoted_share=float(df["quoted"].mean()) if "quoted" in df and len(df) else 1.0,
    )


def term_structure(provider, sym: str, r: float, max_expiries: int = 10, today=None) -> pd.DataFrame:
    """ATM IV, expected move and skew for each expiry."""
    spot = provider.option_spot(sym)
    rows = []
    for exp in provider.expirations(sym)[:max_expiries]:
        try:
            df = enrich_chain(provider.chain(sym, exp), spot, exp, r, today)
            if df.empty:
                continue
            s = summarize_chain(df, spot, exp, r, multiplier(sym, provider), today)
            rows.append(dict(expiry=exp, dte=s.dte, atm_iv=s.atm_iv, expected_move_pct=s.expected_move_pct,
                             skew_25d=s.skew_25d, put_call_oi=s.put_call_oi, max_pain=s.max_pain))
        except Exception:
            continue
    return pd.DataFrame(rows)


def multiplier(sym: str, provider) -> float:
    """Units per contract: Deribit BTC options (and the demo's BTC chain) are 1 BTC."""
    if sym == "BTC" and (provider.name == "demo" or getattr(provider, "btc_options_source", "") == "deribit"):
        return 1.0
    return CONTRACT


def premium_screen(df: pd.DataFrame, spot: float, min_delta=0.10, max_delta=0.35, min_oi=10,
                   min_dte: int = 5) -> pd.DataFrame:
    """Cash-secured puts and covered calls ranked by annualized premium yield.

    Put yield = premium / strike (cash secured); call yield = premium / spot."""
    # premium you'd collect: the bid when the market is quoting, else the last trade (flagged)
    df = df.copy()
    df["premium"] = np.where(df["bid"] > 0, df["bid"], df["last"])
    df["price_basis"] = np.where(df["bid"] > 0, "bid", "last trade")
    d = df[df["otm"] & (df["delta"].abs().between(min_delta, max_delta)) & (df["premium"] > 0)]
    # very short-dated options annualize to absurd yields; skip them by default
    d = d[(d["open_interest"].fillna(0) >= min_oi) & (d["dte"] >= min_dte)].copy()
    if d.empty:
        return d
    prem = d["premium"]
    base = np.where(d["type"] == "put", d["strike"], spot)
    d["strategy"] = np.where(d["type"] == "put", "cash-secured put", "covered call")
    d["period_yield"] = prem / base
    d["ann_yield"] = d["period_yield"] * 365 / d["dte"].clip(lower=1)
    d["breakeven"] = np.where(d["type"] == "put", d["strike"] - prem, spot - prem)
    d["p_profit"] = 1 - d["p_itm"]
    d["cushion"] = np.where(d["type"] == "put", 1 - d["breakeven"] / spot, d["strike"] / spot - 1)
    return d.sort_values("ann_yield", ascending=False)


def unusual_activity(df: pd.DataFrame, min_ratio=1.5, min_volume=100, mult: float = CONTRACT) -> pd.DataFrame:
    """Strikes where today's volume is large relative to open interest (new positioning)."""
    # deep-ITM prints are mostly stock-replacement or exercise flow, not directional bets
    d = df[(df["volume"] >= min_volume) & (df["vol_oi"] >= min_ratio) & (df["delta"].abs() <= 0.85)].copy()
    d["notional"] = d["mid"] * d["volume"] * mult
    return d.sort_values("notional", ascending=False)
