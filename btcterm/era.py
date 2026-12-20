"""Two-way link with Era (era.app), the personal-finance service behind the
"Era Context" connector.

Era exposes its data as an MCP server over Streamable HTTP, authenticated with
an API key you create in the Era dashboard (Authorization: Bearer <key>).
This module speaks that protocol directly with `requests` (JSON-RPC over HTTPS),
so it doesn't depend on any particular MCP SDK version.

Era -> terminal: bank cash, card balances, 90-day cash flow (monthly surplus,
                 months of expenses covered) and investment holdings from any
                 brokerage you've connected in Era.
terminal -> Era: one manual brokerage account, "Investment terminal (btcterm)",
                 whose balance tracks the positions Era doesn't already see, plus
                 a saved note with the positions and the top suggested moves, so a
                 Claude chat using the Era connector sees your portfolio next to
                 your cash flow.

The API key is kept in ~/.btcterm/secrets.json (or the ERA_API_KEY environment
variable) and is never written to config.yaml or sent to the browser.
"""
from __future__ import annotations

import datetime as dt
import itertools
import json
import math
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import requests

DEFAULT_URL = "https://context.era.app"
HOME = Path.home() / ".btcterm"
SECRETS = HOME / "secrets.json"
STATE = HOME / "era_state.json"
PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26"]
PUSH_ACCOUNT_NAME = "Investment terminal (btcterm)"
NOTE_SLUG = "investment-terminal-portfolio"

CASH_TYPES = {"checking", "savings", "moneymarket", "money_market", "cd"}
CARD_TYPES = {"creditcard", "credit_card", "lineofcredit", "line_of_credit"}


class EraError(Exception):
    pass


# ---------------------------------------------------------------------------
# Secrets / state
# ---------------------------------------------------------------------------

def _read_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_private(p: Path, data: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def get_api_key() -> str | None:
    return os.environ.get("ERA_API_KEY") or _read_json(SECRETS).get("era_api_key") or None


def set_api_key(key: str | None) -> None:
    s = _read_json(SECRETS)
    if key:
        s["era_api_key"] = key.strip()
    else:
        s.pop("era_api_key", None)
    _write_private(SECRETS, s)


def load_state() -> dict:
    return _read_json(STATE)


def save_state(st: dict) -> None:
    _write_private(STATE, st)


# ---------------------------------------------------------------------------
# Minimal MCP (Streamable HTTP) client
# ---------------------------------------------------------------------------

def _parse_body(resp: requests.Response, want_id: int) -> dict:
    """A Streamable HTTP response is either JSON or an SSE stream of JSON-RPC
    messages; return the message answering our request id."""
    ctype = resp.headers.get("content-type", "")
    if "text/event-stream" in ctype:
        data_lines: list[str] = []
        for raw in resp.iter_lines(decode_unicode=True):
            line = raw if raw is not None else ""
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif line == "" and data_lines:
                try:
                    msg = json.loads("\n".join(data_lines))
                except ValueError:
                    msg = None
                data_lines = []
                if isinstance(msg, dict) and msg.get("id") == want_id:
                    return msg
        if data_lines:
            msg = json.loads("\n".join(data_lines))
            if msg.get("id") == want_id:
                return msg
        raise EraError("Era closed the stream without answering")
    try:
        body = resp.json()
    except ValueError:
        raise EraError(f"Unexpected response from Era ({resp.status_code}): {resp.text[:200]}")
    if isinstance(body, list):
        for m in body:
            if m.get("id") == want_id:
                return m
        raise EraError("Era's reply didn't include an answer to the request")
    return body


class EraClient:
    def __init__(self, api_key: str, url: str = DEFAULT_URL, timeout: float = 45):
        if not api_key:
            raise EraError("No Era API key set. Add one on the Settings page.")
        self.key = api_key
        self.base = url.rstrip("/")
        self.url: str | None = None
        self.timeout = timeout
        self.session_id: str | None = None
        self.protocol = PROTOCOL_VERSIONS[0]
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self.http = requests.Session()

    def _headers(self) -> dict:
        h = {"Authorization": f"Bearer {self.key}", "Accept": "application/json, text/event-stream",
             "Content-Type": "application/json", "MCP-Protocol-Version": self.protocol}
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        return h

    def _post(self, url: str, payload: dict, want_id: int | None) -> dict | None:
        r = self.http.post(url, headers=self._headers(), json=payload, timeout=self.timeout,
                           stream=True)
        if r.status_code in (401, 403):
            raise EraError("Era rejected the API key (HTTP %d). Check it on the Settings page." % r.status_code)
        if r.status_code == 404 and want_id is not None and self.session_id is None:
            raise FileNotFoundError(url)
        if r.status_code >= 400:
            raise EraError(f"Era returned HTTP {r.status_code}: {r.text[:200]}")
        sid = r.headers.get("mcp-session-id")
        if sid:
            self.session_id = sid
        if want_id is None:
            return None
        msg = _parse_body(r, want_id)
        if "error" in msg:
            e = msg["error"]
            raise EraError(f"Era error: {e.get('message', e)}")
        return msg.get("result", {})

    def connect(self) -> dict:
        """Initialize a session. Tries the configured URL, then URL + /mcp."""
        with self._lock:
            if self.url:
                return {}
            candidates = [self.base] if self.base.endswith("/mcp") else [self.base, self.base + "/mcp"]
            last: Exception | None = None
            for u in candidates:
                try:
                    rid = next(self._ids)
                    res = self._post(u, {"jsonrpc": "2.0", "id": rid, "method": "initialize", "params": {
                        "protocolVersion": self.protocol, "capabilities": {},
                        "clientInfo": {"name": "btcterm", "version": "0.2"}}}, rid)
                    self.url = u
                    self.protocol = res.get("protocolVersion", self.protocol)
                    self._post(u, {"jsonrpc": "2.0", "method": "notifications/initialized"}, None)
                    return res
                except FileNotFoundError as e:
                    last = e
                    continue
                except requests.RequestException as e:
                    raise EraError(f"Couldn't reach Era at {u}: {e}")
            raise EraError(f"No Era MCP endpoint found at {self.base} (tried {', '.join(candidates)}): {last}")

    def call(self, tool: str, args: dict | None = None) -> Any:
        self.connect()
        rid = next(self._ids)
        try:
            res = self._post(self.url, {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                                        "params": {"name": tool, "arguments": args or {}}}, rid)
        except requests.RequestException as e:
            raise EraError(f"Couldn't reach Era: {e}")
        if res.get("isError"):
            txt = " ".join(c.get("text", "") for c in res.get("content", []) if isinstance(c, dict))
            raise EraError(f"Era tool {tool} failed: {txt[:300]}")
        if isinstance(res.get("structuredContent"), dict):
            return res["structuredContent"]
        for c in res.get("content", []):
            if isinstance(c, dict) and c.get("type") == "text":
                try:
                    return json.loads(c["text"])
                except ValueError:
                    return {"text": c["text"]}
        return res

    def list_tools(self) -> list[str]:
        self.connect()
        rid = next(self._ids)
        res = self._post(self.url, {"jsonrpc": "2.0", "id": rid, "method": "tools/list", "params": {}}, rid)
        return [t.get("name") for t in res.get("tools", [])]


# ---------------------------------------------------------------------------
# Era -> terminal
# ---------------------------------------------------------------------------

def _f(x) -> float:
    try:
        v = float(x)
        return v if math.isfinite(v) else float("nan")
    except (TypeError, ValueError):
        return float("nan")


def _money(x) -> float:
    if isinstance(x, dict):
        return _f(x.get("amount"))
    return _f(x)


def _norm_type(t) -> str:
    return str(t or "").lower().replace(" ", "").replace("-", "")


@dataclass
class EraHolding:
    symbol: str
    qty: float
    cost: float              # per share/unit, NaN when unknown
    account: str
    account_key: str
    market_value: float
    name: str = ""
    security_type: str = ""


@dataclass
class EraSnapshot:
    fetched_at: str
    bank_cash: float = 0.0
    card_debt: float = 0.0
    accounts: list[dict] = field(default_factory=list)
    income_90d: float = float("nan")
    expense_90d: float = float("nan")
    net_90d: float = float("nan")
    monthly_surplus: float = float("nan")
    monthly_expense: float = float("nan")
    uncategorized_income_share: float = float("nan")
    holdings: list[EraHolding] = field(default_factory=list)
    holdings_note: str = ""
    warnings: list[str] = field(default_factory=list)

    def to_dict(self):
        return asdict(self)


def _first(d: dict, *keys, default=None):
    for k in keys:
        cur = d
        ok = True
        for part in k.split("."):
            if isinstance(cur, dict) and part in cur and cur[part] is not None:
                cur = cur[part]
            else:
                ok = False
                break
        if ok:
            return cur
    return default


def parse_holding(row: dict) -> EraHolding | None:
    """Era's holdings rows are nested (security, quantity, cost basis, valuation);
    read them defensively so small schema changes don't break the import."""
    sym = _first(row, "ticker", "symbol", "security.ticker", "security.symbol", "security.ticker_symbol",
                 "display_symbol")
    if not sym:
        return None
    qty = _f(_first(row, "quantity", "quantity.amount", "position.quantity", "units"))
    if not math.isfinite(qty) or qty == 0:
        return None
    total_cost = _money(_first(row, "cost_basis.total", "cost_basis.amount", "cost_basis", "total_cost_basis",
                               "cost_basis_total"))
    unit_cost = _money(_first(row, "cost_basis.per_unit", "average_cost", "unit_cost", "cost_basis_per_unit"))
    if not math.isfinite(unit_cost) and math.isfinite(total_cost) and qty:
        unit_cost = total_cost / qty
    mv = _money(_first(row, "valuation.market_value", "market_value", "valuation.value"))
    sym = str(sym).upper().replace("/", "-")
    if sym in ("XBT", "BTCUSD", "BTC-USD"):
        sym = "BTC"
    return EraHolding(
        symbol=sym, qty=qty, cost=unit_cost,
        account=str(_first(row, "account_name", "account.name", default="")),
        account_key=str(_first(row, "account_group_key", "account.account_group_key", default="")),
        market_value=mv, name=str(_first(row, "security.name", "name", "security_name", default="")),
        security_type=str(_first(row, "security_type", "security.type", default="")),
    )


def pull(client: EraClient, include_holdings: bool = True) -> EraSnapshot:
    snap = EraSnapshot(fetched_at=dt.datetime.now().isoformat(timespec="seconds"))

    acc = client.call("accounts__list_financial_accounts", {})
    for a in acc.get("accounts", []):
        if a.get("simulation_mode", "live") != "live":
            continue
        t = _norm_type(a.get("type"))
        bal = _f(_first(a, "balance.current"))
        row = {"name": a.get("name"), "institution": a.get("institution"), "type": a.get("type"),
               "balance": bal if math.isfinite(bal) else None, "currency": _first(a, "balance.currency", default="USD")}
        snap.accounts.append(row)
        if not math.isfinite(bal) or row["currency"] != "USD":
            continue
        if t in CASH_TYPES:
            snap.bank_cash += bal
        elif t in CARD_TYPES:
            snap.card_debt += abs(bal)
    for w in acc.get("warnings", []) or []:
        snap.warnings.append(str(w.get("message", w)) if isinstance(w, dict) else str(w))

    cf = client.call("insights__get_cash_flow_summary", {"window": "last_90_days", "top_n": 10})
    inc = _money(_first(cf, "income.total"))
    exp = _money(_first(cf, "expense.total"))
    net = _money(_first(cf, "net"))
    snap.income_90d, snap.expense_90d, snap.net_90d = inc, exp, net
    snap.monthly_surplus = net / 3 if math.isfinite(net) else float("nan")
    snap.monthly_expense = exp / 3 if math.isfinite(exp) else float("nan")
    uncat = sum(_money(c.get("amount")) for c in _first(cf, "income.categories", default=[]) or []
                if str(c.get("category_key", "")).startswith("uncategorized"))
    if math.isfinite(inc) and inc > 0:
        snap.uncategorized_income_share = uncat / inc
        if uncat / inc > 0.5:
            snap.warnings.append(
                f"{uncat/inc:.0%} of income in the last 90 days is uncategorized in Era. Card payments or transfers "
                "between your own accounts may be counted as income, which overstates the surplus. "
                "Categorize transfers in Era for an accurate number.")

    if include_holdings:
        try:
            cursor = None
            for _ in range(10):
                args = {"limit": 100}
                if cursor:
                    args["cursor"] = cursor
                h = client.call("holdings__list_holdings", args)
                for row in h.get("holdings", h.get("items", [])) or []:
                    eh = parse_holding(row)
                    if eh:
                        snap.holdings.append(eh)
                cursor = h.get("next_cursor") or h.get("cursor")
                if not cursor:
                    break
            if not snap.holdings:
                snap.holdings_note = ("No investment holdings in Era yet. Connect your brokerage in Era "
                                      "and they'll appear here automatically.")
        except EraError as e:
            snap.holdings_note = f"Holdings not imported: {e}"
    return snap


class EraCache:
    """Caches the Era snapshot so page loads don't hit Era every time."""

    def __init__(self, ttl: float = 900):
        self.ttl = ttl
        self.snap: EraSnapshot | None = None
        self.t = 0.0
        self.error: str | None = None
        self.lock = threading.Lock()

    def get(self, settings: dict, force: bool = False) -> EraSnapshot | None:
        key = get_api_key()
        if not key or not settings.get("enabled", True):
            return None
        with self.lock:
            if force or self.snap is None or time.time() - self.t > self.ttl:
                try:
                    c = EraClient(key, settings.get("url", DEFAULT_URL))
                    self.snap = pull(c, settings.get("import_holdings", True))
                    self.error = None
                except Exception as e:  # keep serving the last good snapshot
                    self.error = str(e)
                self.t = time.time()
            return self.snap


# ---------------------------------------------------------------------------
# terminal -> Era
# ---------------------------------------------------------------------------

def note_text(report, moves, cash_note: str = "") -> str:
    lines = [f"Investment terminal portfolio as of {dt.date.today().isoformat()} (from btcterm):",
             f"Total value ${report.nav:,.0f}; cash in terminal ${report.cash:,.0f}; "
             f"BTC-equivalent exposure {report.btc_equiv_coins:.3f} BTC (${report.btc_equiv_usd:,.0f}); "
             f"preferred dividend income ${report.annual_income:,.0f}/yr."]
    lines.append("Positions:")
    for h in report.holdings:
        cost = f", cost ${h.cost:,.2f}" if h.cost == h.cost else ""
        pnl = f", P&L ${h.pnl:,.0f}" if h.pnl == h.pnl else ""
        lines.append(f"- {h.label}: {h.qty:g} @ ${h.price:,.2f} = ${h.value:,.0f}{cost}{pnl}")
    if moves:
        lines.append("Top suggested moves (heuristic, not advice):")
        for m in moves[:5]:
            lines.append(f"- [{m.conviction}] {m.title}. Size: {m.size}")
    if cash_note:
        lines.append(cash_note)
    return "\n".join(lines)


def push(client: EraClient, report, moves, *, value_not_in_era: float) -> dict:
    """Create/update the manual brokerage account and the portfolio note.
    Returns what was written."""
    st = load_state()
    key = st.get("account_group_key")
    if key:
        # make sure it still exists (the person may have deleted it in Era)
        acc = client.call("accounts__list_financial_accounts", {"include_hidden": True})
        if not any(a.get("account_group_key") == key for a in acc.get("accounts", [])):
            key = None
    if not key:
        res = client.call("accounts__manage_account", {
            "action": "create", "account_name": PUSH_ACCOUNT_NAME, "account_type": "brokerage",
            "currency": "USD", "institution_name": "btcterm", "simulation_mode": "live",
            "initial_balance_minor_units": int(round(value_not_in_era * 100))})
        key = _first(res, "account_group_key", "account.account_group_key", "account_id", "account.account_id")
        if not key:
            raise EraError(f"Era didn't return the new account's key: {str(res)[:200]}")
        st["account_group_key"] = key
    else:
        client.call("accounts__manage_account", {
            "action": "set_balance", "account_group_key": key,
            "amount_minor_units": int(round(value_not_in_era * 100)), "balance_currency": "USD"})
    text = note_text(report, moves)
    client.call("knowledge__remember", {
        "slug": NOTE_SLUG, "category": "assets-and-debts", "source": "imported", "confidence": "observed",
        "answer": {"answer_type": "text-multiline", "text": text}, "tags": ["btcterm", "investments"]})
    st["last_push"] = dt.datetime.now().isoformat(timespec="seconds")
    st["last_push_value"] = value_not_in_era
    save_state(st)
    return {"account_group_key": key, "balance": value_not_in_era, "note_chars": len(text),
            "pushed_at": st["last_push"]}
