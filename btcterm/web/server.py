"""Local web app: JSON API over the analytics engine plus a single-page UI.

Run with ``btcterm app`` (it opens your browser). It binds to 127.0.0.1 only.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import math
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml
from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .. import options as O
from ..config import USER_PATHS, Config, load_config
from ..data import Provider, make_provider
from ..engine import Snapshot, build_snapshot, option_view
from ..moves import suggest_moves
from ..portfolio import EXAMPLE, scenario_grid, value_portfolio

STATIC = Path(__file__).with_name("static")


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------

def clean(o: Any) -> Any:
    """Make analytics output JSON-safe: NaN/inf -> None, numpy -> python."""
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        return {f.name: clean(getattr(o, f.name)) for f in dataclasses.fields(o)
                if not isinstance(getattr(o, f.name), (pd.DataFrame, pd.Series))}
    if isinstance(o, dict):
        return {str(k): clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    if isinstance(o, pd.DataFrame):
        return [clean(r) for r in o.to_dict(orient="records")]
    if isinstance(o, (np.bool_, bool)):
        return bool(o)
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (float, np.floating)):
        f = float(o)
        return f if math.isfinite(f) else None
    if isinstance(o, (pd.Timestamp, dt.date, dt.datetime)):
        return o.isoformat()
    return o


# ---------------------------------------------------------------------------
# App state
# ---------------------------------------------------------------------------

class State:
    def __init__(self, cfg_path: str | None, demo: bool, portfolio_path: str):
        self.cfg_path = cfg_path
        self.demo = demo
        self.portfolio_path = Path(portfolio_path)
        self.lock = threading.Lock()
        self._reload()

    def _reload(self):
        self.cfg: Config = load_config(self.cfg_path)
        self.p: Provider = make_provider(self.cfg, demo=self.demo)
        self.snap: Snapshot | None = None
        self.snap_t = 0.0

    def snapshot(self, force: bool = False) -> Snapshot:
        ttl = float(self.cfg.settings.get("cache_ttl_seconds", 60))
        with self.lock:
            if force:
                self.p.refresh()
            if force or self.snap is None or time.time() - self.snap_t > ttl:
                self.snap = build_snapshot(self.p, self.cfg)
                self.snap_t = time.time()
            return self.snap

    def portfolio(self) -> dict | None:
        if not self.portfolio_path.exists():
            return None
        return yaml.safe_load(self.portfolio_path.read_text()) or {}

    def screens(self, sym: str, max_dte: int = 120) -> pd.DataFrame:
        today = dt.date.today()
        spot = self.p.option_spot(sym)
        frames = []
        for e in self.p.expirations(sym):
            d = (dt.date.fromisoformat(e) - today).days
            if 1 <= d <= max_dte:
                df = O.enrich_chain(self.p.chain(sym, e), spot, e, self.cfg.risk_free)
                df["expiry"] = e
                frames.append(df)
        if not frames:
            return pd.DataFrame()
        return pd.concat(frames, ignore_index=True)


def _history_payload(snap: Snapshot, syms=("BTC", "MSTR", "ASST")) -> dict:
    df = pd.concat({s: snap.history[s] for s in syms if s in snap.history}, axis=1).dropna()
    if df.empty:
        return {"dates": [], "series": {}}
    idx = df / df.iloc[0] * 100
    return {"dates": [d.strftime("%Y-%m-%d") for d in df.index],
            "series": {s: clean(idx[s].round(2).tolist()) for s in idx.columns},
            "raw": {s: clean(df[s].round(4).tolist()) for s in df.columns}}


def create_app(cfg_path: str | None = None, demo: bool = False, portfolio_path: str = "portfolio.yaml") -> FastAPI:
    st = State(cfg_path, demo, portfolio_path)
    app = FastAPI(title="btcterm", docs_url=None, redoc_url=None)

    @app.get("/api/state")
    def state(refresh: bool = False):
        try:
            snap = st.snapshot(force=refresh)
        except Exception as e:
            raise HTTPException(502, f"market data failed: {e}")
        pf = st.portfolio()
        report, grid = None, None
        if pf:
            try:
                report = value_portfolio(pf, snap, st.cfg, st.p)
                grid = scenario_grid(report, r=st.cfg.risk_free)
            except Exception as e:
                snap.errors.append(f"portfolio: {e}")
        screens = {}
        try:
            sc = st.screens("MSTR", 120)
            if not sc.empty:
                screens["MSTR"] = O.premium_screen(sc, st.p.option_spot("MSTR"), 0.08, 0.40)
        except Exception as e:
            snap.errors.append(f"MSTR screen: {e}")
        moves = suggest_moves(snap, st.cfg, report, pf, screens)

        vol = {}
        for s, v in snap.vol.items():
            t = snap.tech.get(s)
            vol[s] = {**clean(v.summary), "rv20": clean(t.rv20 if t else None), "multiplier": v.multiplier}
        port = None
        if report:
            port = {
                "nav": report.nav, "cash": report.cash, "btc_equiv_usd": report.btc_equiv_usd,
                "btc_equiv_coins": report.btc_equiv_coins, "annual_income": report.annual_income,
                "totals": report.totals, "alerts": report.alerts, "guidance": report.guidance,
                "holdings": [{k: v for k, v in dataclasses.asdict(h).items()} for h in report.holdings],
                "weights": [{"bucket": k, **r} for k, r in report.weights.to_dict(orient="index").items()],
                "scenario": grid,
            }
        return JSONResponse(clean({
            "asof": snap.asof.isoformat(timespec="seconds"),
            "source": st.p.name,
            "risk_free": st.cfg.risk_free,
            "stale": [{"symbol": s, "as_of": a, "age": d} for s, a, d in snap.stale],
            "errors": snap.errors,
            "instruments": {s: {"name": d.get("name", s), "kind": d.get("kind")} for s, d in st.cfg.instruments.items()},
            "quotes": snap.quotes,
            "tech": snap.tech,
            "treasury": snap.treasury,
            "prefs": snap.prefs,
            "vol": vol,
            "signals": snap.signals,
            "moves": [m.to_dict() for m in moves],
            "history": _history_payload(snap),
            "portfolio": port,
            "has_portfolio_file": st.portfolio_path.exists(),
            "options_underlyings": st.cfg.options_underlyings,
        }))

    @app.get("/api/options")
    def options(sym: str, expiry: str | None = None, width: float = 0.35):
        sym = sym.upper()
        try:
            exps = st.p.expirations(sym)
            if not exps:
                return JSONResponse({"symbol": sym, "expiries": [], "error": f"No listed options for {sym}."})
            v = option_view(st.p, st.cfg, sym, expiry)
            ts = O.term_structure(st.p, sym, st.cfg.risk_free, 12)
            allc = st.screens(sym, 120)
            mult = O.multiplier(sym, st.p)
            screen = O.premium_screen(allc, v.spot) if not allc.empty else pd.DataFrame()
            unusual = O.unusual_activity(allc, 1.5, 100, mult) if not allc.empty else pd.DataFrame()
            gex = O.gex_profile(v.chain, v.spot, v.expiry, st.cfg.risk_free, mult)
        except Exception as e:
            raise HTTPException(502, f"{sym} options failed: {e}")
        ch = v.chain
        ch = ch[(ch["strike"] >= v.spot * (1 - width)) & (ch["strike"] <= v.spot * (1 + width))]
        cols = ["type", "strike", "bid", "ask", "mid", "last", "volume", "open_interest", "iv", "delta", "gamma",
                "theta", "vega", "p_itm"]
        sc_cols = ["strategy", "type", "expiry", "dte", "strike", "delta", "iv", "premium", "period_yield",
                   "ann_yield", "breakeven", "cushion", "p_profit", "open_interest"]
        un_cols = ["expiry", "type", "strike", "volume", "open_interest", "vol_oi", "mid", "iv", "delta", "notional"]
        return JSONResponse(clean({
            "symbol": sym, "expiries": exps, "expiry": v.expiry, "spot": v.spot, "multiplier": mult,
            "proxy": "IBIT" if sym == "BTC" and st.p.name == "live" and getattr(st.p, "btc_options_source", "") == "ibit" else None,
            "summary": v.summary,
            "chain": ch[cols],
            "term": ts,
            "gex": gex,
            "screen": screen[sc_cols].head(40) if not screen.empty else [],
            "unusual": unusual[un_cols].head(25) if not unusual.empty else [],
        }))

    # ---- live mark for the holdings editor -------------------------------
    @app.get("/api/mark")
    def mark(sym: str, type: str | None = None, expiry: str | None = None, strike: float | None = None):
        sym = sym.upper().strip()
        try:
            q = st.p.quote(sym)
        except Exception as e:
            raise HTTPException(404, f"No market price for {sym} ({e})")
        price = q.get("price")
        if price is None or not math.isfinite(price):
            raise HTTPException(404, f"No market price for {sym}. Check the ticker.")
        inst = st.cfg.instruments.get(sym, {})
        out = {"symbol": sym, "name": q.get("name", sym), "price": price, "prev_close": q.get("prev_close"),
               "change_pct": q.get("change_pct"), "kind": inst.get("kind", "equity"), "known": sym in st.cfg.instruments}
        if type in ("call", "put"):
            try:
                exps = st.p.expirations(sym)
            except Exception:
                exps = []
            out["expiries"] = exps
            out["multiplier"] = O.multiplier(sym, st.p)
            if expiry and expiry in exps:
                spot = st.p.option_spot(sym)
                ch = O.enrich_chain(st.p.chain(sym, expiry), spot, expiry, st.cfg.risk_free)
                side = ch[ch["type"] == type]
                out["strikes"] = sorted(side["strike"].unique().tolist())
                if strike is not None:
                    row = side[np.isclose(side["strike"], strike)]
                    if not row.empty:
                        r = row.iloc[0]
                        out["option"] = {k: r[k] for k in ("bid", "ask", "mid", "last", "iv", "delta", "open_interest")}
        return JSONResponse(clean(out))

    # ---- portfolio file --------------------------------------------------
    @app.get("/api/portfolio")
    def get_portfolio():
        pf = st.portfolio()
        return {"exists": pf is not None, "path": str(st.portfolio_path.resolve()),
                "portfolio": pf if pf is not None else yaml.safe_load(EXAMPLE), "example": pf is None}

    @app.put("/api/portfolio")
    def put_portfolio(body: dict = Body(...)):
        pf = body.get("portfolio") or {}
        positions = []
        for p in pf.get("positions", []):
            sym = str(p.get("symbol", "")).upper().strip()
            if not sym:
                continue
            try:
                row = {"symbol": sym, "qty": float(p["qty"])}
            except (KeyError, TypeError, ValueError):
                raise HTTPException(400, f"{sym}: quantity is required")
            if p.get("cost") not in (None, ""):
                row["cost"] = float(p["cost"])
            if p.get("type") in ("call", "put"):
                if not p.get("strike") or not p.get("expiry"):
                    raise HTTPException(400, f"{sym} option needs a strike and an expiry")
                row.update(type=p["type"], strike=float(p["strike"]), expiry=str(p["expiry"]))
            positions.append(row)
        out = {"cash": float(pf.get("cash") or 0), "positions": positions}
        for k in ("targets", "limits"):
            vals = {str(a): float(b) for a, b in (pf.get(k) or {}).items() if b not in (None, "")}
            if vals:
                out[k] = vals
        st.portfolio_path.write_text("# Saved by the btcterm app\n" + yaml.safe_dump(out, sort_keys=False))
        return {"ok": True}

    # ---- settings (config overrides) --------------------------------------
    EDITABLE = {
        "treasury_equity": ["btc_holdings", "shares_outstanding", "debt_usd", "preferred_notional_usd", "cash_usd", "as_of"],
        "preferred": ["rate", "yahoo", "as_of"],
        "crypto": [],
    }

    def user_cfg_path() -> Path:
        if st.cfg_path:
            return Path(st.cfg_path)
        for p in USER_PATHS:
            if p.exists():
                return p
        return USER_PATHS[0]

    @app.get("/api/settings")
    def get_settings():
        out = {"path": str(user_cfg_path().resolve()), "risk_free_rate": st.cfg.risk_free,
               "btc_options_source": st.cfg.settings.get("btc_options_source", "deribit"), "instruments": []}
        for s, d in st.cfg.instruments.items():
            fields = EDITABLE.get(d.get("kind"), [])
            if fields:
                out["instruments"].append({"symbol": s, "kind": d.get("kind"), "name": d.get("name", s),
                                           "values": {f: d.get(f) for f in fields}})
        return clean(out)

    @app.put("/api/settings")
    def put_settings(body: dict = Body(...)):
        path = user_cfg_path()
        cur = yaml.safe_load(path.read_text()) if path.exists() else {}
        cur = cur or {}
        sett = cur.setdefault("settings", {})
        if body.get("risk_free_rate") not in (None, ""):
            sett["risk_free_rate"] = float(body["risk_free_rate"])
        if body.get("btc_options_source") in ("deribit", "ibit"):
            sett["btc_options_source"] = body["btc_options_source"]
        inst = cur.setdefault("instruments", {})
        for row in body.get("instruments", []):
            sym = row["symbol"]
            kind = st.cfg.instruments.get(sym, {}).get("kind")
            for f, v in (row.get("values") or {}).items():
                if f not in EDITABLE.get(kind, []):
                    continue
                if v in ("", None):
                    v = None
                elif f not in ("as_of", "yahoo"):
                    v = float(v)
                if st.cfg.instruments[sym].get(f) != v:
                    inst.setdefault(sym, {})[f] = v
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Saved by the btcterm app: overrides btcterm/default_config.yaml\n"
                        + yaml.safe_dump(cur, sort_keys=False))
        if not st.cfg_path:
            st.cfg_path = str(path)
        with st.lock:
            st._reload()
        return {"ok": True, "path": str(path.resolve())}

    # ---- static UI -------------------------------------------------------
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    return app


def run(cfg_path=None, demo=False, portfolio_path="portfolio.yaml", host="127.0.0.1", port=8765, open_browser=True):
    import uvicorn
    import webbrowser

    app = create_app(cfg_path, demo, portfolio_path)
    url = f"http://{host}:{port}/"
    if open_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    print(f"btcterm app running at {url}  (Ctrl+C to stop)")
    uvicorn.run(app, host=host, port=port, log_level="warning")
