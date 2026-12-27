"""Allocation targets and limits are optional: null/blank (and legacy 0) means "not set"."""
import datetime as dt

import pytest
import yaml
from fastapi.testclient import TestClient

from btcterm.config import load_config
from btcterm.data import DemoProvider
from btcterm.engine import build_snapshot
from btcterm.moves import suggest_moves
from btcterm.portfolio import load_portfolio, normalize_allocation, set_targets, value_portfolio
from btcterm.web.server import create_app

TODAY = dt.date(2026, 12, 17)


@pytest.fixture(scope="module")
def env():
    cfg = load_config()
    p = DemoProvider(cfg, today=TODAY)
    return cfg, p, build_snapshot(p, cfg, today=TODAY)


def _pf(targets=None, limits=None, cash=300_000):
    # Mirrors the reported portfolio: mostly preferreds, a little MSTR/BTC, lots of cash, income goal.
    return {
        "cash": cash,
        "positions": [
            {"symbol": "MSTR", "qty": 131, "cost": 247.2},
            {"symbol": "STRK", "qty": 1770, "cost": 73.56},
            {"symbol": "STRD", "qty": 350, "cost": 59.7},
            {"symbol": "STRC", "qty": 2500, "cost": 95.0},
            {"symbol": "BTC", "qty": 0.75},
        ],
        "goals": {"objective": "income", "income_target_monthly": 9000, "risk": "high"},
        **({"targets": targets} if targets is not None else {}),
        **({"limits": limits} if limits is not None else {}),
    }


def _run(env, pf):
    cfg, p, snap = env
    rep = value_portfolio(pf, snap, cfg, p, today=TODAY)
    return rep, suggest_moves(snap, cfg, rep, pf)


LEGACY_ZEROS = ({"MSTR": 0, "BTC": 0, "ASST": 0, "income": 0},
                {"max_single_name": 0, "max_btc_beta_exposure": 0, "min_cash_pct": 0})


@pytest.mark.parametrize("targets,limits", [(None, None), ({"MSTR": None, "BTC": None, "income": None}, {}),
                                            LEGACY_ZEROS])
def test_no_targets_means_no_rebalancing(env, targets, limits):
    rep, moves = _run(env, _pf(targets, limits))
    ids = [m.id for m in moves]
    assert not [i for i in ids if i.startswith("trim-")], ids
    assert not [g for g in rep.guidance if g.startswith(("Concentration:", "Rebalance:"))], rep.guidance
    assert rep.weights["target"].isna().all() and rep.weights["drift"].isna().all()
    # buy ideas aren't blocked by a target that doesn't exist, or by a reserve nobody set
    texts = " ".join(f"{m.size} {m.title}" for m in moves)
    assert "over target" not in texts and "No deployable cash" not in texts and "No spare cash" not in texts
    assert not any("limit 0" in g for g in rep.guidance)


def test_all_null_ranks_by_goals_and_sizes_buys(env):
    _, moves = _run(env, _pf(*LEGACY_ZEROS))
    by = {m.id: m for m in moves}
    assert moves[0].kind == "income"                      # maximum income goal drives the ranking
    assert {"income-ladder", "income-target"} <= set(by)
    buys = [m for m in moves if m.id.startswith("buy-") and m.kind == "income"]
    assert buys and all(m.size_usd > 0 for m in buys), [(m.id, m.size) for m in buys]
    assert by["income-ladder"].size_usd == pytest.approx(300_000)  # no reserve set -> all cash is deployable
    do_nothing = by["do-nothing"]
    assert any("haven't set allocation targets" in w for w in do_nothing.why)


def test_set_target_still_trims(env):
    rep, moves = _run(env, _pf({"income": 0.30}))
    w = rep.weights.loc["income"]
    assert w["weight"] > 0.30 and w["target"] == pytest.approx(0.30)
    trim = next(m for m in moves if m.id == "trim-income")
    assert "vs 30%" in trim.title
    assert any(g.startswith("Rebalance: preferred income sleeve") for g in rep.guidance)
    # ...and only that sleeve: MSTR/BTC have no target
    assert not any(m.id in ("trim-mstr", "trim-btc") for m in moves)


def test_explicit_zero_still_trims(env):
    rep, moves = _run(env, _pf({"BTC": {"value": 0, "explicit_zero": True}}))
    assert rep.weights.loc["BTC", "target"] == 0
    assert any(m.id == "trim-btc" for m in moves)


def test_limits_apply_only_when_set(env):
    rep, _ = _run(env, _pf(limits={"max_single_name": 0.05, "min_cash_pct": 0.5}))
    assert any(g.startswith("Concentration:") for g in rep.guidance)
    _, moves = _run(env, _pf(limits={"min_cash_pct": 0.2}))
    ladder = next(m for m in moves if m.id == "income-ladder")
    assert 0 < ladder.size_usd < 300_000                   # a reserve that IS set holds cash back
    _, moves = _run(env, _pf(limits={"min_cash_pct": 0.9}))
    assert "income-ladder" not in {m.id for m in moves}
    assert any("No spare cash above your reserve" in m.size for m in moves if m.id.startswith("buy-"))


def test_goal_sizing_is_bounded(env):
    rep, moves = _run(env, _pf(*LEGACY_ZEROS))
    nav = rep.nav
    for m in moves:
        if m.id.startswith("buy-"):
            cap = 0.15 if m.kind == "income" else 0.05     # high risk for income ideas; growth stays small
            assert m.size_usd <= cap * nav + 1, (m.id, m.size)


def test_legacy_file_loads_as_null_and_normalize_is_idempotent(tmp_path):
    f = tmp_path / "portfolio.yaml"
    f.write_text(yaml.safe_dump({"cash": 1, "positions": [], "targets": LEGACY_ZEROS[0], "limits": LEGACY_ZEROS[1]}))
    pf = load_portfolio(f)
    assert all(v is None for v in pf["targets"].values()) and all(v is None for v in pf["limits"].values())
    mixed = {"targets": {"BTC": 0.3, "MSTR": 0, "income": {"value": 0, "explicit_zero": True}, "ASST": ""}}
    once = normalize_allocation(mixed)
    assert normalize_allocation(once) == once
    assert set_targets(once) == {"BTC": 0.3, "income": 0.0}


def test_api_saves_blank_as_null_and_needs_explicit_zero(tmp_path):
    pf = tmp_path / "pf.yaml"
    pf.write_text(yaml.safe_dump({"cash": 1, "positions": []}))
    c = TestClient(create_app(demo=True, portfolio_path=str(pf)))
    body = {"portfolio": {"cash": 1, "positions": [],
                          "targets": {"MSTR": None, "BTC": 0, "income": {"value": 0, "explicit_zero": True}, "ASST": 0.25},
                          "limits": {"max_single_name": "", "min_cash_pct": 0.05}}}
    assert c.put("/api/portfolio", json=body).status_code == 200
    saved = yaml.safe_load(pf.read_text())
    assert saved["targets"] == {"MSTR": None, "BTC": None, "income": {"value": 0.0, "explicit_zero": True}, "ASST": 0.25}
    assert saved["limits"] == {"max_single_name": None, "min_cash_pct": 0.05}
    got = c.get("/api/portfolio").json()["portfolio"]
    assert got["targets"]["income"] == {"value": 0.0, "explicit_zero": True} and got["targets"]["BTC"] is None
