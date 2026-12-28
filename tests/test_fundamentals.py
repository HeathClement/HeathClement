"""Treasury fundamentals: parsers, coverage math, store fallback, failure handling.
Parsers run against real SEC EDGAR responses saved in tests/fixtures/sec/real (see its README)."""
import datetime as dt
import json
import math
from pathlib import Path

import pytest
import requests

from btcterm import analytics as A
from btcterm import fundamentals as F
from btcterm.config import load_config

FX = Path(__file__).parent / "fixtures" / "sec" / "real"
TODAY = dt.date(2026, 12, 28)


def fx(name):
    text = (FX / name).read_text(encoding="utf-8")
    return json.loads(text) if name.endswith(".json") else text


# ---- parsers on real filings ----------------------------------------------

def test_companyfacts_real_mstr():
    got = F.parse_companyfacts(fx("companyfacts_mstr.json"), "now")
    assert got["debt_usd"].value == 6_715_414_000 and got["debt_usd"].as_of == "2026-09-30"
    assert got["cash_usd"].value == 2_501_456_000
    assert got["btc_holdings"].value == 847_666 and "CryptoAssetNumberOfUnits" in got["btc_holdings"].source
    assert "shares_outstanding" not in got     # Strategy doesn't tag a (single-class) share count


def test_companyfacts_real_asst_ignores_stale_share_count():
    got = F.parse_companyfacts(fx("companyfacts_asst.json"), "now")
    # the only tagged share count is from 2023; it must not be used as current
    assert "shares_outstanding" not in got
    assert got["cash_usd"].value == 285_405_000 and got["cash_usd"].as_of == "2026-09-30"
    assert "debt_usd" not in got


def test_companyfacts_schema_change_is_an_error_not_a_crash():
    with pytest.raises(F.FetchError):
        F.parse_companyfacts({"unexpected": True}, "now")
    assert F.parse_companyfacts({"facts": {"us-gaap": {"LongTermDebt": {"units": {"EUR": []}}}}}, "now") == {}
    assert F.parse_companyfacts({"facts": {"dei": "not-a-dict"}}, "now") == {}


def test_strategy_weekly_8k():
    t = fx("mstr_8k_2026-12-21.txt")
    assert F.parse_8k_btc_holdings(t) == (855_000.0, "2026-12-20")
    reserve, usd_cash, d = F.parse_8k_reserve(t, ["USD Reserve"])
    assert reserve == pytest.approx(3.66e9) and usd_cash == pytest.approx(1.08e9) and d == "2026-12-20"
    facts = F.extract_from_text("MSTR", t, "8-K", "2026-12-21", "u", "now")
    assert facts["cash_usd"].value == pytest.approx(4.74e9) and "USD Reserve" in facts["cash_usd"].note
    # money spent *from* the reserve ("$9.0 million of the USD Reserve") is not the balance
    assert F.parse_8k_reserve("used $9.0 million of the USD Reserve to fund interest", ["USD Reserve"]) is None


def test_strategy_strc_rate_8k():
    assert F.parse_rate_announcement(fx("mstr_8k_2026-12-16.txt"), ["STRC", "Stretch"]) == (pytest.approx(0.12), "2027-01-01")


def test_strive_weekly_8k_table():
    t = fx("asst_8k_2026-12-21.txt")
    w = F.parse_weekly_table(t)
    assert w["as_of"] == "2026-12-18" and w["btc_holdings"] == 44_350          # later column, not the prior week
    assert w["cash_usd"] == 422_200_000                                         # "(in thousands)" scaled
    assert w["class_a"] == 121_264_504 and w["class_b"] == 8_180_825 and w["common_total"] == 129_445_329
    assert w["preferred"] == {"SATA": 14_030_176, "SATS": 7_177_904}
    facts = F.extract_from_text("ASST", t, "8-K", "2026-12-21", "u", "now")
    assert facts["shares_outstanding"].note == "Class A 121,264,504 + Class B 8,180,825"


def test_strive_sata_rate_8k():
    assert F.parse_rate_announcement(fx("asst_8k_2026-12-15.txt"), ["SATA"]) == (pytest.approx(0.135), "2027-01-01")


def test_10q_text_real():
    m = fx("mstr_10q_2026-09-30.txt")
    principal, n = F.parse_convertible_principal(m)
    assert n == 6 and principal == pytest.approx(1.01e9 + 1.50e9 + 0.80e9 + 2.00e9 + 0.6037e9 + 0.80e9)
    assert F.parse_preferred_shares(m, ["STRC"]) == (83_900_000.0, "2026-10-25")
    assert F.parse_dividends_paid(m, ["STRF", "STRC", "STRE", "STRK", "STRD"]) == {
        "STRF": 32_099_000, "STRC": 301_874_000, "STRE": 22_048_000, "STRK": 28_041_000, "STRD": 35_061_000}
    a = fx("asst_10q_2026-09-30.txt")
    assert F.parse_balance_sheet_debt(a)[0] == 0.0 and "no debt" in F.parse_balance_sheet_debt(a)[1]
    # one series' count is never read for another ("14,030,176 shares of SATA ... and 7,003,418 shares of SATS")
    assert F.parse_preferred_shares(a, ["SATA"])[0] == 14_030_176
    assert F.parse_preferred_shares(a, ["SATS"])[0] == 7_003_418
    assert F.parse_8k_btc_holdings("nothing to see") is None
    assert F.parse_rate_announcement("no rates here", ["SATA"]) is None


# ---- fetch with a fake SEC serving the saved responses ---------------------

SAVED = {"0001193125-26-504333": "mstr_8k_2026-12-21.txt", "0001193125-26-498519": "mstr_8k_2026-12-16.txt",
         "0001050446-26-000060": "mstr_10q_2026-09-30.txt", "0001628280-26-080533": "asst_8k_2026-12-21.txt",
         "0001628280-26-079055": "asst_8k_2026-12-15.txt", "0001628280-26-071332": "asst_10q_2026-09-30.txt"}


class FakeSec:
    """Serves the saved responses by URL; other documents 404. `fail` maps URL substrings to exceptions."""

    def __init__(self, fail=None):
        self.fail = fail or {}
        self.calls = []

    def get(self, url, want_json=True):
        self.calls.append(url)
        for k, exc in self.fail.items():
            if k in url:
                raise exc
        nm = "mstr" if "1050446" in url else "asst"
        if "companyfacts" in url:
            return fx(f"companyfacts_{nm}.json")
        if "submissions" in url:
            return fx(f"submissions_{nm}.json")
        for acc, name in SAVED.items():
            if acc.replace("-", "") in url:
                return fx(name)
        raise F.FetchError(f"HTTP 404 for {url}")


def test_fetch_issuer_end_to_end_asst():
    facts, errors = F.fetch_issuer("ASST", FakeSec())
    v = {k: f.value for k, f in facts.items()}
    assert v["btc_holdings"] == 44_350 and facts["btc_holdings"].as_of == "2026-12-18"   # weekly 8-K beats the 10-Q
    assert v["cash_usd"] == 422_200_000 and facts["cash_usd"].as_of == "2026-12-18"
    assert v["shares_outstanding"] == 129_445_329
    assert v["pref_shares:SATA"] == 14_030_176 and v["pref_shares:SATS"] == 7_177_904   # 8-K (Dec 18) beats 10-Q (Oct 30)
    assert v["rate:SATA"] == pytest.approx(0.135) and facts["rate:SATA"].as_of == "2027-01-01"
    assert v["debt_usd"] == 0.0 and "no debt" in facts["debt_usd"].note
    assert "archives" in facts["btc_holdings"].url.lower()
    assert any("404" in e for e in errors)  # unsaved documents are reported, the rest still parsed


def test_fetch_issuer_end_to_end_mstr():
    facts, errors = F.fetch_issuer("MSTR", FakeSec())
    v = {k: f.value for k, f in facts.items()}
    assert v["btc_holdings"] == 855_000 and facts["btc_holdings"].as_of == "2026-12-20"
    assert v["reserve_usd"] == pytest.approx(3.66e9) and v["cash_usd"] == pytest.approx(4.74e9)
    assert v["debt_usd"] == pytest.approx(6.7137e9) and "principal" in facts["debt_usd"].note  # principal beats book value
    assert v["pref_shares:STRC"] == 83_900_000 and v["rate:STRC"] == pytest.approx(0.12)
    assert v["pref_divs_q:STRE"] == 22_048_000


def test_one_failing_document_or_endpoint_does_not_stop_the_rest():
    facts, errors = F.fetch_issuer("ASST", FakeSec(fail={"companyfacts": F.FetchError("timed out: companyfacts")}))
    assert facts["btc_holdings"].value == 44_350
    assert any("companyfacts" in e and "timed out" in e for e in errors)
    facts, errors = F.fetch_issuer("ASST", FakeSec(fail={"submissions": F.FetchError("timed out")}))
    assert facts["cash_usd"].value == 285_405_000 and "btc_holdings" not in facts   # 10-Q values only
    assert any("BTC holdings not found" in e for e in errors)


def test_resolve_real_strategy_preferreds():
    store_facts, _ = F.fetch_issuer("MSTR", FakeSec())
    store = F.FundamentalsStore(Path("/nonexistent/never-written.json"))
    store.data = {"issuers": {}}
    store.merge("MSTR", store_facts)
    r = F.resolve("MSTR", load_config(), store)
    s = r["series"]
    assert s["STRC"]["notional"] == pytest.approx(8.39e9) and not s["STRC"]["derived"]
    assert s["STRF"]["derived"] and s["STRF"]["notional"] == pytest.approx(32_099_000 * 4 / 0.10)
    assert s["STRK"]["notional"] == pytest.approx(28_041_000 * 4 / 0.08)
    assert r["extra_series"]["STRE"]["notional"] == pytest.approx(22_048_000 * 4 / 0.10)
    total = r["preferred_notional_usd"]
    assert total.value == pytest.approx(sum(v["notional"] for v in s.values()) + r["extra_series"]["STRE"]["notional"])
    assert "STRE" in total.note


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
    assert store.facts("ASST")["btc_holdings"].value == 44_350
    # next run: SEC down (timeouts everywhere) -> nothing is lost, errors recorded
    res = store.refresh(lambda: FakeSec(fail={"sec.gov": F.FetchError("timed out")}), syms=("ASST",))
    assert res["errors"] and store.facts("ASST")["btc_holdings"].value == 44_350
    # and a broken parser can't wipe data either
    monkeypatch.setattr(F, "fetch_issuer", lambda *a, **k: (_ for _ in ()).throw(KeyError("schema")))
    res = store.refresh(lambda: FakeSec(), syms=("ASST",))
    assert any("KeyError" in e for e in res["errors"]) and store.facts("ASST")["btc_holdings"].value == 44_350
    # reload from disk; ages are computed from each field's own date
    r = F.resolve("ASST", load_config(), F.FundamentalsStore(tmp_path / "f.json"))
    st = {f["field"]: f for f in F.stale_fields("ASST", r, dt.date(2026, 12, 22))}
    assert "btc_holdings" not in st                          # holdings dated Dec 18: 4 days old is fine
    st = {f["field"]: f for f in F.stale_fields("ASST", r, dt.date(2026, 12, 28))}
    assert st["btc_holdings"]["age"] == 10 and st["btc_holdings"]["source"].startswith("SEC 8-K")  # > 7 days
    st = {f["field"]: f for f in F.stale_fields("ASST", r, dt.date(2027, 3, 1))}
    assert st["debt_usd"]["age"] > 100                       # balance sheet (Sep 30) older than 100 days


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
