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
    },
    "ASST": {
        "cik": "1920406", "name": "Strive, Inc.",
        "preferreds": {
            "SATA": ["SATA", "Variable Rate Series A"],
            "SATS": ["SATS"],
        },
        "variable": ["SATA"],
        "reserve_words": ["dividend reserve", "SATA reserve", "cash reserve"],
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

DEBT_CONCEPTS = ["LongTermDebt", "ConvertibleDebtNoncurrent", "ConvertibleNotesPayable",
                 "LongTermDebtNoncurrent", "DebtInstrumentCarryingAmount"]
CASH_CONCEPTS = ["CashAndCashEquivalentsAtCarryingValue",
                 "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"]
SHARE_CONCEPTS = [("dei", "EntityCommonStockSharesOutstanding"), ("us-gaap", "CommonStockSharesOutstanding")]


def parse_companyfacts(facts: dict, fetched_at: str) -> dict[str, Fact]:
    """Shares, debt and cash from the latest 10-Q/10-K in XBRL companyfacts."""
    if not isinstance(facts, dict) or "facts" not in facts:
        raise FetchError("companyfacts response has no 'facts' (format changed?)")
    out: dict[str, Fact] = {}
    for tax, concept in SHARE_CONCEPTS:
        got = _latest_fact(facts, tax, [concept], "shares")
        if got:
            val, end, form, accn, c, n = got
            out["shares_outstanding"] = Fact(val, end, f"SEC {form} cover page ({c})", fetched_at,
                                             note=f"sum of {n} share classes" if n > 1 else "")
            break
    got = _latest_fact(facts, "us-gaap", DEBT_CONCEPTS, "USD")
    if got:
        val, end, form, accn, c, _ = got
        out["debt_usd"] = Fact(val, end, f"SEC {form} ({c})", fetched_at,
                               note="book (carrying) value; convertible notes' principal can be higher")
    got = _latest_fact(facts, "us-gaap", CASH_CONCEPTS, "USD")
    if got:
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
    """BTC holdings and their date from an 8-K. Handles 'As of <date>, <co> held <n> bitcoins'
    and 'aggregate BTC holdings ... <n>' table wording."""
    m = re.search(rf"[Aa]s of {_DATE},?\s+(?:the Company|[A-Z][\w.,& ]{{1,40}}?)\s+(?:held|holds|owned)\s+"
                  rf"(?:an aggregate of\s+|approximately\s+|a total of\s+)?{_NUM}\s+(?:bitcoins?|BTC)", text)
    if m:
        return _num(m.group(2)), _iso(m.group(1))
    # Table layout: "... | Aggregate BTC Holdings" header, then a row of values. The holdings figure is
    # the largest plain (non-$) thousands-separated number in the row; dates and $ amounts are skipped.
    m = re.search(r"(?:[Aa]ggregate|[Tt]otal)\s+(?:BTC|[Bb]itcoin)\s+[Hh]oldings", text)
    if m:
        window = text[m.end(): m.end() + 400]
        nums = [_num(x.group(1)) for x in re.finditer(r"(?<![$\d,.])(\d{1,3}(?:,\d{3})+)(?![\d,]*\s*(?:million|billion))", window)]
        if nums:
            return max(nums), None
    return None


def parse_8k_reserve(text: str, words: list[str]) -> float | None:
    for w in words:
        m = re.search(rf"{re.escape(w)}[^$]{{0,80}}\$\s?{_NUM}\s*(billion|million|thousand)?", text, re.I)
        if m:
            return _scale(_num(m.group(1)), m.group(2))
    return None


def parse_rate_announcement(text: str, names: list[str]) -> tuple[float, str | None] | None:
    """A variable-rate reset: '<series> ... rate ... (to|at|of) X% ... (for|commencing|effective) <date>'."""
    for n in names:
        for m in re.finditer(re.escape(n), text):
            window = text[m.start(): m.start() + 600]
            r = re.search(r"(?:dividend\s+)?rate[^%]{0,160}?\b(?:to|at|of|be)\s+(\d{1,2}(?:\.\d{1,3})?)\s?%", window, re.I)
            if r:
                d = re.search(rf"(?:commencing|beginning|effective|for the (?:monthly )?period (?:commencing|beginning)(?: on)?|starting)\s+(?:on\s+)?{_DATE}", window, re.I)
                return float(r.group(1)) / 100, (_iso(d.group(1)) if d else None)
    return None


def parse_preferred_shares(text: str, names: list[str]) -> float | None:
    """'<n> shares of <series> ... outstanding' as written in 10-Qs and 8-Ks."""
    for n in names:
        gap = r"(?:[^.;]|\.(?=\d)){0,120}?"  # stays inside one sentence; "15.00%" is fine
        m = re.search(rf"{_NUM}\s+shares\s+of\s+(?:our\s+|the\s+|its\s+)?{gap}{re.escape(n)}{gap}(?:issued and\s+)?outstanding",
                      text, re.I)
        if m:
            return _num(m.group(1))
        m = re.search(rf"{re.escape(n)}[^.;]{{0,60}}?outstanding[^.;0-9]{{0,40}}{_NUM}\s+shares", text, re.I)
        if m:
            return _num(m.group(1))
    return None


# ---------------------------------------------------------------------------
# Fetch one issuer
# ---------------------------------------------------------------------------

def fetch_issuer(sym: str, sec: SecClient, today: dt.date | None = None, max_8ks: int = 15) -> tuple[dict[str, Fact], list[str]]:
    """Returns (facts, errors). Never raises for one bad document: each source fails on its own."""
    spec = ISSUERS[sym]
    cik10 = spec["cik"].zfill(10)
    now = dt.datetime.now().isoformat(timespec="seconds")
    facts: dict[str, Fact] = {}
    errors: list[str] = []

    try:
        cf = sec.get(COMPANYFACTS_URL.format(cik10=cik10))
        for k, f in parse_companyfacts(cf, now).items():
            f.url = COMPANYFACTS_URL.format(cik10=cik10)
            facts[k] = f
    except FetchError as e:
        errors.append(f"{sym} companyfacts: {e}")

    try:
        subs = sec.get(SUBMISSIONS_URL.format(cik10=cik10))
        recent = subs["filings"]["recent"]
        rows = list(zip(recent["form"], recent["filingDate"], recent["accessionNumber"], recent["primaryDocument"]))
    except FetchError as e:
        errors.append(f"{sym} submissions: {e}")
        rows = []
    except (KeyError, TypeError):
        errors.append(f"{sym} submissions: unexpected format (filings.recent missing)")
        rows = []

    docs = [r for r in rows if r[0] in ("8-K", "8-K/A")][:max_8ks]
    periodic = [r for r in rows if r[0] in ("10-Q", "10-K")][:1]
    pref_shares: dict[str, Fact] = {}
    rates: dict[str, Fact] = {}
    for form, filed, acc, doc in docs + periodic:  # newest first
        url = ARCHIVE_URL.format(cik=spec["cik"], acc=acc.replace("-", ""), doc=doc)
        try:
            text = html_to_text(sec.get(url, want_json=False))
        except FetchError as e:
            errors.append(f"{sym} {form} {filed}: {e}")
            continue
        src = f"SEC {form} filed {filed}"
        if "btc_holdings" not in facts:
            got = parse_8k_btc_holdings(text)
            if got:
                facts["btc_holdings"] = Fact(got[0], got[1] or filed, src, now, url=url)
        if "reserve_usd" not in facts:
            res = parse_8k_reserve(text, spec["reserve_words"])
            if res is not None:
                facts["reserve_usd"] = Fact(res, filed, src, now, url=url)
        for series, names in spec["preferreds"].items():
            if series not in pref_shares:
                n = parse_preferred_shares(text, names)
                if n is not None:
                    pref_shares[series] = Fact(n, filed, src, now, url=url)
            if series in spec["variable"] and series not in rates:
                got = parse_rate_announcement(text, names)
                if got:
                    rates[series] = Fact(got[0], got[1] or filed, src, now, url=url, note=f"announced {filed}")
    for s, f in pref_shares.items():
        facts[f"pref_shares:{s}"] = f
    for s, f in rates.items():
        facts[f"rate:{s}"] = f
    if "btc_holdings" not in facts:
        errors.append(f"{sym}: BTC holdings not found in the last {len(docs)} 8-Ks")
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
        notional = shares.value * par if shares and _ok(shares.value) else None
        divs = notional * rate.value if notional is not None and rate and _ok(rate.value) else None
        series[s] = {"shares": shares, "rate": rate, "par": par, "notional": notional, "annual_dividends": divs,
                     "variable": s in spec["variable"]}
    out["series"] = series

    # preferred totals: an explicit override/total wins; else sum the series (only if every series is known)
    total = pick("preferred_notional_usd")
    if total is None and series:
        known = [v for v in series.values() if v["notional"] is not None]
        if len(known) == len(series):
            dates = [v["shares"].as_of for v in series.values() if v["shares"].as_of]
            other = _float(inst.get("other_preferred_notional_usd")) or 0.0
            total = Fact(sum(v["notional"] for v in known) + other, min(dates) if dates else None,
                         "sum of series (shares × $100 par)",
                         note=("plus other_preferred_notional_usd from config" if other else
                               f"{', '.join(series)} only" + ("; STRE (euro) isn't tracked: add it as "
                                                              "other_preferred_notional_usd" if sym == "MSTR" else "")))
    out["preferred_notional_usd"] = total
    divs_known = [v["annual_dividends"] for v in series.values() if v["annual_dividends"] is not None]
    out["annual_preferred_dividends_usd"] = (
        Fact(sum(divs_known), None, "sum of series (shares × par × current rate)")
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
