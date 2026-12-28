"""Local web app: JSON API over the analytics engine plus a single-page UI.

Run with ``btcterm app`` (it opens your browser). It binds to 127.0.0.1 only.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import math
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml
from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .. import assistant as AI
from .. import era as E
from .. import fundamentals as F
from .. import options as O
from ..config import USER_PATHS, Config, load_config, read_text, write_text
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
        self.era_cache = E.EraCache()
        self.fund = F.FundamentalsStore() if not demo else None
        self.fund_running = False
        self.last_push: dict | None = None
        self.push_error: str | None = None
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
                self.snap = build_snapshot(self.p, self.cfg, store=self.fund)
                self.snap_t = time.time()
            return self.snap

    def sec_client(self) -> "F.SecClient":
        return F.SecClient(str(self.cfg.settings.get("sec_user_agent") or ""))

    def refresh_fundamentals(self) -> dict:
        if self.fund is None:
            return {"errors": ["Demo mode: treasury data comes from config only."], "last_run": None}
        if self.fund_running:
            return {"errors": ["A refresh is already running."], "last_run": self.fund.data.get("last_run")}
        self.fund_running = True
        try:
            res = self.fund.refresh(self.sec_client)
        finally:
            self.fund_running = False
        with self.lock:
            self.snap = None  # recompute with the new figures
        return res

    def start_scheduler(self, every_hours: float = 24):
        """Refresh treasury fundamentals at startup when due, then once a day."""
        if self.fund is None:
            return

        def loop():
            while True:
                try:
                    if self.fund.due(every_hours):
                        self.refresh_fundamentals()
                except Exception:
                    pass
                time.sleep(3600)

        threading.Thread(target=loop, daemon=True, name="fundamentals-refresh").start()

    def era_settings(self) -> dict:
        return {**{"enabled": True, "url": E.DEFAULT_URL, "import_holdings": True, "use_bank_cash": True,
                   "reserve_months": 6, "push_on_save": True}, **(self.cfg.raw.get("era") or {})}

    def portfolio(self) -> dict | None:
        if not self.portfolio_path.exists():
            return None
        from ..portfolio import load_portfolio
        return load_portfolio(self.portfolio_path)  # targets/limits normalized (legacy 0 -> null)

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


GOAL_KEYS = {"objective": str, "income_target_monthly": float, "notes": str, "risk": str}


def clean_goals(g) -> dict:
    out = {}
    for k, typ in GOAL_KEYS.items():
        v = (g or {}).get(k)
        if v in (None, ""):
            continue
        try:
            out[k] = typ(v)
        except (TypeError, ValueError):
            continue
    if out.get("objective") not in (None, "income", "growth", "btc", "balanced"):
        out.pop("objective")
    return out


def create_app(cfg_path: str | None = None, demo: bool = False, portfolio_path: str = "portfolio.yaml") -> FastAPI:
    st = State(cfg_path, demo, portfolio_path)
    app = FastAPI(title="btcterm", docs_url=None, redoc_url=None)
    app.state.st = st

    def compute(refresh: bool = False, era_refresh: bool = False) -> dict:
        snap = st.snapshot(force=refresh)
        es = st.era_settings()
        era_snap = st.era_cache.get(es, force=era_refresh or refresh)
        pf = st.portfolio()
        if era_snap and es.get("import_holdings") and era_snap.holdings:
            pf = dict(pf or {"cash": 0.0, "positions": []})
            pf["positions"] = list(pf.get("positions") or []) + [
                {"symbol": h.symbol, "qty": h.qty, "source": "era", **({"cost": h.cost} if h.cost == h.cost else {})}
                for h in era_snap.holdings if "option" not in (h.security_type or "").lower()]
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
        era_ctx = None
        if era_snap:
            era_ctx = {"bank_cash": era_snap.bank_cash, "card_debt": era_snap.card_debt,
                       "monthly_surplus": era_snap.monthly_surplus, "monthly_expense": era_snap.monthly_expense,
                       "income_90d": era_snap.income_90d, "expense_90d": era_snap.expense_90d,
                       "reserve_months": float(es.get("reserve_months", 6)), "use_bank_cash": bool(es.get("use_bank_cash"))}
        moves = suggest_moves(snap, st.cfg, report, pf, screens, era_ctx)
        return {"snap": snap, "pf": pf, "report": report, "grid": grid, "moves": moves, "era": era_snap, "es": es}

    def era_payload(c: dict) -> dict:
        es, es_snap = c["es"], c["era"]
        out = {"has_key": bool(E.get_api_key()), "enabled": bool(es.get("enabled")), "error": st.era_cache.error,
               "push_error": st.push_error, "last_push": st.last_push or E.load_state().get("last_push")}
        if es_snap:
            m_exp = es_snap.monthly_expense
            out.update({
                "fetched_at": es_snap.fetched_at, "bank_cash": es_snap.bank_cash, "card_debt": es_snap.card_debt,
                "monthly_surplus": es_snap.monthly_surplus, "monthly_expense": m_exp,
                "income_90d": es_snap.income_90d, "expense_90d": es_snap.expense_90d,
                "months_covered": (es_snap.bank_cash - es_snap.card_debt) / m_exp if m_exp and m_exp == m_exp and m_exp > 0 else None,
                "reserve_months": es.get("reserve_months"), "holdings_count": len(es_snap.holdings),
                "holdings_note": es_snap.holdings_note, "warnings": es_snap.warnings, "accounts": es_snap.accounts})
        return out

    def do_push(c: dict) -> dict:
        report = c["report"]
        if report is None:
            raise E.EraError("Nothing to push yet: add holdings first.")
        value = report.cash + sum(h.value for h in report.holdings if h.source != "era")
        res = E.push(E.EraClient(E.get_api_key(), c["es"].get("url", E.DEFAULT_URL)), report, c["moves"],
                     value_not_in_era=value)
        st.last_push, st.push_error = res["pushed_at"], None
        return res

    @app.get("/api/state")
    def state(refresh: bool = False):
        try:
            c = compute(refresh)
        except Exception as e:
            raise HTTPException(502, f"market data failed: {e}")
        snap, report, grid, moves = c["snap"], c["report"], c["grid"], c["moves"]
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
            "goals": (c["pf"] or {}).get("goals") or {},
            "options_underlyings": st.cfg.options_underlyings,
            "era": era_payload(c),
            "fundamentals": {"live": st.fund is not None,
                             "user_agent_set": "@" in str(st.cfg.settings.get("sec_user_agent") or ""),
                             "last_run": (st.fund.data.get("last_run") if st.fund else None),
                             "errors": (st.fund.data.get("errors", [])[:3] if st.fund else [])},
        }))

    @app.get("/api/update/check")
    def update_check():
        from .. import updater
        return updater.check()

    @app.post("/api/update/apply")
    def update_apply():
        from .. import updater
        try:
            res = updater.apply(log=lambda m: None)
        except Exception as e:
            raise HTTPException(500, f"Update failed (your current version is untouched): {e}")
        argv = (["--demo"] if st.demo else []) + (["--config", str(Path(st.cfg_path).resolve())] if st.cfg_path else []) \
            + ["app", "--no-browser", "--portfolio", str(st.portfolio_path.resolve())]
        updater.restart_app(argv)  # the new copy asks this one to quit, then takes over
        return {"ok": True, **res}

    @app.post("/api/quit")
    def quit_app():
        """Stop the background server (used by the app window's Quit button)."""
        threading.Timer(0.3, lambda: os._exit(0)).start()
        return {"ok": True}

    @app.get("/api/version")
    def version():
        from .. import __version__
        return {"app": "btcterm", "version": __version__}

    def save_goals(update: dict) -> dict:
        """Merge goal fields into portfolio.yaml (used by the editor and the AI's update_goals tool)."""
        pf = st.portfolio() or {"cash": 0.0, "positions": []}
        goals = clean_goals({**(pf.get("goals") or {}), **update})
        pf["goals"] = goals
        write_text(st.portfolio_path, "# Saved by the btcterm app\n" + yaml.safe_dump(pf, sort_keys=False))
        return goals

    @app.put("/api/goals")
    def put_goals(body: dict = Body(...)):
        return {"ok": True, "goals": save_goals(body)}

    # ---- AI assistant ------------------------------------------------------
    chats = AI.ChatStore()

    @app.get("/api/ai")
    def ai_status():
        return {**AI.credentials_status(), "model": AI.MODEL}

    @app.put("/api/ai")
    def ai_save(body: dict = Body(...)):
        if body.get("clear_key"):
            AI.set_api_key(None)
        elif body.get("api_key"):
            AI.set_api_key(str(body["api_key"]))
        return AI.credentials_status()

    @app.post("/api/ai/test")
    def ai_test():
        return AI.test_connection()

    @app.post("/api/chat")
    def chat(body: dict = Body(...)):
        text = str(body.get("message") or "").strip()
        if not text:
            raise HTTPException(400, "Empty message")
        cid, conv, lock = chats.get(body.get("conversation_id"))
        toolbox = AI.Toolbox(lambda: compute(), st.p, st.cfg, save_goals=save_goals)

        def events():
            yield "data: " + json.dumps({"type": "start", "conversation_id": cid}) + "\n\n"
            if not lock.acquire(blocking=False):
                yield "data: " + json.dumps({"type": "error", "message": "Still answering the previous message."}) + "\n\n"
                return
            entry = {"role": "assistant", "text": "", "steps": [], "usage": None, "error": None, "at": time.time()}
            try:
                if not conv["title"]:
                    conv["title"] = text[:70] + ("…" if len(text) > 70 else "")
                resumed_after = time.time() - conv["updated"] if conv["updated"] else 0
                conv["transcript"].append({"role": "user", "text": text, "at": time.time()})
                try:
                    client = AI.make_client()
                except Exception as e:
                    entry["error"] = f"AI isn't set up: {e}"
                    yield "data: " + json.dumps({"type": "error", "message": entry["error"]}) + "\n\n"
                    return
                goals = (st.portfolio() or {}).get("goals") or {}
                for ev in AI.chat_stream(client, toolbox, conv["messages"], text, str(body.get("page") or ""),
                                         goals, resumed_after):
                    if ev["type"] == "text":
                        entry["text"] += ev["text"]
                    elif ev["type"] == "tool":
                        entry["steps"].append(ev["label"])
                    elif ev["type"] == "done":
                        entry["usage"] = ev.get("usage")
                    elif ev["type"] == "error":
                        entry["error"] = ev["message"]
                    yield "data: " + json.dumps(ev, default=str) + "\n\n"
            except Exception as e:  # never leave the browser hanging
                entry["error"] = str(e)[:500]
                yield "data: " + json.dumps({"type": "error", "message": entry["error"]}) + "\n\n"
            finally:
                conv["transcript"].append(entry)
                try:
                    chats.save(conv)
                except OSError:
                    pass
                lock.release()

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.get("/api/chats")
    def chat_list():
        return chats.list()

    @app.get("/api/chats/{cid}")
    def chat_get(cid: str):
        t = chats.transcript(cid)
        if t is None:
            raise HTTPException(404, "No such conversation")
        return t

    @app.delete("/api/chats/{cid}")
    def chat_delete(cid: str):
        chats.delete(cid)
        return {"ok": True}

    # ---- treasury fundamentals ---------------------------------------------
    @app.get("/api/fundamentals")
    def fundamentals():
        data = st.fund.data if st.fund else {"issuers": {}, "last_run": None, "errors": []}
        out = {"last_run": data.get("last_run"), "errors": data.get("errors", []), "running": st.fund_running,
               "demo": st.fund is None, "user_agent_set": "@" in str(st.cfg.settings.get("sec_user_agent") or ""),
               "issuers": {}}
        for sym in F.ISSUERS:
            if sym in st.cfg.instruments:
                r = F.resolve(sym, st.cfg, st.fund)
                out["issuers"][sym] = {"provenance": F.provenance(r), "stale": F.stale_fields(sym, r)}
        return JSONResponse(clean(out))

    @app.post("/api/fundamentals/refresh")
    def fundamentals_refresh():
        return JSONResponse(clean(st.refresh_fundamentals()))

    # ---- Era link ----------------------------------------------------------
    @app.get("/api/era")
    def era_status():
        key = E.get_api_key()
        return clean({"has_key": bool(key), "key_hint": ("…" + key[-4:]) if key else None,
                      "settings": st.era_settings(), "last_push": st.last_push or E.load_state().get("last_push"),
                      "error": st.era_cache.error, "push_error": st.push_error})

    @app.put("/api/era")
    def era_save(body: dict = Body(...)):
        if body.get("clear_key"):
            E.set_api_key(None)
        elif body.get("api_key"):
            E.set_api_key(str(body["api_key"]))
        new = {}
        for k in ("enabled", "import_holdings", "use_bank_cash", "push_on_save"):
            if k in body:
                new[k] = bool(body[k])
        if body.get("url"):
            new["url"] = str(body["url"]).strip()
        if body.get("reserve_months") not in (None, ""):
            new["reserve_months"] = float(body["reserve_months"])
        path = user_cfg_path()
        cur = (yaml.safe_load(read_text(path)) if path.exists() else {}) or {}
        cur["era"] = {**(cur.get("era") or {}), **new}
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text(path, "# Saved by the btcterm app: overrides btcterm/default_config.yaml\n"
                        + yaml.safe_dump(cur, sort_keys=False))
        if not st.cfg_path:
            st.cfg_path = str(path)
        with st.lock:
            st._reload()
        st.era_cache = E.EraCache()
        return {"ok": True}

    @app.post("/api/era/test")
    def era_test():
        key = E.get_api_key()
        if not key:
            raise HTTPException(400, "Add your Era API key first.")
        try:
            c = E.EraClient(key, st.era_settings().get("url", E.DEFAULT_URL))
            c.connect()
            tools = c.list_tools()
        except Exception as e:
            raise HTTPException(502, str(e))
        need = ["accounts__list_financial_accounts", "insights__get_cash_flow_summary", "holdings__list_holdings",
                "accounts__manage_account", "knowledge__remember"]
        missing = [t for t in need if t not in tools]
        return {"ok": not missing, "endpoint": c.url, "tool_count": len(tools), "missing": missing}

    @app.post("/api/era/sync")
    def era_sync(push: bool = True):
        if not E.get_api_key():
            raise HTTPException(400, "Add your Era API key first.")
        c = compute(era_refresh=True)
        if st.era_cache.error:
            raise HTTPException(502, st.era_cache.error)
        out = {"pulled": era_payload(c)}
        if push:
            try:
                out["pushed"] = do_push(c)
            except Exception as e:
                st.push_error = str(e)
                raise HTTPException(502, f"Pulled from Era, but pushing failed: {e}")
        return JSONResponse(clean(out))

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
        sc_cols = ["strategy", "type", "expiry", "dte", "strike", "delta", "iv", "premium", "price_basis", "period_yield",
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
        g = clean_goals(pf.get("goals"))
        if g:
            out["goals"] = g
        # Every target/limit is optional: blank -> null (never rebalanced against). A plain 0 is
        # also stored as null; only {"value": 0, "explicit_zero": true} (confirmed in the UI) is a real 0%.
        from ..portfolio import serialize_allocation
        for k in ("targets", "limits"):
            raw = pf.get(k) or {}
            if isinstance(raw, dict) and raw:
                out[k] = serialize_allocation(raw)
        write_text(st.portfolio_path, "# Saved by the btcterm app\n" + yaml.safe_dump(out, sort_keys=False))
        pushing = bool(E.get_api_key() and st.era_settings().get("enabled") and st.era_settings().get("push_on_save"))
        if pushing:
            def bg():
                try:
                    do_push(compute())
                except Exception as e:
                    st.push_error = str(e)
            threading.Thread(target=bg, daemon=True).start()
        return {"ok": True, "era_push": "started" if pushing else None}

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
               "btc_options_source": st.cfg.settings.get("btc_options_source", "deribit"),
               "sec_user_agent": st.cfg.settings.get("sec_user_agent") or "", "instruments": []}
        for s, d in st.cfg.instruments.items():
            fields = EDITABLE.get(d.get("kind"), [])
            if fields:
                out["instruments"].append({"symbol": s, "kind": d.get("kind"), "name": d.get("name", s),
                                           "values": {f: d.get(f) for f in fields}})
        return clean(out)

    @app.put("/api/settings")
    def put_settings(body: dict = Body(...)):
        path = user_cfg_path()
        cur = yaml.safe_load(read_text(path)) if path.exists() else {}
        cur = cur or {}
        sett = cur.setdefault("settings", {})
        if body.get("risk_free_rate") not in (None, ""):
            sett["risk_free_rate"] = float(body["risk_free_rate"])
        if "sec_user_agent" in body:
            sett["sec_user_agent"] = str(body.get("sec_user_agent") or "").strip()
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
        write_text(path, "# Saved by the btcterm app: overrides btcterm/default_config.yaml\n"
                        + yaml.safe_dump(cur, sort_keys=False))
        if not st.cfg_path:
            st.cfg_path = str(path)
        with st.lock:
            st._reload()
        return {"ok": True, "path": str(path.resolve())}

    # ---- static UI -------------------------------------------------------
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.exception_handler(Exception)
    async def log_errors(request, exc):
        _crash_report_quiet(exc)
        return JSONResponse({"detail": f"Internal error: {exc}"}, status_code=500)

    @app.middleware("http")
    async def no_stale_assets(request, call_next):
        # The app window (Edge/Chrome) otherwise keeps old CSS/JS after an update.
        resp = await call_next(request)
        if request.url.path.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-cache"
        return resp

    @app.get("/")
    def index():
        from .. import __version__
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        for f in ("app.css", "charts.js", "app.js", "ai.js"):  # cache-busting per version
            html = html.replace(f"/static/{f}", f"/static/{f}?v={__version__}")
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    return app


def _probe(url: str) -> str:
    """'same' = this version is already serving; 'other' = something else holds the port; 'free'."""
    import requests

    from .. import __version__
    try:
        r = requests.get(url + "api/version", timeout=1.5)
        if r.ok and r.json().get("version") == __version__:
            return "same"
        return "other"
    except requests.RequestException:
        pass
    import socket
    host, port = url.split("//")[1].rstrip("/").split(":")
    with socket.socket() as s:
        s.settimeout(0.5)
        return "other" if s.connect_ex((host, int(port))) == 0 else "free"


def _is_btcterm(url: str) -> bool:
    """True if an (older) btcterm answers on this URL: every version has /api/state."""
    import requests
    try:
        r = requests.get(url + "api/portfolio", timeout=2)
        return r.ok and "exists" in r.json()
    except (requests.RequestException, ValueError):
        return False


def _pid_on_port(port: int) -> int | None:
    """Process listening on 127.0.0.1:port (Windows netstat / Unix lsof)."""
    import subprocess
    try:
        if sys.platform == "win32":
            out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=10).stdout
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 5 and parts[3].upper() == "LISTENING" and parts[1].endswith(f":{port}"):
                    return int(parts[4])
        else:
            out = subprocess.run(["lsof", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True, timeout=10).stdout
            return int(out.split()[0]) if out.strip() else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None


def _take_over(url: str) -> bool:
    """Make an older btcterm on this port go away so the new version can start:
    ask it to quit, and if it's too old to understand that, stop its process."""
    import requests
    try:
        requests.post(url + "api/quit", timeout=1.5)
    except requests.RequestException:
        pass
    for _ in range(12):
        time.sleep(0.25)
        if _probe(url) == "free":
            return True
    if not _is_btcterm(url):
        return False  # some other program owns the port; leave it alone
    pid = _pid_on_port(int(url.rstrip("/").rsplit(":", 1)[1]))
    if not pid or pid == os.getpid():
        return False
    try:
        if sys.platform == "win32":
            import subprocess
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=10)
        else:
            import signal
            os.kill(pid, signal.SIGTERM)
    except (OSError, Exception):
        return False
    for _ in range(20):
        time.sleep(0.25)
        if _probe(url) == "free":
            return True
    return False


def _crash_report_quiet(exc: BaseException) -> None:
    import traceback
    try:
        E.HOME.mkdir(parents=True, exist_ok=True)
        with open(E.HOME / "app.log", "a", encoding="utf-8", errors="replace") as f:
            f.write(f"\n--- request error {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n"
                    + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    except OSError:
        pass


def _crash_report(exc: BaseException) -> str:
    """Write the traceback to ~/.btcterm/app.log and, without a console on Windows, pop up a message."""
    import traceback
    from .. import __version__
    detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    log = E.HOME / "app.log"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8", errors="replace") as f:
            f.write(f"\n=== crash {time.strftime('%Y-%m-%d %H:%M:%S')} (v{__version__}) ===\n{detail}")
    except OSError:
        pass
    if sys.platform == "win32" and (sys.stdout is None or getattr(sys.stdout, "name", "").endswith("app.log")):
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                None, f"BTC Treasury Desk stopped because of an error:\n\n{exc}\n\nDetails were saved to:\n{log}",
                "BTC Treasury Desk", 0x10)
        except Exception:
            pass
    return detail


def run(cfg_path=None, demo=False, portfolio_path="portfolio.yaml", host="127.0.0.1", port=8765,
        open_browser=True, window=False):
    try:
        _run(cfg_path, demo, portfolio_path, host, port, open_browser, window)
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as e:
        print(_crash_report(e), file=sys.stderr if sys.stderr else None)
        raise SystemExit(1)


def _run(cfg_path, demo, portfolio_path, host, port, open_browser, window):
    import webbrowser

    import uvicorn

    from ..desktop import open_window

    url = f"http://{host}:{port}/"
    state = _probe(url)
    if state == "same":  # second launch from the taskbar: just show the window
        if open_browser:
            if window:
                open_window(url)
            else:
                webbrowser.open(url)
        return
    if state == "other" and not _take_over(url):
        # an old version that can't be asked to quit: run on the next free port instead
        for p in range(port + 1, port + 20):
            url = f"http://{host}:{p}/"
            if _probe(url) == "free":
                port = p
                break
        print(f"Port in use by an older copy; starting on {url}. Close the old one (Task Manager → Python) when you can.")
    show = (lambda: open_window(url)) if window else (lambda: webbrowser.open(url))
    if sys.stdout is None or sys.stderr is None:  # started without a console (pythonw / shortcut)
        log = E.HOME / "app.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        sys.stdout = sys.stderr = open(log, "a", buffering=1, encoding="utf-8", errors="replace")
    app = create_app(cfg_path, demo, portfolio_path)
    app.state.st.start_scheduler()
    if open_browser:
        threading.Timer(1.2, show).start()
    print(f"btcterm app running at {url}  (Ctrl+C to stop)")
    uvicorn.run(app, host=host, port=port, log_level="warning")
