"""Portfolio valuation, greeks, BTC-equivalent exposure, income and scenarios.

Portfolio file (YAML):

    cash: 25000
    positions:
      - {symbol: MSTR, qty: 200, cost: 310}
      - {symbol: BTC,  qty: 0.75, cost: 62000}
      - {symbol: STRC, qty: 300, cost: 97.5}
      - {symbol: MSTR, type: call, strike: 250, expiry: 2027-01-15, qty: -2, cost: 14.2}
    targets:                       # optional: desired weights, for drift checks
      MSTR: 0.35
      BTC: null                    # null or missing = no target: never rebalanced
      income: 0.25                 # all preferreds together
      ASST: {value: 0, explicit_zero: true}   # a real 0% target (sell it all)
    limits:                        # all optional; missing/null = no limit
      max_single_name: 0.40
      max_btc_beta_exposure: 1.25  # BTC-equivalent exposure as a multiple of NAV
      min_cash_pct: 0.05           # cash reserve as a share of NAV

Every target and limit is optional. A plain 0 is read as "not set" (older
versions stored blanks as 0); a deliberate zero needs `explicit_zero: true`.
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from . import analytics as A
from . import options as O
from .config import Config
from .engine import Snapshot

NAN = float("nan")


@dataclass
class Holding:
    label: str
    symbol: str             # underlying symbol
    kind: str               # crypto | treasury_equity | preferred | option | equity
    qty: float
    cost: float
    price: float
    value: float
    pnl: float
    pnl_pct: float
    delta_shares: float     # share/coin-equivalent delta
    delta_usd: float
    btc_beta: float
    btc_equiv_usd: float    # delta_usd x beta to BTC
    gamma_usd: float        # $ delta change per 1% move in the underlying
    theta_usd: float        # per day
    vega_usd: float         # per vol point
    annual_income: float
    opt: dict | None = None
    opt_par: float = 0.0
    day_pnl: float = 0.0
    name: str = ""
    source: str = "manual"   # manual | era (imported from a brokerage connected in Era)


@dataclass
class PortfolioReport:
    holdings: list[Holding]
    cash: float
    nav: float
    btc_equiv_usd: float
    btc_equiv_coins: float
    annual_income: float
    totals: dict
    weights: pd.DataFrame
    alerts: list[str] = field(default_factory=list)
    guidance: list[str] = field(default_factory=list)


TARGET_SLEEVES = ("MSTR", "BTC", "ASST", "income")
LIMIT_KEYS = ("max_single_name", "max_btc_beta_exposure", "min_cash_pct")


def _setting(v) -> float | None:
    """One target/limit value -> float, or None when not set.

    None, "", NaN and a bare 0 all mean "not set" (older versions saved blanks as 0).
    A deliberate zero is {"value": 0, "explicit_zero": true}."""
    if isinstance(v, dict):
        val = _setting_num(v.get("value"))
        if val == 0.0 and not v.get("explicit_zero"):
            return None
        return val
    val = _setting_num(v)
    return None if val == 0.0 else val


def _setting_num(v) -> float | None:
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f < 0:
        return None
    return f


EXPLICIT_ZERO = {"value": 0.0, "explicit_zero": True}


def _canonical(v):
    """float, None, or the explicit-zero marker (kept as a marker so normalizing twice is harmless)."""
    f = _setting(v)
    return dict(EXPLICIT_ZERO) if f == 0.0 else f


def normalize_allocation(pf: dict | None) -> dict:
    """Return a copy of the portfolio with `targets` and `limits` in canonical form:
    {key: float | None | {"value": 0.0, "explicit_zero": True}}.

    Idempotent; every consumer calls it, so legacy files (blanks saved as 0)
    load as "not set" with no separate migration step."""
    pf = dict(pf or {})
    for key in ("targets", "limits"):
        raw = pf.get(key) or {}
        pf[key] = {str(k): _canonical(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    return pf


def set_targets(pf: dict) -> dict[str, float]:
    """Only the targets that are actually set, as floats (explicit zeros included as 0.0)."""
    vals = {k: _setting(v) for k, v in normalize_allocation(pf)["targets"].items()}
    return {k: v for k, v in vals.items() if v is not None}


def get_limit(pf: dict, key: str) -> float | None:
    return _setting(normalize_allocation(pf)["limits"].get(key))


def serialize_allocation(values: dict, explicit_zero: set[str] | None = None) -> dict:
    """For saving: floats as-is, blanks as null, a confirmed zero as {value: 0, explicit_zero: true}."""
    explicit_zero = explicit_zero or set()
    out = {}
    for k, v in values.items():
        if k in explicit_zero and _setting_num(v) == 0.0:
            out[str(k)] = dict(EXPLICIT_ZERO)
        else:
            out[str(k)] = _canonical(v)
    return out


def load_portfolio(path: str | Path) -> dict:
    from .config import read_text
    return normalize_allocation(yaml.safe_load(read_text(path)) or {})


def _beta(snap: Snapshot, sym: str) -> float:
    if sym == "BTC":
        return 1.0
    t = snap.tech.get(sym)
    return t.beta_btc if t and t.beta_btc == t.beta_btc else 1.0


def _ensure_quote(snap: Snapshot, sym: str, provider) -> dict:
    """Quotes for tickers outside the watchlist (any symbol your feed knows) are
    fetched on demand, along with a beta to BTC for the scenario analysis."""
    q = snap.quotes.get(sym)
    if q and "error" not in q:
        return q
    if provider is None:
        return q or {}
    try:
        q = provider.quote(sym)
    except Exception as e:
        q = {"error": str(e)}
    snap.quotes[sym] = q
    if "error" not in q and sym not in snap.tech and "BTC" in snap.history:
        try:
            h = provider.history(sym)
            if len(h) > 25:
                snap.tech[sym] = A.tech_snapshot(sym, h, snap.history["BTC"])
        except Exception:
            pass
    return q


def value_portfolio(pf: dict, snap: Snapshot, cfg: Config, provider=None, today: dt.date | None = None) -> PortfolioReport:
    pf = normalize_allocation(pf)
    today = today or dt.date.today()
    r = cfg.risk_free
    holdings: list[Holding] = []
    alerts: list[str] = []
    era_syms = {str(p["symbol"]).upper() for p in pf.get("positions", []) if p.get("source") == "era" and "type" not in p}
    for pos in pf.get("positions", []):
        sym = str(pos["symbol"]).upper()
        if pos.get("source") != "era" and "type" not in pos and sym in era_syms:
            alerts.append(f"{sym} is entered by hand and also comes from your brokerage via Era. "
                          "Remove the manual line to avoid counting it twice.")
        qty = float(pos["qty"])
        cost = A._num(pos.get("cost", NAN))
        q = _ensure_quote(snap, sym, provider)
        spot = A._num(q.get("price"))
        prev = A._num(q.get("prev_close"))
        if spot != spot:
            alerts.append(f"No market price for {sym}"
                          + (f" ({q['error']})" if q.get("error") else "")
                          + ". It's left out of the totals. Check the ticker.")
            continue
        inst = cfg.instruments.get(sym, {})
        beta = _beta(snap, sym)
        if "type" in pos:  # option
            typ = str(pos["type"]).lower()
            K = float(pos["strike"])
            exp = str(pos["expiry"])
            mult = float(pos.get("multiplier", 1 if sym == "BTC" else O.CONTRACT))
            T = O.year_frac(exp, today)
            iv = float(pos.get("iv", NAN))
            px = NAN
            if provider is not None:
                try:
                    ch = provider.chain(sym, exp)
                    row = ch[(ch["type"] == typ) & (np.isclose(ch["strike"], K))]
                    if not row.empty:
                        b, a = row["bid"].iloc[0], row["ask"].iloc[0]
                        px = (b + a) / 2 if b > 0 and a > 0 else row["last"].iloc[0]
                        civ = row["iv"].iloc[0]
                        if not iv == iv and civ == civ and 0.01 < civ < 8:
                            iv = float(civ)
                except Exception:
                    pass
            if iv != iv and px == px:
                iv = O.implied_vol(px, spot, K, T, r, typ)
            if iv != iv:
                t = snap.tech.get(sym)
                iv = t.rv60 if t and t.rv60 == t.rv60 else 0.6
            if px != px:
                px = O.bs_price(spot, K, T, r, iv, typ)
            g = O.bs_greeks(spot, K, T, r, iv, typ)
            dsh = g["delta"] * qty * mult
            value = px * qty * mult
            label = f"{sym} {exp} {K:g}{typ[0].upper()}"
            day = dsh * (spot - prev) if prev == prev else 0.0
            h = Holding(label, sym, "option", qty, cost, px, value,
                        (px - cost) * qty * mult if cost == cost else NAN,
                        (px / cost - 1) * np.sign(qty) if cost == cost and cost else NAN,
                        dsh, dsh * spot, beta, dsh * spot * beta,
                        g["gamma"] * qty * mult * spot * spot * 0.01 * 1.0,
                        g["theta"] * qty * mult, g["vega"] * qty * mult, 0.0,
                        opt=dict(type=typ, strike=K, expiry=exp, T=T, iv=iv, mult=mult, spot=spot),
                        day_pnl=day, name=str(q.get("name", sym)))
            dte = (dt.date.fromisoformat(exp) - today).days
            itm = (spot > K) if typ == "call" else (spot < K)
            if qty < 0 and itm and dte <= 7:
                alerts.append(f"Short {label} is ITM with {dte}d left: assignment risk. Roll or close.")
            elif qty < 0 and abs(g["delta"]) > 0.6:
                alerts.append(f"Short {label} delta {g['delta']:+.2f}: deep ITM, consider rolling up/out.")
            if qty > 0 and dte <= 10 and not itm:
                alerts.append(f"Long {label} is OTM with {dte}d left: theta decay accelerating.")
            h.source = pos.get("source", "manual")
            holdings.append(h)
            continue

        kind = inst.get("kind", "equity")
        income = qty * A._num(inst.get("par", 0)) * A._num(inst.get("rate", 0)) if kind == "preferred" else 0.0
        value = spot * qty
        holdings.append(Holding(sym, sym, kind, qty, cost, spot, value,
                                (spot - cost) * qty if cost == cost else NAN,
                                spot / cost - 1 if cost == cost and cost else NAN,
                                qty, value, beta, value * beta, 0.0, 0.0, 0.0, income,
                                opt_par=A._num(inst.get("par", 0)) if kind == "preferred" else 0.0,
                                day_pnl=(spot - prev) * qty if prev == prev else 0.0,
                                name=str(q.get("name", sym)), source=pos.get("source", "manual")))

    cash = float(pf.get("cash", 0.0))
    nav = cash + sum(h.value for h in holdings)
    btc_px = A._num(snap.quotes.get("BTC", {}).get("price"))
    btc_eq = sum(h.btc_equiv_usd for h in holdings)
    income = sum(h.annual_income for h in holdings)
    totals = dict(
        delta_usd=sum(h.delta_usd for h in holdings),
        gamma_usd=sum(h.gamma_usd for h in holdings),
        theta_usd=sum(h.theta_usd for h in holdings),
        vega_usd=sum(h.vega_usd for h in holdings),
        pnl=float(np.nansum([h.pnl for h in holdings])),
        day_pnl=float(np.nansum([h.day_pnl for h in holdings])),
        cost=float(np.nansum([h.cost * h.qty * (h.opt["mult"] if h.opt else 1) for h in holdings if h.cost == h.cost])),
    )

    # exposure by bucket: options roll into their underlying on a delta basis
    buckets: dict[str, float] = {}
    for h in holdings:
        key = "income" if h.kind == "preferred" else h.symbol
        buckets[key] = buckets.get(key, 0.0) + (h.delta_usd if h.kind == "option" else h.value)
    buckets["cash"] = cash
    w = pd.DataFrame({"exposure": pd.Series(buckets)})
    w["weight"] = w["exposure"] / nav if nav else NAN
    # a sleeve with no target (null) gets NaN target and drift, shown as "—" and never rebalanced
    targets = set_targets(pf)
    w["target"] = pd.Series(targets, dtype=float).reindex(w.index)
    w["drift"] = w["weight"] - w["target"]

    rep = PortfolioReport(holdings, cash, nav, btc_eq, btc_eq / btc_px if btc_px else NAN, income, totals, w, alerts)
    rep.guidance = guidance(rep, pf, snap)
    return rep


def guidance(rep: PortfolioReport, pf: dict, snap: Snapshot) -> list[str]:
    g: list[str] = []
    pf = normalize_allocation(pf)
    max_single = get_limit(pf, "max_single_name")     # None = no concentration limit
    max_beta = get_limit(pf, "max_btc_beta_exposure")  # None = no beta limit
    nav = rep.nav or NAN
    for name, row in rep.weights.iterrows():
        if name in ("cash", "income"):
            continue
        if max_single is not None and row["weight"] > max_single:
            g.append(f"Concentration: {name} is {row['weight']*100:.0f}% of NAV (limit {max_single*100:.0f}%).")
        if row["drift"] == row["drift"] and abs(row["drift"]) > 0.05:  # NaN drift (no target) is skipped
            g.append(f"Rebalance: {name} is {row['drift']*100:+.0f}pp vs target.")
    if "income" in rep.weights.index:
        row = rep.weights.loc["income"]
        if row["drift"] == row["drift"] and abs(row["drift"]) > 0.05:
            g.append(f"Rebalance: preferred income sleeve is {row['drift']*100:+.0f}pp vs target.")
    lev = rep.btc_equiv_usd / nav
    if lev == lev:
        if max_beta is not None and lev > max_beta:
            g.append(f"BTC-beta exposure is {lev:.2f}x NAV (limit {max_beta:.2f}x). A 30% BTC drop is roughly a "
                     f"{lev*30:.0f}% portfolio drawdown. Consider trimming high-beta equity, overwriting calls or adding puts.")
        else:
            g.append(f"BTC-beta exposure {lev:.2f}x NAV (≈{rep.btc_equiv_coins:.3f} BTC equivalent).")
    if rep.annual_income:
        g.append(f"Projected preferred income ${rep.annual_income:,.0f}/yr ({rep.annual_income/nav*100:.1f}% of NAV).")
    # Cross-reference held assets with scanner signals
    held = {h.symbol for h in rep.holdings}
    for s in snap.signals:
        if s.asset in held and abs(s.score) >= 1 and s.category in ("valuation", "income", "credit", "volatility"):
            g.append(f"[{s.asset}] {s.headline}")
    if rep.totals["theta_usd"] > 0:
        g.append(f"Net short premium: collecting ${rep.totals['theta_usd']:,.0f}/day theta; "
                 f"vega {rep.totals['vega_usd']:+,.0f} per vol pt.")
    return g


def scenario_grid(rep: PortfolioReport, btc_moves=(-0.5, -0.3, -0.2, -0.1, 0, 0.1, 0.2, 0.3, 0.5),
                  iv_shift: float = 0.0, days: int = 0, r: float = 0.04) -> pd.DataFrame:
    """Portfolio P&L for BTC moves. Each holding moves by beta x BTC move
    (capped at -95%); options are repriced with Black-Scholes."""
    rows = []
    for m in btc_moves:
        pnl_by = {}
        total = 0.0
        for h in rep.holdings:
            und_move = max(h.btc_beta * m, -0.95)
            if h.kind == "option" and h.opt:
                o = h.opt
                S = o["spot"] * (1 + und_move)
                T = max(o["T"] - days / 365.0, 0.0)
                new = O.bs_price(S, o["strike"], T, r, max(o["iv"] + iv_shift, 0.01), o["type"])
                d = (new - h.price) * h.qty * o["mult"]
            elif h.kind == "preferred":
                # perpetual preferreds rarely trade far above par: cap the upside at 110% of par
                cap = h.opt_par * 1.10 if h.opt_par else float("inf")
                d = (min(h.price * (1 + und_move), max(cap, h.price)) - h.price) * h.qty
            else:
                d = h.value * und_move
            pnl_by[h.label] = pnl_by.get(h.label, 0.0) + d
            total += d
        rows.append({"btc_move": m, "pnl": total, "pnl_pct": total / rep.nav if rep.nav else NAN, **pnl_by})
    return pd.DataFrame(rows)


EXAMPLE = """\
# Example portfolio: copy to portfolio.yaml and edit.
cash: 25000
positions:
  - {symbol: MSTR, qty: 200, cost: 310}
  - {symbol: BTC,  qty: 0.5, cost: 62000}
  - {symbol: STRC, qty: 300, cost: 97.5}
  - {symbol: STRF, qty: 100, cost: 101}
  - {symbol: STRK, qty: 100, cost: 85}
  - {symbol: SATA, qty: 150, cost: 99}
  # options: type call|put, expiry YYYY-MM-DD, qty negative = short
  - {symbol: MSTR, type: call, strike: 250, expiry: "2027-01-15", qty: -2, cost: 9.5}
targets:
  MSTR: 0.30
  BTC: 0.30
  income: 0.30
limits:
  max_single_name: 0.40
  max_btc_beta_exposure: 1.25
"""
