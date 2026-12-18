import dataclasses
import datetime as dt

import yaml
from fastapi.testclient import TestClient

from btcterm.config import load_config
from btcterm.data import DemoProvider
from btcterm.engine import build_snapshot
from btcterm.moves import suggest_moves
from btcterm.portfolio import EXAMPLE, value_portfolio
from btcterm.web.server import create_app

TODAY = dt.date(2026, 12, 17)


def _snap():
    cfg = load_config()
    p = DemoProvider(cfg, today=TODAY)
    return cfg, p, build_snapshot(p, cfg, today=TODAY)


def test_baselines_always_present():
    cfg, p, snap = _snap()
    ids = {m.id for m in suggest_moves(snap, cfg)}
    assert {"keep-cash", "do-nothing"} <= ids


def test_moves_sorted_and_bounded():
    cfg, p, snap = _snap()
    pf = yaml.safe_load(EXAMPLE)
    rep = value_portfolio(pf, snap, cfg, p, today=TODAY)
    ms = suggest_moves(snap, cfg, rep, pf)
    conv = [m.conviction for m in ms]
    assert conv == sorted(conv, reverse=True)
    assert all(0 <= c <= 100 for c in conv)


def test_cash_wins_when_nothing_has_an_edge():
    """Strip every edge (fair mNAV, no vol premium, prefs at par, BTC in a downtrend):
    the baseline 'Keep cash' should come out on top."""
    cfg, p, snap = _snap()
    t = snap.treasury["MSTR"]
    snap.treasury["MSTR"] = dataclasses.replace(t, mnav=1.3)
    btc = snap.tech["BTC"]
    snap.tech["BTC"] = dataclasses.replace(btc, sma50=btc.price * 1.1, sma200=btc.price * 1.2, rsi14=45, rv20=0.7)
    snap.vol = {}
    snap.prefs = [dataclasses.replace(x, price=x.par, discount_to_par=0.0, current_yield=0.045, upside_to_par=0.0,
                                      total_return_to_par_1y=0.045) for x in snap.prefs]
    snap.signals = []
    ms = suggest_moves(snap, cfg)
    assert ms[0].id == "keep-cash", [(m.id, m.conviction) for m in ms]


def test_api_smoke(tmp_path):
    pf = tmp_path / "pf.yaml"
    pf.write_text(EXAMPLE)
    c = TestClient(create_app(demo=True, portfolio_path=str(pf)))
    s = c.get("/api/state").json()
    assert s["moves"] and s["portfolio"]["nav"] > 0
    o = c.get("/api/options", params={"sym": "MSTR"}).json()
    assert o["chain"] and o["term"]
    assert c.put("/api/portfolio", json={"portfolio": {"cash": 1000, "positions": [{"symbol": "MSTR", "qty": 10, "cost": 200}]}}).status_code == 200
    assert yaml.safe_load(pf.read_text())["positions"][0]["qty"] == 10


def test_unknown_ticker_is_flagged_not_fatal():
    cfg, p, snap = _snap()
    pf = {"cash": 1000, "positions": [{"symbol": "MSTR", "qty": 10}, {"symbol": "NOPE", "qty": 5}]}
    rep = value_portfolio(pf, snap, cfg, p, today=TODAY)
    assert [h.symbol for h in rep.holdings] == ["MSTR"]
    assert any("NOPE" in a for a in rep.alerts)
    assert rep.nav == 1000 + 10 * snap.quotes["MSTR"]["price"]
    assert rep.holdings[0].pnl != rep.holdings[0].pnl  # no cost basis -> no P&L, not an error


def test_mark_endpoint(tmp_path):
    c = TestClient(create_app(demo=True, portfolio_path=str(tmp_path / "pf.yaml")))
    m = c.get("/api/mark", params={"sym": "strc"}).json()
    assert m["symbol"] == "STRC" and m["price"] > 0
    assert c.get("/api/mark", params={"sym": "NOPE"}).status_code == 404
    o = c.get("/api/mark", params={"sym": "MSTR", "type": "call"}).json()
    exp = o["expiries"][3]
    o = c.get("/api/mark", params={"sym": "MSTR", "type": "call", "expiry": exp}).json()
    k = o["strikes"][len(o["strikes"]) // 2]
    o = c.get("/api/mark", params={"sym": "MSTR", "type": "call", "expiry": exp, "strike": k}).json()
    assert o["option"]["mid"] > 0


def test_income_goal_reranks_moves(tmp_path):
    cfg, p, snap = _snap()
    pf = yaml.safe_load(EXAMPLE)
    pf["cash"] = 60000
    base = {m.id: m.conviction for m in suggest_moves(snap, cfg, value_portfolio(pf, snap, cfg, p, today=TODAY), pf)}
    pf["goals"] = {"objective": "income", "income_target_monthly": 2000}
    ms = suggest_moves(snap, cfg, value_portfolio(pf, snap, cfg, p, today=TODAY), pf)
    got = {m.id: m for m in ms}
    assert {"income-ladder", "income-target", "mstr-to-strk"} <= set(got)
    assert got["buy-mstr"].conviction < base["buy-mstr"]          # growth buys rank lower
    assert got["buy-strc"].conviction > base["buy-strc"]          # income buys rank higher
    assert ms[0].kind == "income"


def test_goals_api_and_editor_roundtrip(tmp_path):
    pf = tmp_path / "pf.yaml"
    pf.write_text(EXAMPLE)
    c = TestClient(create_app(demo=True, portfolio_path=str(pf)))
    assert c.put("/api/goals", json={"objective": "income", "income_target_monthly": "3000", "bogus": 1}).json()["goals"] == \
        {"objective": "income", "income_target_monthly": 3000.0}
    s = c.get("/api/state").json()
    assert s["goals"]["objective"] == "income" and s["moves"][0]["kind"] == "income"
    # saving holdings from the editor keeps goals
    c.put("/api/portfolio", json={"portfolio": {"cash": 1, "positions": [], "goals": {"objective": "growth", "notes": "x"}}})
    assert yaml.safe_load(pf.read_text())["goals"] == {"objective": "growth", "notes": "x"}
    assert c.get("/api/version").json()["app"] == "btcterm"
