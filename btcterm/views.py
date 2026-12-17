"""Rich renderables shared by the CLI and the TUI."""
from __future__ import annotations

import math

import pandas as pd
from rich import box
from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .engine import OptionView, Snapshot

NAN = float("nan")


def _ok(x) -> bool:
    try:
        return x is not None and math.isfinite(float(x))
    except (TypeError, ValueError):
        return False


def money(x, d=2) -> str:
    if not _ok(x):
        return "—"
    a = abs(x)
    sign = "-" if x < 0 and round(a, d) > 0 else ""
    if a >= 1e12:
        return f"{sign}${a/1e12:,.2f}T"
    if a >= 1e9:
        return f"{sign}${a/1e9:,.2f}B"
    if a >= 1e6:
        return f"{sign}${a/1e6:,.2f}M"
    return f"{sign}${a:,.{d}f}"


def num(x, d=2) -> str:
    return f"{x:,.{d}f}" if _ok(x) else "—"


def pct(x, d=1, sign=True) -> Text:
    if not _ok(x):
        return Text("—", style="dim")
    s = f"{x*100:+.{d}f}%" if sign else f"{x*100:.{d}f}%"
    return Text(s, style="green" if x > 0 else "red" if x < 0 else "")


def plain_pct(x, d=1) -> str:
    return f"{x*100:.{d}f}%" if _ok(x) else "—"


def price(x) -> str:
    if not _ok(x):
        return "—"
    return f"{x:,.0f}" if x >= 10000 else f"{x:,.2f}" if x >= 1 else f"{x:,.4f}"


def _t(title: str, **kw) -> Table:
    return Table(title=title, title_justify="left", title_style="bold cyan", box=box.SIMPLE_HEAVY,
                 header_style="bold", pad_edge=False, expand=False, **kw)


# ---------------------------------------------------------------------------

def quotes_table(snap: Snapshot, cfg) -> Table:
    t = _t("Market")
    for c in ("Sym", "Last", "Day", "1W", "1M", "3M", "RV20", "β BTC", "ρ BTC", "vs 200d", "RSI", "Off high"):
        t.add_column(c, justify="right" if c != "Sym" else "left")
    for sym in cfg.instruments:
        q = snap.quotes.get(sym, {})
        if "error" in q:
            t.add_row(sym, Text("error", style="red"), *[""] * 10)
            continue
        tk = snap.tech.get(sym)
        vs200 = tk.price / tk.sma200 - 1 if tk and _ok(tk.sma200) else NAN
        t.add_row(
            Text(sym, style="bold"),
            price(q.get("price")),
            pct(q.get("change_pct"), 2),
            pct(tk.ret_1w if tk else NAN),
            pct(tk.ret_1m if tk else NAN),
            pct(tk.ret_3m if tk else NAN),
            plain_pct(tk.rv20 if tk else NAN, 0),
            num(tk.beta_btc if tk else NAN),
            num(tk.corr_btc if tk else NAN),
            pct(vs200),
            num(tk.rsi14 if tk else NAN, 0),
            pct(tk.drawdown if tk else NAN, 0),
        )
    return t


def treasury_table(snap: Snapshot) -> Table:
    t = _t("BTC treasury valuation")
    for c in ("Co", "Price", "Mkt cap", "BTC held", "BTC NAV", "mNAV", "EV mNAV", "Sats/sh",
              "BTC @ mNAV 1", "Unrl P&L", "Cover", "As of"):
        t.add_column(c, justify="right" if c != "Co" else "left")
    for s, m in snap.treasury.items():
        mn = Text(num(m.mnav), style="green" if m.mnav < 1 else "yellow" if m.mnav < 1.75 else "red") if _ok(m.mnav) else "—"
        t.add_row(Text(s, style="bold"), price(m.price), money(m.market_cap), f"{m.btc_holdings:,.0f}",
                  money(m.btc_nav), mn, num(m.ev_mnav), num(m.sats_per_share, 0), price(m.implied_btc_price),
                  money(m.unrealized_pnl), (num(m.btc_coverage, 1) + "x") if _ok(m.btc_coverage) else "—", m.as_of)
    return t


def prefs_table(snap: Snapshot) -> Table:
    t = _t("Perpetual preferreds (sorted by issuer, then seniority)")
    for c in ("Sym", "Issuer", "Rank", "Price", "vs par", "Rate", "Type", "Cum", "Div/yr",
              "Curr yld", "Eff yld", "Spread", "TR→par 1y", "Conv prem"):
        t.add_column(c, justify="left" if c in ("Sym", "Issuer", "Type") else "right")
    for p in snap.prefs:
        t.add_row(
            Text(p.symbol + (" ⚠" if p.warnings else ""), style="bold"),
            p.issuer, str(p.seniority), price(p.price), pct(p.discount_to_par), plain_pct(p.rate, 2),
            p.rate_type, "Y" if p.cumulative else Text("N", style="yellow"), f"${p.annual_dividend:.2f}",
            Text(plain_pct(p.current_yield, 2), style="bold"), plain_pct(p.effective_yield, 2),
            f"{p.spread_bps:,.0f}bp" if _ok(p.spread_bps) else "—", pct(p.total_return_to_par_1y),
            plain_pct(p.conversion_premium, 0) if _ok(p.conversion_premium) else "",
        )
    return t


def vol_table(snap: Snapshot) -> Table:
    t = _t("Volatility & positioning (~30 DTE)")
    for c in ("Und", "Expiry", "DTE", "ATM IV", "RV20", "IV−RV", "Exp move", "25Δ skew", "P/C OI",
              "P/C vol", "Max pain", "Put wall", "Call wall", "Net GEX/1%", "γ flip"):
        t.add_column(c, justify="left" if c in ("Und", "Expiry") else "right")
    for s, v in snap.vol.items():
        m = v.summary
        tk = snap.tech.get(s)
        rv = tk.rv20 if tk else NAN
        vrp = m.atm_iv - rv if _ok(m.atm_iv) and _ok(rv) else NAN
        t.add_row(Text(s, style="bold"), m.expiry, str(m.dte), plain_pct(m.atm_iv, 0), plain_pct(rv, 0),
                  pct(vrp, 0), f"±{price(m.expected_move)} ({plain_pct(m.expected_move_pct, 1)})",
                  pct(m.skew_25d, 1), num(m.put_call_oi), num(m.put_call_volume), price(m.max_pain),
                  price(m.put_wall), price(m.call_wall), money(m.net_gex, 0), price(m.gamma_flip))
    return t


SCORE_STYLE = {2: "bold green", 1: "green", 0: "white", -1: "yellow", -2: "bold red"}


def signals_table(snap: Snapshot, limit: int | None = None, detail: bool = True) -> Table:
    t = _t("Opportunity scanner", show_lines=detail)
    t.add_column("Score", justify="right")
    t.add_column("Asset")
    t.add_column("Type")
    t.add_column("Signal" + (" / rationale" if detail else ""), ratio=1)
    for s in snap.signals[:limit]:
        body = Text(s.headline, style="bold")
        if detail:
            body.append("\n" + s.detail, style="dim")
        t.add_row(Text(f"{s.score:+d}", style=SCORE_STYLE.get(s.score, "")), s.asset, s.category, body)
    return t


def status_lines(snap: Snapshot, provider_name: str) -> Text:
    t = Text()
    t.append(f"{snap.asof:%Y-%m-%d %H:%M:%S}  source: {provider_name}", style="dim")
    for sym, asof, age in snap.stale:
        t.append(f"\n⚠ config for {sym} is {age}d old (as_of {asof}). Update holdings/rates in config.yaml", style="yellow")
    for e in snap.errors[:8]:
        t.append(f"\n✗ {e}", style="red")
    for p in snap.prefs:
        for w in p.warnings:
            t.append(f"\n⚠ {p.symbol}: {w}", style="yellow")
    return t


def dashboard(snap: Snapshot, cfg, provider_name: str) -> Group:
    return Group(status_lines(snap, provider_name), quotes_table(snap, cfg), treasury_table(snap),
                 prefs_table(snap), vol_table(snap), signals_table(snap, limit=12, detail=False))


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------

def chain_table(v: OptionView, width_pct: float = 0.30, max_rows: int = 40) -> Table:
    """Calls | strike | puts, straddle layout, limited to strikes near spot."""
    df = v.chain
    lo, hi = v.spot * (1 - width_pct), v.spot * (1 + width_pct)
    strikes = sorted(k for k in df["strike"].unique() if lo <= k <= hi)
    if len(strikes) > max_rows:
        strikes.sort(key=lambda k: abs(k - v.spot))
        strikes = sorted(strikes[:max_rows])
    c = df[df["type"] == "call"].set_index("strike")
    p = df[df["type"] == "put"].set_index("strike")
    s = v.summary
    t = _t(f"{v.symbol} {v.expiry} ({s.dte}d)  spot {price(v.spot)}  ATM IV {plain_pct(s.atm_iv,0)}  "
           f"±{price(s.expected_move)} 1σ  max pain {price(s.max_pain)}")
    cols = ["OI", "Vol", "IV", "Δ", "Bid", "Ask", "Strike", "Bid", "Ask", "Δ", "IV", "Vol", "OI"]
    for i, col in enumerate(cols):
        t.add_column(col, justify="center" if col == "Strike" else "right",
                     style="green" if i < 6 else "red" if i > 6 else "bold")

    def g(frame, k, col):
        try:
            return frame.at[k, col]
        except KeyError:
            return NAN

    for k in strikes:
        atm = abs(k - v.spot) == min(abs(x - v.spot) for x in strikes)
        flag = Text(price(k), style="bold reverse" if atm else "bold")
        if k == s.max_pain:
            flag.append(" mp", style="magenta")
        t.add_row(
            num(g(c, k, "open_interest"), 0), num(g(c, k, "volume"), 0), plain_pct(g(c, k, "iv"), 0),
            num(g(c, k, "delta")), price(g(c, k, "bid")), price(g(c, k, "ask")), flag,
            price(g(p, k, "bid")), price(g(p, k, "ask")), num(g(p, k, "delta")), plain_pct(g(p, k, "iv"), 0),
            num(g(p, k, "volume"), 0), num(g(p, k, "open_interest"), 0),
        )
    return t


def term_table(ts: pd.DataFrame, sym: str) -> Table:
    t = _t(f"{sym} term structure")
    for c in ("Expiry", "DTE", "ATM IV", "1σ move", "25Δ skew", "P/C OI", "Max pain"):
        t.add_column(c, justify="right" if c != "Expiry" else "left")
    for r in ts.itertuples():
        t.add_row(r.expiry, str(r.dte), plain_pct(r.atm_iv, 0), plain_pct(r.expected_move_pct, 1),
                  pct(r.skew_25d, 1), num(r.put_call_oi), price(r.max_pain))
    return t


def screen_table(d: pd.DataFrame, sym: str, n: int = 20) -> Table:
    t = _t(f"{sym} premium screener: sell-side, filled at bid")
    for c in ("Strategy", "Expiry", "DTE", "Strike", "Δ", "IV", "Bid", "Yield", "Ann. yield",
              "Breakeven", "Cushion", "P(profit)", "OI"):
        t.add_column(c, justify="left" if c in ("Strategy", "Expiry") else "right")
    for r in d.head(n).itertuples():
        t.add_row(r.strategy, r.expiry, str(r.dte), price(r.strike), num(r.delta), plain_pct(r.iv, 0),
                  price(r.premium), plain_pct(r.period_yield, 2), Text(plain_pct(r.ann_yield, 1), style="bold green"),
                  price(r.breakeven), plain_pct(r.cushion, 1), plain_pct(r.p_profit, 0), num(r.open_interest, 0))
    return t


def unusual_table(d: pd.DataFrame, sym: str, n: int = 15) -> Table:
    t = _t(f"{sym} unusual activity (volume ≫ open interest)")
    for c in ("Expiry", "Type", "Strike", "Vol", "OI", "Vol/OI", "Mid", "IV", "Δ", "Notional"):
        t.add_column(c, justify="left" if c in ("Expiry", "Type") else "right")
    for r in d.head(n).itertuples():
        t.add_row(r.expiry, Text(r.type, style="green" if r.type == "call" else "red"), price(r.strike),
                  num(r.volume, 0), num(r.open_interest, 0), num(r.vol_oi, 1), price(r.mid), plain_pct(r.iv, 0),
                  num(r.delta), money(r.notional, 0))
    return t


# ---------------------------------------------------------------------------
# Portfolio
# ---------------------------------------------------------------------------

def portfolio_view(rep, grid: pd.DataFrame | None = None) -> Group:
    h = _t(f"Portfolio  NAV {money(rep.nav)}  ·  P&L {money(rep.totals['pnl'])}  ·  "
           f"BTC-equiv {money(rep.btc_equiv_usd)} ({num(rep.btc_equiv_coins, 3)} BTC)  ·  income {money(rep.annual_income, 0)}/yr")
    for c in ("Position", "Qty", "Cost", "Mark", "Value", "P&L", "P&L %", "Δ $", "β", "BTC-eq $",
              "Γ $/1%", "Θ $/d", "Vega $"):
        h.add_column(c, justify="left" if c == "Position" else "right")
    for x in rep.holdings:
        h.add_row(Text(x.label, style="bold"), num(x.qty, 4 if abs(x.qty) < 10 else 0), price(x.cost), price(x.price),
                  money(x.value), money(x.pnl), pct(x.pnl_pct), money(x.delta_usd, 0), num(x.btc_beta),
                  money(x.btc_equiv_usd, 0), money(x.gamma_usd, 0) if x.gamma_usd else "",
                  money(x.theta_usd, 0) if x.theta_usd else "", money(x.vega_usd, 0) if x.vega_usd else "")
    h.add_row(Text("Cash", style="dim"), "", "", "", money(rep.cash), *[""] * 8)
    tt = rep.totals
    h.add_row(Text("Total", style="bold"), "", "", "", money(rep.nav), money(tt["pnl"]), "", money(tt["delta_usd"], 0),
              "", money(rep.btc_equiv_usd, 0), money(tt["gamma_usd"], 0), money(tt["theta_usd"], 0),
              money(tt["vega_usd"], 0))

    w = _t("Allocation (options counted at delta)")
    for c in ("Bucket", "Exposure", "Weight", "Target", "Drift"):
        w.add_column(c, justify="left" if c == "Bucket" else "right")
    for name, r in rep.weights.iterrows():
        w.add_row(str(name), money(r["exposure"]), plain_pct(r["weight"]), plain_pct(r["target"]), pct(r["drift"]))

    parts = [h, w]
    if rep.alerts:
        parts.append(Panel(Text("\n".join("• " + a for a in rep.alerts), style="yellow"), title="Alerts",
                           title_align="left", border_style="red"))
    if rep.guidance:
        parts.append(Panel(Text("\n".join("• " + g for g in rep.guidance)), title="Positioning notes",
                           title_align="left", border_style="cyan"))
    if grid is not None:
        parts.append(scenario_table(grid))
    return Group(*parts)


def scenario_table(grid: pd.DataFrame) -> Table:
    t = _t("Scenario: BTC move (equities move by their β to BTC, options repriced)")
    t.add_column("Position")
    for m in grid["btc_move"]:
        t.add_column(f"{m*100:+.0f}%", justify="right")
    pos_cols = [c for c in grid.columns if c not in ("btc_move", "pnl", "pnl_pct")]
    for c in pos_cols:
        t.add_row(c, *[money(x, 0) for x in grid[c]])
    t.add_row(Text("Total P&L", style="bold"), *[Text(money(x, 0), style="green" if x >= 0 else "red") for x in grid["pnl"]])
    t.add_row(Text("% of NAV", style="bold"), *[pct(x, 1) for x in grid["pnl_pct"]])
    return t


DISCLAIMER = Text("Analytics only, not investment advice. Verify holdings, rates and terms against the issuers' filings.",
                  style="dim italic")
