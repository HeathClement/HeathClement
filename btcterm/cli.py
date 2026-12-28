"""Command-line entry point: ``btcterm <command>``; run with no command for the TUI."""
from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

import pandas as pd
from rich.console import Console

from . import options as O
from . import views as V
from .config import load_config
from .data import make_provider
from .engine import build_snapshot, option_view
from .portfolio import EXAMPLE, load_portfolio, scenario_grid, value_portfolio

console = Console()


def collect_chains(p, cfg, sym: str, max_dte: int, max_exp: int = 8) -> pd.DataFrame:
    today = dt.date.today()
    spot = p.option_spot(sym)
    frames = []
    for e in p.expirations(sym)[:max_exp * 3]:
        dte = (dt.date.fromisoformat(e) - today).days
        if dte < 1 or dte > max_dte:
            continue
        df = O.enrich_chain(p.chain(sym, e), spot, e, cfg.risk_free)
        df["expiry"] = e
        frames.append(df)
        if len(frames) >= max_exp:
            break
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="btcterm", description="MSTR / BTC / preferreds market terminal")
    ap.add_argument("--demo", action="store_true", help="use synthetic offline data")
    ap.add_argument("--config", help="path to config.yaml")
    sub = ap.add_subparsers(dest="cmd")
    a_app = sub.add_parser("app", help="open the app in your browser (default)")
    a_app.add_argument("--port", type=int, default=8765)
    a_app.add_argument("--portfolio", default="portfolio.yaml")
    a_app.add_argument("--no-browser", action="store_true")
    a_app.add_argument("--window", action="store_true", help="open as a standalone app window (Edge/Chrome)")
    sub.add_parser("install-shortcut", help="Windows: add BTC Treasury Desk to the Start menu and desktop")
    sub.add_parser("update", help="download and install the latest version from GitHub")
    sub.add_parser("version", help="show the installed version")
    fd = sub.add_parser("fundamentals", help="treasury data (BTC, debt, preferreds, cash) with sources and dates")
    fd.add_argument("--refresh", action="store_true", help="fetch from SEC EDGAR now")
    sub.add_parser("tui", help="keyboard-driven terminal UI")
    sub.add_parser("dash", help="one-shot dashboard")
    sub.add_parser("quotes", help="prices, returns, vol, beta")
    sub.add_parser("mnav", help="BTC treasury valuation (mNAV)")
    sub.add_parser("prefs", help="preferred yields, spreads, conversion")
    sub.add_parser("vol", help="vol / positioning summary")
    sub.add_parser("scan", help="opportunity scanner with rationale")
    c = sub.add_parser("chain", help="options chain with greeks")
    c.add_argument("symbol")
    c.add_argument("--expiry")
    c.add_argument("--width", type=float, default=0.30, help="strike range around spot (0.30 = ±30%%)")
    c.add_argument("--list", action="store_true", help="list expirations")
    t = sub.add_parser("term", help="IV term structure")
    t.add_argument("symbol")
    s = sub.add_parser("screen", help="covered-call / cash-secured-put yield screener")
    s.add_argument("symbol")
    s.add_argument("--max-dte", type=int, default=60)
    s.add_argument("--min-dte", type=int, default=5)
    s.add_argument("--min-delta", type=float, default=0.10)
    s.add_argument("--max-delta", type=float, default=0.35)
    s.add_argument("--type", choices=["put", "call", "both"], default="both")
    s.add_argument("-n", type=int, default=25)
    u = sub.add_parser("unusual", help="unusual options activity")
    u.add_argument("symbol")
    u.add_argument("--max-dte", type=int, default=120)
    u.add_argument("--min-ratio", type=float, default=1.5)
    u.add_argument("--min-volume", type=int, default=100)
    pf = sub.add_parser("portfolio", help="portfolio valuation, greeks, guidance")
    pf.add_argument("--file", default="portfolio.yaml")
    pf.add_argument("--scenario", action="store_true", help="add the BTC scenario grid")
    pf.add_argument("--iv-shift", type=float, default=0.0, help="vol shift for scenario, e.g. 0.1 = +10 pts")
    pf.add_argument("--days", type=int, default=0, help="days forward for scenario theta")
    sub.add_parser("init-portfolio", help="write an example portfolio.yaml")

    a = ap.parse_args(argv)
    cmd = a.cmd or "app"
    if cmd == "app":
        from .web.server import run as run_app
        run_app(a.config, a.demo, getattr(a, "portfolio", "portfolio.yaml"), port=getattr(a, "port", 8765),
                open_browser=not getattr(a, "no_browser", False), window=getattr(a, "window", False))
        return 0
    if cmd == "fundamentals":
        from rich.table import Table
        from . import fundamentals as F
        cfg = load_config(a.config)
        store = F.FundamentalsStore()
        if a.refresh:
            with console.status("Fetching from SEC EDGAR…"):
                res = store.refresh(lambda: F.SecClient(str(cfg.settings.get("sec_user_agent") or "")))
            for e in res["errors"]:
                console.print(f"[yellow]! {e}[/]")
        console.print(f"Last refresh: {store.data.get('last_run') or 'never'}")
        for sym in F.ISSUERS:
            r = F.resolve(sym, cfg, store)
            t = Table(title=f"{sym} treasury data", title_justify="left")
            for c in ("Field", "Value", "As of", "Age", "Source"):
                t.add_column(c)
            rows = [(k, r.get(k)) for k in ("btc_holdings", "shares_outstanding", "debt_usd", "cash_usd", "reserve_usd",
                                             "preferred_notional_usd", "annual_preferred_dividends_usd")]
            rows += [(f"{s} shares", v["shares"]) for s, v in r["series"].items()]
            rows += [(f"{s} rate", v["rate"]) for s, v in r["series"].items()]
            stale = {f["field"] for f in F.stale_fields(sym, r)}
            for k, f in rows:
                if f is None:
                    t.add_row(k, "[red]missing[/]", "", "", "")
                    continue
                age = f.age_days()
                t.add_row(k, f"{f.value:,.4g}" if isinstance(f.value, float) and f.value < 1 else f"{f.value:,.0f}",
                          f.as_of or "?", ("[yellow]" if k in stale else "") + (f"{age}d" if age is not None else "?"),
                          f.source + (" (manual)" if f.manual and "manual" not in f.source else ""))
            console.print(t)
        return 0
    if cmd in ("update", "version"):
        from . import updater
        c = updater.check()
        console.print(f"Installed: {c['current']}   Latest: {c.get('latest') or '?'}   Folder: {updater.ROOT}")
        if cmd == "version":
            return 0
        if not c.get("available"):
            console.print("Already up to date." if c.get("latest") else c.get("error", ""))
            return 0
        res = updater.apply(log=lambda m: console.print(f"[dim]{m}[/]"))
        console.print(f"[green]Updated to {res['version']}.[/] Open the app again; it replaces the old running copy itself.")
        return 0
    if cmd == "install-shortcut":
        from .desktop import install_shortcut
        try:
            made = install_shortcut(Path.cwd())
        except Exception as e:
            console.print(f"[red]{e}[/]")
            return 1
        console.print("Created:\n  " + "\n  ".join(made))
        console.print("Your portfolio and settings will be read from: " + str(Path.cwd()))
        console.print("[bold]To pin it:[/] press the Windows key, type [bold]BTC Treasury Desk[/], right-click it, choose [bold]Pin to taskbar[/].")
        return 0

    if cmd == "init-portfolio":
        path = Path("portfolio.yaml")
        if path.exists():
            console.print("[yellow]portfolio.yaml already exists; not overwriting[/]")
            return 1
        path.write_text(EXAMPLE, encoding="utf-8")
        console.print("wrote portfolio.yaml")
        return 0

    cfg = load_config(a.config)
    p = make_provider(cfg, demo=a.demo)

    if cmd == "tui":
        from .tui import run
        run(cfg, p)
        return 0

    if cmd in ("dash", "quotes", "mnav", "prefs", "vol", "scan", "portfolio"):
        with console.status("fetching market data…"):
            snap = build_snapshot(p, cfg, with_options=cmd in ("dash", "vol", "scan", "portfolio"))
        if cmd == "dash":
            console.print(V.dashboard(snap, cfg, p.name))
        elif cmd == "quotes":
            console.print(V.quotes_table(snap, cfg))
        elif cmd == "mnav":
            console.print(V.status_lines(snap, p.name), V.treasury_table(snap))
            for m in snap.treasury.values():
                for n in m.notes:
                    console.print(f"[dim]{m.symbol}: {n}[/]")
        elif cmd == "prefs":
            console.print(V.prefs_table(snap))
        elif cmd == "vol":
            console.print(V.vol_table(snap))
        elif cmd == "scan":
            console.print(V.status_lines(snap, p.name), V.signals_table(snap))
        elif cmd == "portfolio":
            path = Path(a.file)
            if not path.exists():
                console.print(f"[red]{path} not found[/]. Run [bold]btcterm init-portfolio[/] for an example.")
                return 1
            rep = value_portfolio(load_portfolio(path), snap, cfg, p)
            grid = scenario_grid(rep, iv_shift=a.iv_shift, days=a.days, r=cfg.risk_free) if a.scenario else None
            console.print(V.portfolio_view(rep, grid))
        console.print(V.DISCLAIMER)
        return 0

    sym = a.symbol.upper()
    if cmd == "chain":
        if a.list:
            console.print("\n".join(p.expirations(sym)))
            return 0
        v = option_view(p, cfg, sym, a.expiry)
        if not v:
            console.print(f"[red]no options for {sym}[/]")
            return 1
        console.print(V.chain_table(v, a.width))
    elif cmd == "term":
        console.print(V.term_table(O.term_structure(p, sym, cfg.risk_free, 12), sym))
    elif cmd == "screen":
        df = collect_chains(p, cfg, sym, a.max_dte)
        if df.empty:
            console.print(f"[red]no options for {sym} within {a.max_dte}d[/]")
            return 1
        d = O.premium_screen(df, p.option_spot(sym), a.min_delta, a.max_delta, min_dte=a.min_dte)
        if a.type != "both":
            d = d[d["type"] == a.type]
        console.print(V.screen_table(d, sym, a.n))
    elif cmd == "unusual":
        df = collect_chains(p, cfg, sym, a.max_dte, max_exp=12)
        d = O.unusual_activity(df, a.min_ratio, a.min_volume, O.multiplier(sym, p)) if not df.empty else df
        console.print(V.unusual_table(d, sym))
    console.print(V.DISCLAIMER)
    return 0


if __name__ == "__main__":
    sys.exit(main())
