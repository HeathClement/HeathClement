"""Treasury fundamentals for the bitcoin treasury issuers (MSTR, ASST), fetched
on a schedule with per-field provenance.

Each field is a `Fact`: value, the date it applies to (`as_of`), where it came
from (`source`), when it was fetched, and whether it's a manual entry.

Sources, in the order they're used:
  1. Manual overrides in config (`instruments.<SYM>.overrides`), always labelled manual.
  2. SEC EDGAR (data.sec.gov submissions + XBRL companyfacts; recent 8-K/10-Q text):
     shares outstanding, debt, cash from the latest 10-Q/10-K; BTC holdings, USD/dividend
     reserve, preferred shares by series and variable-rate announcements from 8-Ks.
  3. The hand-typed values already in config (labelled "config (manual)") as a last resort.

Issuer dashboards (strategy.com, strive.com/treasury) and public trackers aren't used
yet: they publish no documented machine-readable endpoint.

A failed fetch never erases data: the last good value is kept and reported as stale
with its age. A value that was never found stays missing (None), never 0.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import math
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

import requests

from . import era as _era  # for the ~/.btcterm home folder

PAR = 100.0

# CIKs from the issuers' own EDGAR filing paths (Archives/edgar/data/<cik>/...).
ISSUERS: dict[str, dict] = {
    "MSTR": {
        "cik": "1050446", "name": "Strategy Inc",
        "preferreds": {
            "STRF": ["STRF", "Strife"],
            "STRC": ["STRC", "Stretch"],
            "STRK": ["STRK", "Strike"],
            "STRD": ["STRD", "Stride"],
        },
        "variable": ["STRC"],
        "reserve_words": ["USD Reserve"],
        # Senior claims that aren't tracked as instruments here, with their coupon for deriving notional
        "extra_series": {"STRE": 0.10},
    },
    "ASST": {
        "cik": "1920406", "name": "Strive, Inc.",
        "preferreds": {
            "SATA": ["SATA", "Variable Rate Series A"],
            "SATS": ["SATS"],
        },
        "variable": ["SATA"],
        "reserve_words": ["dividend reserve", "SATA reserve", "cash reserve"],
        "extra_series": {},
    },
}

BTC_MAX_AGE_DAYS = 7
BALANCE_MAX_AGE_DAYS = 100
BALANCE_FIELDS = ("shares_outstanding", "debt_usd", "cash_usd", "preferred_notional_usd")

SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik10}.json"
COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class Fact:
    value: Any
    as_of: str | None          # date the value applies to (YYYY-MM-DD)
    source: str                # human-readable source, e.g. "SEC 10-Q (2026-09-30)"
    fetched_at: str | None = None
    manual: bool = False
    note: str = ""
    url: str = ""

    def age_days(self, today: dt.date | None = None) -> int | None:
        if not self.as_of:
            return None
        try:
            return ((today or dt.date.today()) - dt.date.fromisoformat(self.as_of[:10])).days
        except ValueError:
            return None

    @staticmethod
    def from_dict(d: dict) -> "Fact":
        return Fact(value=d.get("value"), as_of=d.get("as_of"), source=str(d.get("source") or ""),
                    fetched_at=d.get("fetched_at"), manual=bool(d.get("manual")),
                    note=str(d.get("note") or ""), url=str(d.get("url") or ""))


class FetchError(Exception):
    pass


# ---------------------------------------------------------------------------
# SEC client: identifies itself and stays under the SEC's 10 requests/second
# ---------------------------------------------------------------------------

class SecClient:
    MIN_INTERVAL = 0.15  # ~6.7 requests/second, comfortably under the SEC's 10/s cap

    def __init__(self, user_agent: str, session: requests.Session | None = None, timeout: float = 20):
        if not user_agent or "@" not in user_agent:
            raise FetchError("The SEC requires a User-Agent with a contact email. Set it in Settings → Data sources "
                             "(e.g. 'Jane Doe jane@example.com').")
        self.ua = user_agent
        self.http = session or requests.Session()
        self.timeout = timeout
        self._last = 0.0
        self._lock = threading.Lock()

    def get(self, url: str, want_json: bool = True):
        for attempt in range(3):
            with self._lock:
                wait = self.MIN_INTERVAL - (time.monotonic() - self._last)
                if wait > 0:
                    time.sleep(wait)
                self._last = time.monotonic()
            try:
                r = self.http.get(url, headers={"User-Agent": self.ua, "Accept-Encoding": "gzip, deflate"},
                                  timeout=self.timeout)
            except requests.Timeout:
                if attempt == 2:
                    raise FetchError(f"timed out: {url}")
                continue
            except requests.RequestException as e:
                raise FetchError(f"network error for {url}: {e}")
            if r.status_code in (429, 503):  # throttled: back off and retry
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 403:
                raise FetchError(f"SEC refused the request (403). Check the User-Agent contact: {url}")
            if r.status_code >= 400:
                raise FetchError(f"HTTP {r.status_code} for {url}")
            if not want_json:
                return r.text
            try:
                return r.json()
            except ValueError:
                raise FetchError(f"not JSON: {url}")
        raise FetchError(f"gave up after retries: {url}")


# ---------------------------------------------------------------------------
# Parsers (pure functions: tested against saved responses)
# ---------------------------------------------------------------------------

def _latest_fact(facts: dict, taxonomy: str, concepts: list[str], unit: str,
                 forms=("10-Q", "10-K", "10-Q/A", "10-K/A")) -> tuple[float, str, str, str] | None:
    """Most recent (value, end date, form, accession) across candidate concepts.
    When several entries share the latest end date in one filing (e.g. share classes), they're summed."""
    best = None
    for c in concepts:
        try:
            rows = facts["facts"][taxonomy][c]["units"][unit]
        except (KeyError, TypeError):
            continue
        if not isinstance(rows, list):
            continue
        rows = [r for r in rows if isinstance(r, dict) and r.get("form") in forms and "val" in r and "end" in r]
        if not rows:
            continue
        end = max(r["end"] for r in rows)
        latest = [r for r in rows if r["end"] == end]
        filed = max(r.get("filed", "") for r in latest)
        latest = [r for r in latest if r.get("filed", "") == filed]
        # identical duplicates (same value repeated) count once; different values in one filing are summed
        vals = sorted({float(r["val"]) for r in latest})
        val = sum(vals) if len(vals) > 1 and c in SUMMABLE else float(latest[0]["val"])
        cand = (val, end, latest[0].get("form", ""), latest[0].get("accn", ""), c, len(vals))
        if best is None or cand[1] > best[1]:
            best = cand
    return best


SUMMABLE = {"EntityCommonStockSharesOutstanding", "CommonStockSharesOutstanding"}


def _newest_end(facts: dict) -> str | None:
    """Latest period end the company reported in any 10-Q/10-K fact."""
    best = None
    root = facts.get("facts") if isinstance(facts, dict) else None
    for tax in ("us-gaap", "dei"):
        concepts = root.get(tax) if isinstance(root, dict) else None
        if not isinstance(concepts, dict):
            continue
        for concept in concepts.values():
            units = concept.get("units") if isinstance(concept, dict) else None
            if not isinstance(units, dict):
                continue
            for rows in units.values():
                for r in rows if isinstance(rows, list) else []:
                    if isinstance(r, dict) and str(r.get("form", "")).startswith("10-") and r.get("end"):
                        if best is None or r["end"] > best:
                            best = r["end"]
    return best

DEBT_CONCEPTS = ["LongTermDebt", "ConvertibleDebtNoncurrent", "ConvertibleNotesPayable",
                 "LongTermDebtNoncurrent", "DebtInstrumentCarryingAmount"]
CASH_CONCEPTS = ["CashAndCashEquivalentsAtCarryingValue",
                 "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"]
SHARE_CONCEPTS = [("dei", "EntityCommonStockSharesOutstanding"), ("us-gaap", "CommonStockSharesOutstanding")]


def parse_companyfacts(facts: dict, fetched_at: str, max_lag_days: int = 200) -> dict[str, Fact]:
    """Shares, debt, cash (and BTC units, as a quarterly backstop) from the latest 10-Q/10-K.

    A concept whose latest value is far older than the company's latest report is skipped: e.g. a
    share count last tagged in 2023 (multi-class issuers often stop tagging it) isn't 'current'."""
    if not isinstance(facts, dict) or "facts" not in facts:
        raise FetchError("companyfacts response has no 'facts' (format changed?)")
    out: dict[str, Fact] = {}
    newest = _newest_end(facts)

    def fresh(end: str) -> bool:
        if not newest:
            return True
        try:
            return (dt.date.fromisoformat(newest) - dt.date.fromisoformat(end)).days <= max_lag_days
        except ValueError:
            return False

    for tax, concept in SHARE_CONCEPTS:
        got = _latest_fact(facts, tax, [concept], "shares")
        if got and fresh(got[1]):
            val, end, form, accn, c, n = got
            out["shares_outstanding"] = Fact(val, end, f"SEC {form} cover page ({c})", fetched_at,
                                             note=f"sum of {n} share classes" if n > 1 else "")
            break
    got = _latest_fact(facts, "us-gaap", ["CryptoAssetNumberOfUnits"], "Bitcoin")
    if got and fresh(got[1]):
        out["btc_holdings"] = Fact(got[0], got[1], f"SEC {got[2]} (CryptoAssetNumberOfUnits)", fetched_at,
                                   note="quarter-end figure; weekly 8-Ks are newer when available")
    got = _latest_fact(facts, "us-gaap", DEBT_CONCEPTS, "USD")
    if got and fresh(got[1]):
        val, end, form, accn, c, _ = got
        out["debt_usd"] = Fact(val, end, f"SEC {form} ({c})", fetched_at,
                               note="book (carrying) value; convertible notes' principal can be higher")
    got = _latest_fact(facts, "us-gaap", CASH_CONCEPTS, "USD")
    if got and fresh(got[1]):
        val, end, form, accn, c, _ = got
        out["cash_usd"] = Fact(val, end, f"SEC {form} ({c})", fetched_at)
    return out


_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def html_to_text(doc: str) -> str:
    doc = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", doc)
    doc = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|td|th|h\d)>", "\n", doc)
    return _WS.sub(" ", html.unescape(_TAG.sub(" ", doc))).strip()


_NUM = r"(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)"
_MONTHS = ("January|February|March|April|May|June|July|August|September|October|November|December")
_DATE = rf"((?:{_MONTHS})\s+\d{{1,2}},\s+\d{{4}})"


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def _iso(date_text: str) -> str | None:
    try:
        return dt.datetime.strptime(date_text.replace("  ", " "), "%B %d, %Y").date().isoformat()
    except ValueError:
        return None


def _scale(n: float, word: str | None) -> float:
    return n * {"billion": 1e9, "million": 1e6, "thousand": 1e3}.get((word or "").lower(), 1.0)


def parse_8k_btc_holdings(text: str) -> tuple[float, str | None] | None:
    """BTC holdings and their date from an 8-K. Handles 'As of <date>, <co> held <n> bitcoins' and
    Strategy's weekly table ('As of <date> ... Aggregate BTC Holdings ... <row of values>')."""
    m = re.search(rf"[Aa]s of {_DATE},?\s+(?:the Company|[A-Z][\w.,& ]{{1,40}}?)\s+(?:held|holds|owned)\s+"
                  rf"(?:an aggregate of\s+|approximately\s+|a total of\s+)?{_NUM}\s+(?:bitcoins?|BTC)", text)
    if m:
        return _num(m.group(2)), _iso(m.group(1))
    # Table layout: the holdings figure is the largest plain (non-$) thousands-separated number in the row.
    m = re.search(r"(?:[Aa]ggregate|[Tt]otal)\s+(?:BTC|[Bb]itcoin)\s+[Hh]oldings", text)
    if m:
        window = text[m.end(): m.end() + 400]
        nums = [_num(x.group(1)) for x in re.finditer(r"(?<![$\d,.])(\d{1,3}(?:,\d{3})+)(?![\d,]*\s*(?:million|billion))", window)
                if not re.search(r"\$\s*$", window[:x.start()])]
        if nums:
            d = re.findall(rf"[Aa]s of {_DATE}", text[max(0, m.start() - 400): m.start()])
            return max(nums), (_iso(d[-1]) if d else None)
    return None


def parse_weekly_table(text: str) -> dict:
    """Strive-style weekly update: 'As of <d1> As of <d2> Change' followed by rows of
    '<label> <value at d1> <value at d2> <change>'. Returns values at the later date."""
    m = re.search(rf"[Aa]s of {_DATE}\s+[Aa]s of {_DATE}\s+Change", text)
    if not m:
        return {}
    as_of = _iso(m.group(2))
    body = text[m.end(): m.end() + 3000]
    val = r"\$?\s*\(?([\d,]+(?:\.\d+)?)\)?"

    def row(label: str, thousands: bool = False):
        r = re.search(rf"{label}[^$\d]{{0,40}}?{val}\s+{val}", body)
        if not r:
            return None
        v = _num(r.group(2))
        return v * 1000 if thousands else v

    out = {"as_of": as_of}
    rows = {
        "cash_usd": (r"Cash and cash equivalents \(in thousands\)", True),
        "btc_holdings": (r"Bitcoin held", False),
        "class_a": (r"Class A common stock", False),
        "class_b": (r"Class B common stock", False),
        "common_total": (r"Effective Common Shares Outstanding(?: \(\d\))?", False),
        "strc_held_fair_value": (r"Fair value of STRC Stock \(in thousands\)", True),
    }
    for k, (lab, th) in rows.items():
        v = row(lab, th)
        if v is not None:
            out[k] = v
    for series in re.findall(r"\b([A-Z]{3,5}) Stock\s+[\d,]{4,}\s+[\d,]{4,}", body):
        v = row(rf"{series} Stock")
        if v is not None:
            out.setdefault("preferred", {})[series] = v
    return out


def parse_8k_reserve(text: str, words: list[str]) -> tuple[float, float | None, str | None] | None:
    """(reserve, other cash or None, as-of date or None).
    Strategy: 'As of <d>, the balances of the USD Reserve and USD Cash were $X billion and $Y billion'.
    Generic: '<reserve words> (was|is|of|totaled) $X <scale>' (the word must come before the amount,
    so '$9.0 million of the USD Reserve' (money spent from it) isn't mistaken for the balance)."""
    m = re.search(rf"[Aa]s of {_DATE},?\s+the balances? of the USD Reserve and USD Cash were\s+\$\s?{_NUM}\s*(billion|million)?"
                  rf"\s+and\s+\$\s?{_NUM}\s*(billion|million)?", text)
    if m:
        return _scale(_num(m.group(2)), m.group(3)), _scale(_num(m.group(4)), m.group(5)), _iso(m.group(1))
    for w in words:
        m = re.search(rf"{re.escape(w)}\W{{0,4}}\s+(?:balance\s+)?(?:was|is|of|totaled|stood at|equal to)\s+(?:approximately\s+)?"
                      rf"\$\s?{_NUM}\s*(billion|million|thousand)?", text, re.I)
        if m:
            return _scale(_num(m.group(1)), m.group(2)), None, None
    return None


def parse_rate_announcement(text: str, names: list[str]) -> tuple[float, str | None] | None:
    """A variable-rate reset, e.g.
    '...dividend rate per annum on ... ("SATA") to 13.50%, effective for periods commencing on or after January 1, 2027'
    '...rate per annum on ... ("STRC") for dividends with record dates from January 1, 2027 ... at 12.00%'."""
    date_pat = (rf"(?:record dates? from|commencing(?: on or after| on)?|beginning(?: on)?|effective(?: as of| on)?|"
                rf"starting(?: on)?|on or after)\s+{_DATE}")
    for n in names:
        for m in re.finditer(rf"\b{re.escape(n)}\b", text):
            start = max(0, m.start() - 300)
            window = text[start: m.start() + 500]
            if not re.search(r"dividend rate|rate per annum", window, re.I):
                continue
            r = re.search(r"(?:rate[^%]{0,260}?\b(?:to|at|of|be)\s+)(\d{1,2}(?:\.\d{1,3})?)\s?%", text[m.start() - 200 if m.start() > 200 else 0: m.start() + 500], re.I)
            if r:
                d = re.search(date_pat, window, re.I)
                return float(r.group(1)) / 100, (_iso(d.group(1)) if d else None)
    return None


def parse_preferred_shares(text: str, names: list[str]) -> tuple[float, str | None] | None:
    """(shares, as-of date or None) for one series, from sentences like
    '14,030,176 shares of SATA Stock ... and 7,003,418 shares of SATS Stock outstanding'
    'As of October 25, 2026 ... there were approximately 83.9 million shares of STRC Stock outstanding'.
    Each 'N shares of <name> Stock' is matched on its own, so one series' count is never read for another."""
    for n in names:
        for m in re.finditer(rf"(?:approximately\s+)?{_NUM}(\s+million)?\s+shares\s+of\s+(?:our\s+|the\s+|its\s+|the Company['’]s\s+)?"
                             rf"((?:[^.;]|\.(?=\d)){{0,100}}?)\b(?:Stock|stock)\b", text):
            label = m.group(3)
            if not re.search(rf"\b{re.escape(n)}\b", label) or re.search(r"\bshares of\b", label):
                continue
            # "outstanding" must appear in the same sentence (decimals like "13.00 %" don't end it)
            tail = re.match(r"(?:[^.]|\.(?=\s?\d))*", text[m.end(): m.end() + 250]).group(0)
            if not re.search(r"outstanding", text[m.start(): m.end()] + tail, re.I):
                continue
            v = _num(m.group(1)) * (1e6 if m.group(2) else 1)
            d = re.findall(rf"[Aa]s of {_DATE}", text[max(0, m.start() - 300): m.start()])
            return v, (_iso(d[-1]) if d else None)
    return None


def parse_convertible_principal(text: str) -> tuple[float, int] | None:
    """Total principal of the convertible notes listed as outstanding (Strategy's 10-Q wording:
    'the following convertible notes were outstanding ...: $ 1.01 billion aggregate principal amount of ...')."""
    m = re.search(r"following convertible notes were outstanding", text, re.I)
    if not m:
        return None
    section = text[m.end(): m.end() + 2500]
    stop = re.search(r"\bAdditionally\b|\bpreviously issued\b|\bEach of the Convertible Notes\b", section)
    section = section[: stop.start()] if stop else section
    amounts = [_scale(_num(a), w) for a, w in re.findall(rf"\$\s?{_NUM}\s*(billion|million)\s+aggregate principal amount", section)]
    return (sum(amounts), len(amounts)) if amounts else None


def parse_balance_sheet_debt(text: str) -> tuple[float, str] | None:
    """Borrowings on the 10-Q balance sheet: the sum of liability lines naming debt, notes, loans or
    borrowings (first column = latest period). Returns (amount, note). An explicit 0 is returned only when
    the liabilities section was found and lists no such line, with a note saying so."""
    m = re.search(r"CONSOLIDATED (?:BALANCE SHEETS?|STATEMENTS? OF FINANCIAL CONDITION)\s*(?:\(unaudited\)\s*)?\(in (thousands|millions)",
                  text, re.I)
    if not m:
        return None
    scale = 1e3 if m.group(1) == "thousands" else 1e6
    start = text.find("Liabilities", m.end())
    end = text.find("Total liabilities", start)
    if start < 0 or end < 0 or end - start > 6000:
        return None
    section = text[start:end]
    total = re.match(r"Total liabilities\s+\$?\s*([\d,]+)", text[end:end + 60])
    # a label is letters/punctuation only, so it can't run across another row's numbers
    lines = re.findall(r"([A-Za-z][A-Za-z ,'’()-]{0,80}?\b(?:debt|notes payable|loans?|borrowings?|convertible notes)\b[A-Za-z ,'’()-]{0,40}?)"
                       r"\s+\$?\s*([\d,]{3,})\b", section, re.I)
    lines = [(lbl, v) for lbl, v in lines if not re.search(r"(?i)extinguishment|issuance costs|interest", lbl)]
    if lines:
        amt = sum(_num(v) for _, v in lines) * scale
        return amt, "balance sheet: " + "; ".join(f"{lbl.strip()} {_num(v)*scale/1e6:,.1f}M" for lbl, v in lines)
    tl = f" (total liabilities ${_num(total.group(1))*scale/1e6:,.1f}M)" if total else ""
    return 0.0, f"no debt, notes or loans on the 10-Q balance sheet{tl}"


def parse_dividends_paid(text: str, series: list[str]) -> dict[str, float]:
    """Cash dividends paid in the latest quarter by series (in dollars), from the 10-Q table
    'the Company paid the following dividends: ... (in thousands) 2026 2025 2026 2025 STRF Stock $ 32,099 ...'."""
    m = re.search(r"paid the following dividends", text, re.I)
    if not m:
        return {}
    body = text[m.end(): m.end() + 900]
    thousands = "(in thousands)" in body[:300]
    out = {}
    for s in series:
        r = re.search(rf"\b{s} Stock(?:\s*\(\d\))?\s+\$?\s*([\d,]+)", body)
        if r:
            out[s] = _num(r.group(1)) * (1000 if thousands else 1)
    return out


# ---------------------------------------------------------------------------
# Fetch one issuer
# ---------------------------------------------------------------------------

def _newer(a: Fact | None, b: Fact) -> bool:
    """True if b should replace a (b is dated later, or a has no date)."""
    if a is None:
        return True
    # on the same date, the later-offered source wins: filing text (e.g. note principal) over XBRL carrying value
    return (b.as_of or "") >= (a.as_of or "")


def extract_from_text(sym: str, text: str, form: str, filed: str, url: str, now: str,
                      period_end: str | None = None) -> dict[str, Fact]:
    """Everything one filing's text says, as Facts. Pure: tested against saved filings."""
    spec = ISSUERS[sym]
    src = f"SEC {form} filed {filed}"
    out: dict[str, Fact] = {}

    def put(key, value, as_of, note=""):
        if value is not None:
            out[key] = Fact(value, as_of or filed, src, now, note=note, url=url)

    weekly = parse_weekly_table(text)
    if weekly:
        d = weekly["as_of"]
        put("btc_holdings", weekly.get("btc_holdings"), d)
        put("cash_usd", weekly.get("cash_usd"), d, "cash and cash equivalents (weekly update)")
        if weekly.get("common_total"):
            parts = {k: weekly[k] for k in ("class_a", "class_b") if k in weekly}
            put("shares_outstanding", weekly["common_total"], d,
                "Class A " + f"{parts['class_a']:,.0f}" + " + Class B " + f"{parts['class_b']:,.0f}" if len(parts) == 2 else "")
        for series, n in (weekly.get("preferred") or {}).items():
            if series in spec["preferreds"]:
                put(f"pref_shares:{series}", n, d)
        if weekly.get("strc_held_fair_value"):
            put("strc_held_usd", weekly["strc_held_fair_value"], d, "Strive's holding of STRC (fair value)")
    btc = parse_8k_btc_holdings(text)
    if btc and "btc_holdings" not in out:
        put("btc_holdings", btc[0], btc[1])
    res = parse_8k_reserve(text, spec["reserve_words"])
    if res:
        reserve, other_cash, d = res
        put("reserve_usd", reserve, d)
        if other_cash is not None:  # Strategy: total cash = USD Reserve + USD Cash
            put("cash_usd", reserve + other_cash, d, f"USD Reserve {_fmt(reserve)} + USD Cash {_fmt(other_cash)}")
    for series, names in spec["preferreds"].items():
        if f"pref_shares:{series}" not in out:
            got = parse_preferred_shares(text, names)
            if got:
                put(f"pref_shares:{series}", got[0], got[1] or period_end)
        if series in spec["variable"]:
            got = parse_rate_announcement(text, names)
            if got:
                put(f"rate:{series}", got[0], got[1], f"announced {filed}")
    if form.startswith("10-"):
        conv = parse_convertible_principal(text)
        if conv:
            put("debt_usd", conv[0], period_end, f"principal of {conv[1]} convertible note issues")
        else:
            bs = parse_balance_sheet_debt(text)
            if bs:
                put("debt_usd", bs[0], period_end, bs[1])
        series = list(spec["preferreds"]) + list(spec.get("extra_series", {}))
        for s_, q in parse_dividends_paid(text, series).items():
            put(f"pref_divs_q:{s_}", q, period_end, "cash dividends paid in the quarter")
    return out


def _fmt(v: float) -> str:
    return f"${v/1e9:.2f}B" if abs(v) >= 1e9 else f"${v/1e6:.1f}M"


def fetch_issuer(sym: str, sec: SecClient, today: dt.date | None = None, max_8ks: int = 15) -> tuple[dict[str, Fact], list[str]]:
    """Returns (facts, errors). Each source fails on its own; for every field the newest-dated value wins."""
    spec = ISSUERS[sym]
    cik10 = spec["cik"].zfill(10)
    now = dt.datetime.now().isoformat(timespec="seconds")
    facts: dict[str, Fact] = {}
    errors: list[str] = []

    def offer(k: str, f: Fact):
        if _newer(facts.get(k), f):
            facts[k] = f

    try:
        cf = sec.get(COMPANYFACTS_URL.format(cik10=cik10))
        for k, f in parse_companyfacts(cf, now).items():
            f.url = COMPANYFACTS_URL.format(cik10=cik10)
            offer(k, f)
    except FetchError as e:
        errors.append(f"{sym} companyfacts: {e}")

    try:
        subs = sec.get(SUBMISSIONS_URL.format(cik10=cik10))
        recent = subs["filings"]["recent"]
        report = recent.get("reportDate") or [""] * len(recent["form"])
        rows = list(zip(recent["form"], recent["filingDate"], recent["accessionNumber"], recent["primaryDocument"], report))
    except FetchError as e:
        errors.append(f"{sym} submissions: {e}")
        rows = []
    except (KeyError, TypeError):
        errors.append(f"{sym} submissions: unexpected format (filings.recent missing)")
        rows = []

    docs = [r for r in rows if r[0] in ("8-K", "8-K/A")][:max_8ks] + [r for r in rows if r[0] in ("10-Q", "10-K")][:1]
    for form, filed, acc, doc, period in docs:
        url = ARCHIVE_URL.format(cik=spec["cik"], acc=acc.replace("-", ""), doc=doc)
        try:
            text = html_to_text(sec.get(url, want_json=False))
        except FetchError as e:
            errors.append(f"{sym} {form} {filed}: {e}")
            continue
        try:
            for k, f in extract_from_text(sym, text, form, filed, url, now, period or None).items():
                offer(k, f)
        except Exception as e:  # one odd document must not stop the rest
            errors.append(f"{sym} {form} {filed}: parser error {type(e).__name__}: {e}")
    if "btc_holdings" not in facts:
        errors.append(f"{sym}: BTC holdings not found in recent filings")
    return facts, errors


# ---------------------------------------------------------------------------
# Store: last good values survive failed refreshes
# ---------------------------------------------------------------------------

class FundamentalsStore:
    def __init__(self, path: Path | None = None):
        self.path = path or (_era.HOME / "fundamentals.json")
        self.lock = threading.Lock()
        self.data = self._load()

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"issuers": {}, "last_run": None, "errors": []}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, default=str), encoding="utf-8")
        tmp.replace(self.path)

    def facts(self, sym: str) -> dict[str, Fact]:
        raw = self.data.get("issuers", {}).get(sym, {})
        return {k: Fact.from_dict(v) for k, v in raw.items() if isinstance(v, dict) and "value" in v}

    def merge(self, sym: str, new: dict[str, Fact]) -> None:
        """New values replace old ones field by field; fields the fetch didn't find keep their last good value."""
        cur = self.data.setdefault("issuers", {}).setdefault(sym, {})
        for k, f in new.items():
            if f.value is None or (isinstance(f.value, float) and not math.isfinite(f.value)):
                continue
            cur[k] = asdict(f)

    def refresh(self, sec_factory: Callable[[], SecClient], syms=("MSTR", "ASST")) -> dict:
        with self.lock:
            errors: list[str] = []
            try:
                sec = sec_factory()
            except FetchError as e:
                errors.append(str(e))
                sec = None
            if sec is not None:
                for s in syms:
                    try:
                        got, errs = fetch_issuer(s, sec)
                        self.merge(s, got)
                        errors += errs
                    except Exception as e:  # a parser bug must not wipe or block the others
                        errors.append(f"{s}: {type(e).__name__}: {e}")
            self.data["last_run"] = dt.datetime.now().isoformat(timespec="seconds")
            self.data["errors"] = errors
            self.save()
            return {"last_run": self.data["last_run"], "errors": errors}

    def due(self, every_hours: float = 24) -> bool:
        lr = self.data.get("last_run")
        if not lr:
            return True
        try:
            return (dt.datetime.now() - dt.datetime.fromisoformat(lr)).total_seconds() > every_hours * 3600
        except ValueError:
            return True


# ---------------------------------------------------------------------------
# Resolve: manual override > fetched > legacy config value
# ---------------------------------------------------------------------------

def _cfg_fact(inst: dict, key: str) -> Fact | None:
    v = inst.get(key)
    if v is None or v == "":
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return Fact(v, str(inst.get("as_of") or "") or None, "config (manual)", manual=True,
                note="typed into config; update it or let the SEC fetch replace it")


def resolve(sym: str, cfg, store: FundamentalsStore | None, today: dt.date | None = None) -> dict:
    """Everything treasury_metrics needs, as Facts, with series breakdowns and provenance."""
    inst = cfg.instruments.get(sym, {})
    spec = ISSUERS.get(sym, {"preferreds": {}, "variable": []})
    fetched = store.facts(sym) if store else {}
    overrides = inst.get("overrides") or {}

    def pick(key: str) -> Fact | None:
        o = overrides.get(key)
        if o is not None:
            if isinstance(o, dict):
                return Fact(_float(o.get("value")), str(o.get("as_of") or "") or None, "manual override",
                            manual=True, note=str(o.get("note") or "manual override in config"))
            return Fact(_float(o), None, "manual override", manual=True, note="manual override in config")
        return fetched.get(key) or _cfg_fact(inst, key)

    out: dict[str, Any] = {k: pick(k) for k in
                           ("btc_holdings", "shares_outstanding", "debt_usd", "cash_usd", "reserve_usd")}
    series = {}
    for s in spec["preferreds"]:
        pinst = cfg.instruments.get(s, {})
        shares = pick(f"pref_shares:{s}")
        rate = pick(f"rate:{s}")
        if rate is None and pinst.get("rate") is not None:
            rate = Fact(float(pinst["rate"]), str(pinst.get("as_of") or "") or None, "config (manual)", manual=True)
        par = float(pinst.get("par", PAR))
        q = pick(f"pref_divs_q:{s}")
        derived = False
        if (shares is None or not _ok(shares.value)) and q and _ok(q.value) and s not in spec["variable"] \
                and rate and _ok(rate.value) and rate.value > 0:
            # fixed coupon: shares = (quarterly dividends x 4) / (par x coupon)
            shares = Fact(q.value * 4 / (par * rate.value), q.as_of, f"derived from {q.source}",
                          note="quarterly dividends × 4 ÷ (par × coupon)")
            derived = True
        notional = shares.value * par if shares and _ok(shares.value) else None
        divs = notional * rate.value if notional is not None and rate and _ok(rate.value) else None
        series[s] = {"shares": shares, "rate": rate, "par": par, "notional": notional, "annual_dividends": divs,
                     "variable": s in spec["variable"], "derived": derived}
    # senior series not tracked as instruments (e.g. STRE): derived from dividends paid
    extras = {}
    for s, coupon in (spec.get("extra_series") or {}).items():
        q = pick(f"pref_divs_q:{s}")
        if q and _ok(q.value):
            extras[s] = {"notional": q.value * 4 / coupon, "annual_dividends": q.value * 4, "as_of": q.as_of,
                         "source": f"derived from {q.source}"}
    out["series"] = series
    out["extra_series"] = extras

    # preferred totals: an explicit override/total wins; else sum the series (only if every series is known)
    total = pick("preferred_notional_usd")
    if total is None and series:
        known = [v for v in series.values() if v["notional"] is not None]
        if len(known) == len(series):
            dates = [v["shares"].as_of for v in series.values() if v["shares"].as_of]
            other = _float(inst.get("other_preferred_notional_usd")) or 0.0
            extra = sum(e["notional"] for e in extras.values())
            parts = list(series) + list(extras)
            total = Fact(sum(v["notional"] for v in known) + extra + other, min(dates) if dates else None,
                         "sum of series (shares × $100 par)",
                         note=", ".join(parts) + (" + other_preferred_notional_usd" if other else "")
                         + ("; some series derived from dividends paid" if any(v.get("derived") for v in series.values()) or extras else ""))
    out["preferred_notional_usd"] = total
    divs_known = [v["annual_dividends"] for v in series.values() if v["annual_dividends"] is not None]
    out["annual_preferred_dividends_usd"] = (
        Fact(sum(divs_known) + sum(e["annual_dividends"] for e in extras.values()), None,
             "sum of series (shares × par × current rate)")
        if series and len(divs_known) == len(series) else pick("annual_preferred_dividends_usd"))
    out["reserve_in_cash"] = bool(inst.get("reserve_in_cash", True))
    return out


def _float(x) -> float | None:
    try:
        f = float(x)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _ok(x) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(x)


def stale_fields(sym: str, resolved: dict, today: dt.date | None = None) -> list[dict]:
    """Per-field staleness: BTC holdings > 7 days, balance-sheet data > 100 days, or missing."""
    out = []
    checks = [("btc_holdings", BTC_MAX_AGE_DAYS)] + [(k, BALANCE_MAX_AGE_DAYS) for k in BALANCE_FIELDS]
    for key, limit in checks:
        f = resolved.get(key)
        if f is None or f.value is None:
            out.append({"symbol": sym, "field": key, "as_of": None, "age": None, "limit": limit,
                        "source": None, "missing": True})
            continue
        age = f.age_days(today)
        if age is None or age > limit:
            out.append({"symbol": sym, "field": key, "as_of": f.as_of, "age": age, "limit": limit,
                        "source": f.source, "missing": False})
    return out


def provenance(resolved: dict, today: dt.date | None = None) -> dict:
    """JSON-friendly per-field provenance for the UI and the AI."""
    def one(f: Fact | None):
        if f is None:
            return None
        return {"value": f.value, "as_of": f.as_of, "age_days": f.age_days(today), "source": f.source,
                "manual": f.manual, "note": f.note, "url": f.url, "fetched_at": f.fetched_at}
    out = {k: one(v) for k, v in resolved.items() if isinstance(v, Fact) or v is None}
    out["series"] = {s: {"shares": one(v["shares"]), "rate": one(v["rate"]), "notional": v["notional"],
                         "annual_dividends": v["annual_dividends"], "variable": v["variable"]}
                     for s, v in resolved.get("series", {}).items()}
    return out
