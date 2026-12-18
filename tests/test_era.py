import socket
import threading
import time

import pytest
import uvicorn
import yaml
from fastapi.testclient import TestClient

from btcterm import era as E
from btcterm.portfolio import EXAMPLE

from fake_era import KEY, make_app

HOLDINGS = [{"holding_key": "unhl_1", "account_group_key": "uagr_brk", "account_name": "Brokerage",
             "security": {"ticker": "MSTR", "name": "Strategy Inc"}, "security_type": "stock",
             "quantity": 50, "cost_basis": {"total": {"amount": 10000.0, "currency_code": "USD"}},
             "valuation": {"market_value": {"amount": 8750.0, "currency_code": "USD"}}},
            {"security": {"ticker": "STRC"}, "quantity": 40, "security_type": "stock"}]


def _serve(app):
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True); t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    return server, f"http://127.0.0.1:{port}"


@pytest.fixture
def era_server(tmp_path, monkeypatch):
    monkeypatch.setattr(E, "HOME", tmp_path)
    monkeypatch.setattr(E, "SECRETS", tmp_path / "secrets.json")
    monkeypatch.setattr(E, "STATE", tmp_path / "era_state.json")
    monkeypatch.delenv("ERA_API_KEY", raising=False)
    app = make_app(HOLDINGS, sse=True)
    server, url = _serve(app)
    yield app, url
    server.should_exit = True


def test_client_falls_back_to_mcp_path_and_parses_sse(era_server):
    app, url = era_server
    c = E.EraClient(KEY, url)
    snap = E.pull(c)
    assert c.url.endswith("/mcp")
    assert snap.bank_cash == 80000 and snap.card_debt == 5000
    assert snap.monthly_surplus == pytest.approx(7000) and snap.monthly_expense == pytest.approx(8000)
    mstr = next(h for h in snap.holdings if h.symbol == "MSTR")
    assert mstr.qty == 50 and mstr.cost == pytest.approx(200)
    assert {h.symbol for h in snap.holdings} == {"MSTR", "STRC"}


def test_bad_key_is_a_clear_error(era_server):
    _, url = era_server
    with pytest.raises(E.EraError, match="rejected"):
        E.pull(E.EraClient("wrong", url))


def test_app_end_to_end(era_server, tmp_path, monkeypatch):
    from btcterm.web.server import create_app
    app, url = era_server
    monkeypatch.chdir(tmp_path)  # settings are written to ./config.yaml
    pf = tmp_path / "pf.yaml"; pf.write_text(EXAMPLE)
    c = TestClient(create_app(demo=True, portfolio_path=str(pf)))
    assert c.put("/api/era", json={"api_key": KEY, "url": url, "reserve_months": 6}).status_code == 200
    assert "test-key" not in c.get("/api/era").text          # key never returned to the browser
    t = c.post("/api/era/test").json()
    assert t["ok"] and t["endpoint"].endswith("/mcp")
    s = c.get("/api/state").json()
    assert s["era"]["bank_cash"] == 80000 and s["era"]["months_covered"] == pytest.approx(75000 / 8000)
    srcs = {(h["symbol"], h["source"]) for h in s["portfolio"]["holdings"]}
    assert ("MSTR", "era") in srcs and ("MSTR", "manual") in srcs
    assert any("counting it twice" in a for a in s["portfolio"]["alerts"])
    ids = {m["id"] for m in s["moves"]}
    assert {"deploy-bank-cash", "dca-surplus", "keep-cash", "do-nothing"} <= ids
    # sync pushes: creates the manual account once, then only updates its balance
    r = c.post("/api/era/sync").json()
    assert r["pushed"]["account_group_key"] == "uagr_new"
    c.post("/api/era/sync")
    names = [n for n, _ in app.state.calls]
    assert names.count("knowledge__remember") == 2
    creates = [a for n, a in app.state.calls if n == "accounts__manage_account" and a["action"] == "create"]
    sets = [a for n, a in app.state.calls if n == "accounts__manage_account" and a["action"] == "set_balance"]
    assert len(creates) == 1 and len(sets) == 1
    note = [a for n, a in app.state.calls if n == "knowledge__remember"][-1]["answer"]["text"]
    assert "MSTR" in note and "suggested moves" in note
    # pushed value excludes holdings Era already has
    report_val = s["portfolio"]["nav"] - sum(h["value"] for h in s["portfolio"]["holdings"] if h["source"] == "era")
    assert sets[0]["amount_minor_units"] == pytest.approx(round(report_val * 100), abs=5000)


def test_reserve_shortfall_suggests_building_it(era_server, tmp_path, monkeypatch):
    import dataclasses, datetime as dt
    from btcterm.config import load_config
    from btcterm.data import DemoProvider
    from btcterm.engine import build_snapshot
    from btcterm.moves import suggest_moves
    cfg = load_config(); snap = build_snapshot(DemoProvider(cfg), cfg)
    ms = suggest_moves(snap, cfg, era={"bank_cash": 10000, "card_debt": 2000, "monthly_expense": 8000,
                                       "monthly_surplus": 1000, "reserve_months": 6})
    ids = [m.id for m in ms]
    assert "build-reserve" in ids and "dca-surplus" not in ids and "deploy-bank-cash" not in ids
