"""Market data providers.

* ``LiveProvider``  - Yahoo Finance (via yfinance) for equities/preferreds/ETF
  options and BTC spot, Deribit's public API for BTC options.
* ``DemoProvider``  - deterministic synthetic data, for offline use and tests.

Every provider returns the same shapes:

quote(sym)            -> dict(price, prev_close, change_pct, volume, name,
                              shares_outstanding, market_cap)
history(sym, period)  -> pd.Series of daily closes indexed by date
expirations(sym)      -> list[str] ISO dates
chain(sym, expiry)    -> pd.DataFrame columns:
                         type ('call'|'put'), strike, bid, ask, last,
                         volume, open_interest, iv (decimal or NaN)
"""
from __future__ import annotations

import datetime as dt
import hashlib
import math
import re
import time
from typing import Any, Callable

import numpy as np
import pandas as pd

from .config import Config

CHAIN_COLS = ["type", "strike", "bid", "ask", "last", "volume", "open_interest", "iv"]


class _TTLCache:
    def __init__(self, ttl: float):
        self.ttl = ttl
        self._d: dict[Any, tuple[float, Any]] = {}

    def get(self, key, fn: Callable[[], Any]):
        hit = self._d.get(key)
        now = time.time()
        if hit and now - hit[0] < self.ttl:
            return hit[1]
        val = fn()
        self._d[key] = (now, val)
        return val

    def clear(self):
        self._d.clear()


class Provider:
    """Base class: resolves terminal symbols to feed symbols and caches results."""

    name = "base"

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.cache = _TTLCache(float(cfg.settings.get("cache_ttl_seconds", 60)))

    def feed_symbol(self, sym: str) -> str:
        return self.cfg.instruments.get(sym, {}).get("yahoo", sym)

    def refresh(self):
        self.cache.clear()

    # public, cached API -------------------------------------------------
    def quote(self, sym: str) -> dict:
        return self.cache.get(("q", sym), lambda: self._quote(sym))

    def history(self, sym: str, period: str | None = None) -> pd.Series:
        period = period or self.cfg.settings.get("history_period", "1y")
        return self.cache.get(("h", sym, period), lambda: self._history(sym, period))

    def expirations(self, sym: str) -> list[str]:
        return self.cache.get(("e", sym), lambda: self._expirations(sym))

    def chain(self, sym: str, expiry: str) -> pd.DataFrame:
        return self.cache.get(("c", sym, expiry), lambda: self._chain(sym, expiry))

    def quotes(self, syms: list[str]) -> dict[str, dict]:
        out = {}
        for s in syms:
            try:
                out[s] = self.quote(s)
            except Exception as e:  # keep the board up if one symbol fails
                out[s] = {"error": str(e)}
        return out

    # to implement -------------------------------------------------------
    def _quote(self, sym):
        raise NotImplementedError

    def _history(self, sym, period):
        raise NotImplementedError

    def _expirations(self, sym):
        raise NotImplementedError

    def _chain(self, sym, expiry):
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Live
# ---------------------------------------------------------------------------

DERIBIT = "https://www.deribit.com/api/v2/public"
_DERIBIT_RE = re.compile(r"^BTC-(\d{1,2}[A-Z]{3}\d{2})-(\d+)-([CP])$")


def _f(x) -> float:
    try:
        v = float(x)
        return v if math.isfinite(v) else float("nan")
    except (TypeError, ValueError):
        return float("nan")


class LiveProvider(Provider):
    name = "live"

    def __init__(self, cfg: Config):
        super().__init__(cfg)
        import yfinance  # noqa: F401  (fail early with a clear error)

        self._yf = yfinance
        self.btc_options_source = cfg.settings.get("btc_options_source", "deribit")

    def _t(self, sym: str):
        return self._yf.Ticker(self.feed_symbol(sym))

    def _quote(self, sym: str) -> dict:
        t = self._t(sym)
        fi = t.fast_info
        price = _f(fi.last_price)
        prev = _f(fi.previous_close)
        name, shares = sym, float("nan")
        try:
            info = t.info or {}
            name = info.get("longName") or info.get("shortName") or sym
            shares = _f(info.get("sharesOutstanding"))
        except Exception:
            pass
        if not math.isfinite(shares):
            try:
                shares = _f(fi.shares)
            except Exception:
                pass
        vol = float("nan")
        try:
            vol = _f(fi.last_volume)
        except Exception:
            pass
        return {
            "symbol": sym,
            "price": price,
            "prev_close": prev,
            "change_pct": (price / prev - 1) if prev and math.isfinite(prev) else float("nan"),
            "volume": vol,
            "name": name,
            "shares_outstanding": shares,
            "market_cap": price * shares if math.isfinite(shares) else float("nan"),
        }

    def _history(self, sym: str, period: str) -> pd.Series:
        df = self._t(sym).history(period=period, auto_adjust=False)
        s = df["Close"].dropna()
        s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
        s.name = sym
        return s

    # options -------------------------------------------------------------
    def _btc_via_deribit(self) -> bool:
        return self.btc_options_source == "deribit"

    def _deribit_book(self) -> pd.DataFrame:
        import requests

        def fetch():
            r = requests.get(
                f"{DERIBIT}/get_book_summary_by_currency",
                params={"currency": "BTC", "kind": "option"},
                timeout=15,
            )
            r.raise_for_status()
            rows = []
            for it in r.json()["result"]:
                m = _DERIBIT_RE.match(it["instrument_name"])
                if not m:
                    continue
                exp = dt.datetime.strptime(m.group(1).title(), "%d%b%y").date()
                und = _f(it.get("underlying_price"))
                rows.append(
                    {
                        "expiry": exp.isoformat(),
                        "type": "call" if m.group(3) == "C" else "put",
                        "strike": float(m.group(2)),
                        # Deribit quotes option premia in BTC
                        "bid": _f(it.get("bid_price")) * und,
                        "ask": _f(it.get("ask_price")) * und,
                        "last": _f(it.get("last")) * und,
                        "volume": _f(it.get("volume")),
                        "open_interest": _f(it.get("open_interest")),
                        "iv": _f(it.get("mark_iv")) / 100.0,
                    }
                )
            return pd.DataFrame(rows)

        return self.cache.get(("deribit",), fetch)

    def _expirations(self, sym: str) -> list[str]:
        if sym == "BTC":
            if self._btc_via_deribit():
                return sorted(self._deribit_book()["expiry"].unique().tolist())
            return list(self._yf.Ticker("IBIT").options)
        return list(self._t(sym).options)

    def _chain(self, sym: str, expiry: str) -> pd.DataFrame:
        if sym == "BTC" and self._btc_via_deribit():
            b = self._deribit_book()
            return b[b["expiry"] == expiry][CHAIN_COLS].sort_values(["type", "strike"]).reset_index(drop=True)
        t = self._yf.Ticker("IBIT") if sym == "BTC" else self._t(sym)
        oc = t.option_chain(expiry)
        frames = []
        for typ, df in (("call", oc.calls), ("put", oc.puts)):
            d = pd.DataFrame(
                {
                    "type": typ,
                    "strike": df["strike"].astype(float),
                    "bid": df["bid"].astype(float),
                    "ask": df["ask"].astype(float),
                    "last": df["lastPrice"].astype(float),
                    "volume": df["volume"].astype(float),
                    "open_interest": df["openInterest"].astype(float),
                    "iv": df["impliedVolatility"].astype(float),
                }
            )
            frames.append(d)
        return pd.concat(frames, ignore_index=True)

    def option_spot(self, sym: str) -> float:
        """Spot of the instrument the chain is written on (IBIT when proxying BTC)."""
        if sym == "BTC" and not self._btc_via_deribit():
            return self.cache.get(("q", "IBIT"), lambda: self._quote_raw("IBIT"))["price"]
        return self.quote(sym)["price"]

    def _quote_raw(self, feed_sym: str) -> dict:
        fi = self._yf.Ticker(feed_sym).fast_info
        return {"price": _f(fi.last_price)}


# ---------------------------------------------------------------------------
# Demo
# ---------------------------------------------------------------------------

_DEMO = {
    # symbol: (spot, annual vol, beta to BTC, drift)
    "BTC": (88000.0, 0.50, 1.0, 0.0),
    "MSTR": (175.0, 0.85, 1.45, 0.0),
    "ASST": (2.1, 1.10, 1.6, 0.0),
    "STRF": (98.0, 0.14, 0.15, 0.0),
    "STRC": (89.5, 0.12, 0.12, 0.0),
    "STRK": (72.0, 0.30, 0.45, 0.0),
    "STRD": (64.0, 0.22, 0.30, 0.0),
    "SATA": (93.0, 0.15, 0.15, 0.0),
    "SATS": (86.0, 0.20, 0.20, 0.0),
    "IBIT": (50.0, 0.50, 1.0, 0.0),
}
_DEMO_SHARES = {"MSTR": 330e6, "ASST": 1.0e9}


def _seed(*parts) -> int:
    h = hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()
    return int(h[:8], 16)


class DemoProvider(Provider):
    """Synthetic but internally consistent data: correlated GBM histories and
    option chains priced off a skewed volatility smile."""

    name = "demo"

    def __init__(self, cfg: Config, today: dt.date | None = None):
        super().__init__(cfg)
        self.today = today or dt.date.today()
        self._paths: dict[str, pd.Series] = {}
        self._build_paths()

    def _build_paths(self, n: int = 400):
        dates = pd.bdate_range(end=pd.Timestamp(self.today), periods=n)
        rng = np.random.default_rng(_seed("btc"))
        btc_ret = rng.normal(0, _DEMO["BTC"][1] / math.sqrt(252), n)
        for sym, (spot, vol, beta, _) in _DEMO.items():
            r2 = np.random.default_rng(_seed(sym))
            btc_vol = _DEMO["BTC"][1]
            idio = max(vol**2 - (beta * btc_vol) ** 2, (0.05 * vol) ** 2) ** 0.5
            ret = beta * btc_ret + r2.normal(0, idio / math.sqrt(252), n)
            if sym == "BTC":
                ret = btc_ret
            path = np.exp(np.cumsum(ret - ret.mean()))
            path = path / path[-1] * spot  # end exactly on the configured spot
            self._paths[sym] = pd.Series(path, index=dates, name=sym)

    def _quote(self, sym: str) -> dict:
        s = self._paths.get(sym)
        if s is None:
            raise KeyError(f"demo has no data for {sym}")
        price, prev = float(s.iloc[-1]), float(s.iloc[-2])
        shares = _DEMO_SHARES.get(sym, float("nan"))
        inst = self.cfg.instruments.get(sym, {})
        return {
            "symbol": sym,
            "price": price,
            "prev_close": prev,
            "change_pct": price / prev - 1,
            "volume": float(_seed("v", sym) % 5_000_000),
            "name": inst.get("name", sym) + " [demo]",
            "shares_outstanding": shares,
            "market_cap": price * shares,
        }

    def _history(self, sym: str, period: str) -> pd.Series:
        s = self._paths[sym]
        days = {"3mo": 63, "6mo": 126, "1y": 252, "2y": 400}.get(period, 252)
        return s.iloc[-days:]

    def _expirations(self, sym: str) -> list[str]:
        out = []
        d = self.today
        # next 4 Fridays, then 4 monthly third-Fridays, then 2 LEAPS
        f = d + dt.timedelta(days=(4 - d.weekday()) % 7 or 7)
        for i in range(4):
            out.append(f + dt.timedelta(weeks=i))
        m = dt.date(d.year, d.month, 1)
        for _ in range(4):
            m = (m.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
            third = m + dt.timedelta(days=(4 - m.weekday()) % 7 + 14)
            out.append(third)
        out += [dt.date(d.year + 1, 6, 18), dt.date(d.year + 2, 1, 21)]
        return sorted({x.isoformat() for x in out if x > d})

    def _chain(self, sym: str, expiry: str) -> pd.DataFrame:
        from .options import bs_price

        spot = self.quote(sym)["price"]
        base_vol = _DEMO.get(sym, (0, 0.6))[1]
        T = max((dt.date.fromisoformat(expiry) - self.today).days, 1) / 365.0
        rng = np.random.default_rng(_seed("chain", sym, expiry))
        step = _nice_step(spot)
        strikes = np.arange(max(step, round(spot * 0.4 / step) * step), spot * 1.8, step)
        rows = []
        for K in strikes:
            m = math.log(K / spot)
            # put skew + smile curvature, slightly richer front end
            iv = base_vol - 0.18 * m + 0.35 * m * m
            iv = max(iv * (1.08 if T < 0.1 else 1.0), 0.05)
            for typ in ("call", "put"):
                fair = bs_price(spot, K, T, self.cfg.risk_free, iv, typ)
                spr = max(0.01, fair * 0.04 + step * 0.002)
                otm = (K > spot) if typ == "call" else (K < spot)
                oi = float(int(rng.lognormal(6.5 if otm else 5.0, 1.0) * math.exp(-4 * m * m)))
                volu = float(int(oi * rng.uniform(0.02, 0.4)))
                if rng.random() < 0.03:
                    volu = oi * rng.uniform(2.5, 6)  # sprinkle "unusual" prints
                rows.append(
                    {
                        "type": typ,
                        "strike": float(K),
                        "bid": max(round(fair - spr / 2, 2), 0.0),
                        "ask": round(fair + spr / 2, 2),
                        "last": round(fair, 2),
                        "volume": volu,
                        "open_interest": oi,
                        "iv": iv,
                    }
                )
        return pd.DataFrame(rows, columns=CHAIN_COLS)

    def option_spot(self, sym: str) -> float:
        return self.quote(sym)["price"]


def _nice_step(spot: float) -> float:
    raw = spot * 0.025
    mag = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            return m * mag
    return 10 * mag


def make_provider(cfg: Config, demo: bool = False) -> Provider:
    return DemoProvider(cfg) if demo else LiveProvider(cfg)
