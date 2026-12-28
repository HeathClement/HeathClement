"""Treasury fundamentals: parsers, coverage math, store fallback, failure handling.
SEC responses come from tests/fixtures/sec (synthetic, modelled on the SEC's formats; see its README)."""
import datetime as dt
import json
import math
from pathlib import Path

import pytest
import requests

from btcterm import analytics as A
from btcterm import fundamentals as F
from btcterm.config import load_config

FX = Path(__file__).parent / "fixtures" / "sec"
TODAY = dt.date(2026, 12, 17)


def fx(name):
    text = (FX / name).read_text(encoding="utf-8")
    return json.loads(text) if name.endswith(".json") else text


# ---- parsers -------------------------------------------------------------

def test_companyfacts_latest_values_and_share_classes():
    got = F.parse_companyfacts(fx("companyfacts_asst.json"), "now")
    sh = got["shares_outstanding"]
    assert sh.value == 1_000_000_000 and sh.as_of == "2026-11-07"   # Class A + Class B on the latest cover page
    assert "2 share classes" in sh.note
    assert got["debt_usd"].value == 120_000_000 and got["debt_usd"].as_of == "2026-09-30"
    assert "book" in got["debt_usd"].note
    assert got["cash_usd"].value == 85_000_000                     # duplicate rows counted once
    assert got["cash_usd"].source.startswith("SEC 10-Q")


def test_companyfacts_schema_change_is_an_error_not_a_crash():
    with pytest.raises(F.FetchError):
        F.parse_companyfacts({"unexpected": True}, "now")
    assert F.parse_companyfacts({"facts": {"us-gaap": {"LongTermDebt": {"units": {"EUR": []}}}}}, "now") == {}
    assert F.parse_companyfacts({"facts": {"dei": "not-a-dict"}}, "now") == {}


def test_8k_parsers():
    t = F.html_to_text(fx("8k_asst_20261208.htm"))
    assert F.parse_8k_btc_holdings(t) == (44210.0, "2026-12-07")
    assert F.parse_8k_reserve(t, ["dividend reserve"]) == pytest.approx(50e6)
    assert F.parse_rate_announcement(t, ["SATA"]) == (pytest.approx(0.13), "2026-12-16")
    m = F.html_to_text(fx("8k_mstr_weekly.htm"))
    assert F.parse_8k_btc_holdings(m) == (853500.0, "2026-12-14")
    assert F.parse_8k_reserve(m, ["USD Reserve"]) == pytest.approx(3.68e9)
    assert F.parse_rate_announcement(m, ["STRC", "Stretch"]) == (pytest.approx(0.12), "2027-01-01")
    tbl = F.html_to_text(fx("table_style_8k.htm"))
    assert F.parse_8k_btc_holdings(tbl) == (853500.0, None)
    q = F.html_to_text(fx("10q_asst_20260930.htm"))
    assert F.parse_preferred_shares(q, ["SATA"]) == 2_500_000
    assert F.parse_preferred_shares(q, ["SATS"]) == 1_200_000
    assert F.parse_8k_btc_holdings("nothing to see") is None
    assert F.parse_rate_announcement("no rates here", ["SATA"]) is None


# ---- fetch with a fake SEC -----------------------------------------------

class FakeSec:
    """Serves fixtures by URL; `fail` maps URL substrings to exceptions."""

    def __init__(self, fail=None):
        self.fail = fail or {}
        self.calls = []

    def get(self, url, want_json=True):
        self.calls.append(url)
        for k, exc in self.fail.items():
            if k in url:
                raise exc
        if "companyfacts" in url:
            return fx("companyfacts_asst.json")
        if "submissions" in url:
            return fx("submissions_asst.json")
        name = {"asst-20261208.htm": "8k_asst_20261208.htm", "asst-20261201.htm": "8k_asst_20261201.htm",
                "asst-20260930.htm": "10q_asst_20260930.htm"}.get(url.rsplit("/", 1)[-1])
        if not name:
            raise F.FetchError(f"HTTP 404 for {url}")
        return fx(name)


def test_fetch_issuer_end_to_end():
    facts, errors = F.fetch_issuer("ASST", FakeSec())
    assert facts["btc_holdings"].value == 44210 and facts["btc_holdings"].as_of == "2026-12-07"  # newest 8-K wins
    assert "archives" in facts["btc_holdings"].url.lower() and "0001628280260900" in facts["btc_holdings"].url
    assert facts["pref_shares:SATA"].value == 2_500_000 and facts["pref_shares:SATS"].value == 1_200_000
    assert facts["rate:SATA"].value == pytest.approx(0.13) and facts["rate:SATA"].as_of == "2026-12-16"
    assert facts["reserve_usd"].value == pytest.approx(50e6)
    assert any("404" in e for e in errors)  # the one missing document is reported, the rest still parsed


def test_one_failing_document_or_endpoint_does_not_stop_the_rest():
    facts, errors = F.fetch_issuer("ASST", FakeSec(fail={"companyfacts": F.FetchError("timed out: companyfacts")}))
    assert "debt_usd" not in facts and facts["btc_holdings"].value == 44210
    assert any("companyfacts" in e and "timed out" in e for e in errors)
    facts, errors = F.fetch_issuer("ASST", FakeSec(fail={"submissions": F.FetchError("timed out")}))
    assert facts["debt_usd"].value == 120e6 and "btc_holdings" not in facts
    assert any("BTC holdings not found" in e for e in errors)


# ---- SEC client: identification, throttling, timeouts --------------------

class FakeResp:
    def __init__(self, status, data=None):
        self.status_code, self._data, self.text = status, data, json.dumps(data)

    def json(self):
        if self._data is None:
            raise ValueError
        return self._data


class FakeSession:
    def __init__(self, script):
        self.script, self.headers = list(script), []

    def get(self, url, headers=None, timeout=None):
        self.headers.append(headers)
        nxt = self.script.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def test_sec_client_requires_contact_and_handles_failures(monkeypatch):
    monkeypatch.setattr(F.time, "sleep", lambda s: None)
    with pytest.raises(F.FetchError, match="contact email"):
        F.SecClient("btcterm")
    s = FakeSession([FakeResp(429), FakeResp(200, {"ok": 1})])
    c = F.SecClient("Jane Doe jane@example.com", session=s)
    assert c.get("https://data.sec.gov/x") == {"ok": 1}            # retried after a 429
    assert s.headers[0]["User-Agent"] == "Jane Doe jane@example.com"
    c = F.SecClient("Jane Doe jane@example.com", session=FakeSession([requests.Timeout()] * 3))
    with pytest.raises(F.FetchError, match="timed out"):
        c.get("https://data.sec.gov/x")
    c = F.SecClient("Jane Doe jane@example.com", session=FakeSession([FakeResp(403)]))
    with pytest.raises(F.FetchError, match="403"):
        c.get("https://data.sec.gov/x")
    c = F.SecClient("Jane Doe jane@example.com", session=FakeSession([FakeResp(200, None)]))
    with pytest.raises(F.FetchError, match="not JSON"):
        c.get("https://data.sec.gov/x")


# ---- coverage math (hand-calculated) -------------------------------------

def test_coverage_math_by_hand():
    # BTC NAV 100, debt 20, preferreds 30, cash 6, reserve 2, preferred dividends 4/yr
    c = A.coverage(100, 20, 30, cash=6, reserve=2, annual_divs=4, reserve_in_cash=False)
    assert c["btc_coverage"] == pytest.approx(100 / 50)          # 2.0x
    assert c["pref_coverage_after_debt"] == pytest.approx(80 / 30)  # 2.667x
    assert c["dividend_coverage_years"] == pytest.approx(8 / 4)  # 2.0 years
    # reserve held inside cash isn't counted twice
    assert A.coverage(100, 20, 30, 6, 2, 4, reserve_in_cash=True)["dividend_coverage_years"] == pytest.approx(1.5)
    # missing inputs stay missing (never treated as 0)
    m = A.coverage(100, float("nan"), 30)
    assert math.isnan(m["btc_coverage"]) and math.isnan(m["pref_coverage_after_debt"])


def _facts(**kw):
    out = {k: (F.Fact(v, "2026-12-15", "test") if v is not None else None) for k, v in kw.items()}
    out.setdefault("series", {})
    out.setdefault("reserve_in_cash", True)
    return out


def test_treasury_metrics_ev_mnav_and_stress():
    # 1,000 BTC at $100k = $100M NAV; 1M shares at $150 = $150M cap; debt 30M, pref 30M, cash 10M
    r = _facts(btc_holdings=1000, shares_outstanding=1e6, debt_usd=30e6, preferred_notional_usd=30e6,
               cash_usd=10e6, reserve_usd=None, annual_preferred_dividends_usd=3e6)
    t = A.treasury_metrics("X", {}, {"price": 150.0}, 100_000, r, TODAY)
    assert t.mnav == pytest.approx(1.5)
    assert t.ev_mnav == pytest.approx((150e6 + 30e6 + 30e6 - 10e6) / 100e6)   # 2.0
    assert t.btc_coverage == pytest.approx(100 / 60)
    assert t.pref_coverage_after_debt == pytest.approx(70 / 30)
    assert t.dividend_coverage_years == pytest.approx(10 / 3)
    rows = {round(s["btc_move"], 2): s for s in t.stress}
    assert rows[-0.5]["btc_coverage"] == pytest.approx(50 / 60)               # 0.83x -> flagged
    assert rows[-0.35]["pref_coverage_after_debt"] == pytest.approx((65 - 30) / 30)
    assert t.stress_flag is True
    ok = A.treasury_metrics("X", {}, {"price": 150.0}, 100_000,
                            _facts(btc_holdings=1000, shares_outstanding=1e6, debt_usd=5e6,
                                   preferred_notional_usd=5e6, cash_usd=0), TODAY)
    assert ok.stress_flag is False


def test_missing_inputs_are_reported_not_zeroed():
    r = _facts(btc_holdings=1000, shares_outstanding=1e6, debt_usd=None, preferred_notional_usd=30e6, cash_usd=None)
    t = A.treasury_metrics("X", {}, {"price": 150.0}, 100_000, r, TODAY)
    assert math.isnan(t.btc_coverage) and math.isnan(t.ev_mnav)
    assert any("need debt" in n for n in t.notes)
    assert any(f["field"] == "debt_usd" and f["missing"] for f in t.stale_fields)


# ---- store: last good value survives failures; staleness from field dates

def test_store_keeps_last_good_values_and_flags_staleness(tmp_path, monkeypatch):
    store = F.FundamentalsStore(tmp_path / "f.json")
    store.refresh(lambda: FakeSec(), syms=("ASST",))
    assert store.facts("ASST")["btc_holdings"].value == 44210
    # next run: SEC down (timeouts everywhere) -> nothing is lost, errors recorded
    res = store.refresh(lambda: FakeSec(fail={"sec.gov": F.FetchError("timed out")}), syms=("ASST",))
    assert res["errors"] and store.facts("ASST")["btc_holdings"].value == 44210
    # and a broken parser can't wipe data either
    monkeypatch.setattr(F, "fetch_issuer", lambda *a, **k: (_ for _ in ()).throw(KeyError("schema")))
    res = store.refresh(lambda: FakeSec(), syms=("ASST",))
    assert any("KeyError" in e for e in res["errors"]) and store.facts("ASST")["btc_holdings"].value == 44210
    # reload from disk; ages are computed from each field's own date
    store2 = F.FundamentalsStore(tmp_path / "f.json")
    cfg = load_config()
    r = F.resolve("ASST", cfg, store2)
    st = {f["field"]: f for f in F.stale_fields("ASST", r, dt.date(2026, 12, 12))}
    assert "btc_holdings" not in st                          # holdings dated Dec 7: 5 days old is fine
    st = {f["field"]: f for f in F.stale_fields("ASST", r, dt.date(2026, 12, 20))}
    assert st["btc_holdings"]["age"] == 13 and st["btc_holdings"]["source"].startswith("SEC 8-K")  # > 7 days
    st = {f["field"]: f for f in F.stale_fields("ASST", r, dt.date(2027, 3, 15))}
    assert st["debt_usd"]["age"] > 100                      # balance sheet older than 100 days


def test_sec_unconfigured_is_reported_and_harmless(tmp_path):
    store = F.FundamentalsStore(tmp_path / "f.json")
    res = store.refresh(lambda: F.SecClient(""), syms=("ASST",))
    assert any("contact email" in e for e in res["errors"]) and store.data["last_run"]


# ---- resolution order, series math, issuer-specific coverage in moves ----

def test_override_beats_fetched_beats_config(tmp_path):
    store = F.FundamentalsStore(tmp_path / "f.json")
    store.merge("ASST", {"debt_usd": F.Fact(120e6, "2026-09-30", "SEC 10-Q"),
                         "pref_shares:SATA": F.Fact(2.5e6, "2026-11-12", "SEC 10-Q"),
                         "pref_shares:SATS": F.Fact(1.2e6, "2026-11-12", "SEC 10-Q"),
                         "rate:SATA": F.Fact(0.13, "2026-12-16", "SEC 8-K")})
    cfg = load_config()
    cfg.raw["instruments"]["ASST"]["overrides"] = {"debt_usd": {"value": 150e6, "as_of": "2026-12-01", "note": "from 10-Q p.14"}}
    r = F.resolve("ASST", cfg, store)
    assert r["debt_usd"].value == 150e6 and r["debt_usd"].manual and "p.14" in r["debt_usd"].note
    assert r["btc_holdings"].source == "config (manual)"      # nothing fetched -> the config value, labelled manual
    assert r["series"]["SATA"]["notional"] == 250e6 and r["series"]["SATS"]["notional"] == 120e6
    assert r["preferred_notional_usd"].value == 370e6
    sats_rate = cfg.inst("SATS")["rate"]
    assert r["annual_preferred_dividends_usd"].value == pytest.approx(250e6 * 0.13 + 120e6 * sats_rate)


def test_moves_use_each_issuers_own_coverage(tmp_path):
    from btcterm.data import DemoProvider
    from btcterm.engine import build_snapshot
    from btcterm.moves import suggest_moves
    cfg = load_config()
    store = F.FundamentalsStore(tmp_path / "f.json")
    # Strive thinly covered, Strategy not known
    store.merge("ASST", {"btc_holdings": F.Fact(44210, "2026-12-07", "SEC 8-K"),
                         "debt_usd": F.Fact(2.0e9, "2026-09-30", "SEC 10-Q"),
                         "pref_shares:SATA": F.Fact(1.0e7, "2026-11-12", "SEC 10-Q"),
                         "pref_shares:SATS": F.Fact(5.0e6, "2026-11-12", "SEC 10-Q")})
    p = DemoProvider(cfg, today=TODAY)
    snap = build_snapshot(p, cfg, today=TODAY, store=store)
    sata = next(x for x in snap.prefs if x.symbol == "SATA")
    t = snap.treasury["ASST"]
    assert sata.issuer_btc_coverage == pytest.approx(t.btc_coverage) and t.btc_coverage < 2
    strf = next(x for x in snap.prefs if x.symbol == "STRF")
    assert math.isnan(strf.issuer_btc_coverage)               # Strategy's debt/pref unknown: not borrowed from Strive
    moves = {m.id: m for m in suggest_moves(snap, cfg)}
    for mid in ("buy-sata", "buy-sats"):
        if mid in moves:
            assert "Invalidation already hit" in " ".join(moves[mid].risks)
            assert f"now {t.btc_coverage:.1f}x" in moves[mid].invalidation
    for mid in ("buy-strc", "buy-strf"):
        if mid in moves:
            assert "can't check yet" in moves[mid].invalidation
    assert any(s[0].startswith("MSTR ") for s in snap.stale)  # Strategy's missing balance sheet is flagged
