import datetime as dt
import math

import numpy as np
import pandas as pd
import pytest
import yaml

from btcterm import analytics as A
from btcterm import options as O
from btcterm.config import load_config
from btcterm.data import DemoProvider
from btcterm.engine import build_snapshot, pick_expiry
from btcterm.portfolio import EXAMPLE, scenario_grid, value_portfolio

TODAY = dt.date(2026, 12, 17)


@pytest.fixture(scope="module")
def cfg():
    return load_config()


@pytest.fixture(scope="module")
def prov(cfg):
    return DemoProvider(cfg, today=TODAY)


@pytest.fixture(scope="module")
def snap(prov, cfg):
    return build_snapshot(prov, cfg, today=TODAY)


# --- Black-Scholes -----------------------------------------------------------

def test_put_call_parity():
    S, K, T, r, v = 100, 110, 0.5, 0.04, 0.6
    c = O.bs_price(S, K, T, r, v, "call")
    p = O.bs_price(S, K, T, r, v, "put")
    assert c - p == pytest.approx(S - K * math.exp(-r * T), abs=1e-9)


def test_implied_vol_roundtrip():
    for typ in ("call", "put"):
        px = O.bs_price(175, 200, 30 / 365, 0.04, 0.85, typ)
        assert O.implied_vol(px, 175, 200, 30 / 365, 0.04, typ) == pytest.approx(0.85, abs=1e-6)


def test_vectorized_greeks_match_scalar():
    K = np.array([80.0, 100.0, 130.0])
    g = O.greeks_vec(100, K, 0.25, 0.04, np.array([0.7, 0.6, 0.65]), np.array([True, False, True]))
    for i, (k, v, t) in enumerate(zip(K, [0.7, 0.6, 0.65], ["call", "put", "call"])):
        s = O.bs_greeks(100, k, 0.25, 0.04, v, t)
        for key in ("delta", "gamma", "theta", "vega", "p_itm"):
            assert g[key][i] == pytest.approx(s[key], rel=1e-9)


def test_max_pain_simple():
    df = pd.DataFrame({"type": ["call", "put", "call", "put"], "strike": [90, 90, 110, 110],
                       "open_interest": [0, 100, 100, 0]})
    # at 100 nobody gets paid... but 100 isn't a strike; between 90 and 110 the pain is equal
    assert O.max_pain(df) in (90, 110)


# --- chains ------------------------------------------------------------------

def test_chain_summary_sane(prov, cfg):
    exp = pick_expiry(prov.expirations("MSTR"), 30, TODAY)
    spot = prov.option_spot("MSTR")
    df = O.enrich_chain(prov.chain("MSTR", exp), spot, exp, cfg.risk_free, TODAY)
    s = O.summarize_chain(df, spot, exp, cfg.risk_free, today=TODAY)
    assert 0.5 < s.atm_iv < 1.5
    # straddle-implied move should be close to sigma*sqrt(T)
    assert s.expected_move_pct == pytest.approx(s.atm_iv * math.sqrt(s.dte / 365), rel=0.1)
    assert s.skew_25d > 0  # demo smile has put skew
    calls = df[df["type"] == "call"].sort_values("strike")
    assert calls["delta"].is_monotonic_decreasing


def test_premium_screen(prov, cfg):
    exp = pick_expiry(prov.expirations("MSTR"), 30, TODAY)
    spot = prov.option_spot("MSTR")
    df = O.enrich_chain(prov.chain("MSTR", exp), spot, exp, cfg.risk_free, TODAY)
    d = O.premium_screen(df, spot)
    assert not d.empty
    assert d["delta"].abs().between(0.10, 0.35).all()
    assert d["ann_yield"].is_monotonic_decreasing
    puts = d[d["type"] == "put"]
    assert (puts["strike"] < spot).all()


# --- treasury / preferreds -----------------------------------------------------

def test_mnav():
    m = A.treasury_metrics("X", {"btc_holdings": 1000, "shares_outstanding": 1e6, "debt_usd": 2e7,
                                 "preferred_notional_usd": 1e7, "cash_usd": 5e6},
                           {"price": 150.0}, btc_price=100_000)
    assert m.btc_nav == 1e8
    assert m.mnav == pytest.approx(1.5)
    assert m.ev_mnav == pytest.approx((1.5e8 + 2e7 + 1e7 - 5e6) / 1e8)
    assert m.implied_btc_price == pytest.approx(150_000)
    assert m.btc_coverage == pytest.approx(1e8 / 3e7)


def test_preferred_yield_and_conversion():
    inst = {"par": 100, "rate": 0.08, "payments_per_year": 4, "conversion_ratio": 0.1, "issuer": "MSTR"}
    p = A.preferred_metrics("STRK", inst, {"price": 80.0, "name": "x"}, rf=0.04, common_price=400.0)
    assert p.current_yield == pytest.approx(0.10)
    assert p.discount_to_par == pytest.approx(-0.20)
    assert p.conversion_value == pytest.approx(40.0)
    assert p.conversion_premium == pytest.approx(1.0)
    assert p.spread_bps == pytest.approx(600)


def test_name_mismatch_warning():
    inst = {"par": 100, "rate": 0.15, "name_must_contain": "strive"}
    p = A.preferred_metrics("SATS", inst, {"price": 95.0, "name": "EchoStar Corporation"}, 0.04)
    assert p.warnings


def test_seniority_inversion():
    nan = float("nan")
    mk = lambda s, sen, y: A.PreferredMetrics(
        symbol=s, issuer="I", price=100, par=100, rate=y, rate_type="fixed", cumulative=True, seniority=sen,
        annual_dividend=y * 100, current_yield=y, effective_yield=y, discount_to_par=0, spread_bps=0,
        upside_to_par=0, total_return_to_par_1y=y, conversion_value=nan, conversion_premium=nan, feed_name="")
    inv = A.seniority_inversions([mk("SEN", 1, 0.12), mk("JUN", 2, 0.10)])
    assert inv and inv[0][:2] == ("SEN", "JUN")


# --- snapshot / portfolio ----------------------------------------------------

def test_snapshot(snap):
    assert not snap.errors
    assert {"MSTR", "ASST"} <= set(snap.treasury)
    assert {p.symbol for p in snap.prefs} == {"STRF", "STRC", "STRK", "STRD", "SATA", "SATS"}
    assert {"MSTR", "BTC", "ASST"} <= set(snap.vol)
    assert snap.signals
    assert all(-2 <= s.score <= 2 for s in snap.signals)


def test_portfolio_and_scenarios(snap, cfg, prov):
    rep = value_portfolio(yaml.safe_load(EXAMPLE), snap, cfg, prov, today=TODAY)
    assert rep.nav == pytest.approx(rep.cash + sum(h.value for h in rep.holdings))
    assert rep.annual_income == pytest.approx(300 * 12 + 100 * 10 + 100 * 8 + 150 * 13)
    g = scenario_grid(rep, r=cfg.risk_free)
    flat = g[g["btc_move"] == 0]["pnl"].iloc[0]
    assert abs(flat) < rep.nav * 0.001
    # long-biased book loses when BTC falls
    assert g[g["btc_move"] == -0.3]["pnl"].iloc[0] < 0 < g[g["btc_move"] == 0.3]["pnl"].iloc[0]


def test_after_hours_chain_uses_last_trades(prov, cfg):
    """Yahoo after hours: bid = ask = 0 and placeholder IVs. IV must come from the last
    trade, the screener must still work (flagged), and vol signals must pause."""
    exp = pick_expiry(prov.expirations("MSTR"), 30, TODAY)
    spot = prov.option_spot("MSTR")
    raw = prov.chain("MSTR", exp).copy()
    raw["bid"] = 0.0
    raw["ask"] = 0.0
    raw["iv"] = 0.02  # junk
    df = O.enrich_chain(raw, spot, exp, cfg.risk_free, TODAY)
    s = O.summarize_chain(df, spot, exp, cfg.risk_free, today=TODAY)
    assert s.quoted_share == 0
    assert 0.5 < s.atm_iv < 1.5  # recomputed from last trades, not the 2% placeholder
    sc = O.premium_screen(df, spot)
    assert not sc.empty and (sc["price_basis"] == "last trade").all()
