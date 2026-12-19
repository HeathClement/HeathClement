"""In-app AI assistant: Claude with read-only tools over the terminal's own data
(market, options, portfolio, suggested moves, scenarios) and over Era (bank
accounts, cash flow, spending, holdings).

Runs a streaming tool loop on the Anthropic Messages API from this machine.
Credentials, in order: an API key saved on the Settings page
(~/.btcterm/secrets.json), then whatever the SDK finds itself
(ANTHROPIC_API_KEY, or a profile from `ant auth login`).
Billed to your Anthropic API account, separately from a Claude.ai plan.
"""
from __future__ import annotations

import dataclasses
import json
import math
import os
import threading
import time
import uuid
from typing import Any, Callable, Iterator

from . import era as E

MODEL = "claude-opus-5-5"
MAX_TURNS = 12

SYSTEM = """You are the analyst built into btcterm, a personal market terminal for Strategy (MSTR), \
bitcoin, the Strategy and Strive perpetual preferreds (STRF, STRC, STRK, STRD, SATA, SATS), Strive (ASST) \
and their options. You work for one person, the owner of this portfolio.

Use the tools to look things up rather than guessing: market data, option chains, the person's portfolio, \
the terminal's ranked suggested moves, scenarios, and their bank accounts and cash flow from Era. \
Call several tools in parallel when you need several things. Cite the numbers you used.

How to answer:
- Lead with the answer or recommendation, then the reasoning, then the risks. Be concise; use short \
paragraphs, bullets or a small table when comparing options.
- Size ideas to the person's actual portfolio and cash flow when you have them, and say what would \
change your mind.
- "Keep cash" and "do nothing" are legitimate answers; say so when nothing has a clear edge.
- Data can be delayed or stale (the tools report data warnings and config as-of dates); mention it \
when it matters.
- You can't place trades or change anything; you only read. This is analysis, not personalized \
investment advice, and the person makes the decisions."""


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------

def get_api_key() -> str | None:
    return E._read_json(E.SECRETS).get("anthropic_api_key") or None


def set_api_key(key: str | None) -> None:
    s = E._read_json(E.SECRETS)
    if key:
        s["anthropic_api_key"] = key.strip()
    else:
        s.pop("anthropic_api_key", None)
    E._write_private(E.SECRETS, s)


def make_client():
    import anthropic

    key = get_api_key()
    return anthropic.Anthropic(api_key=key) if key else anthropic.Anthropic()


def test_connection() -> dict:
    """One tiny request to check the credentials and billing actually work."""
    import anthropic
    try:
        client = make_client()
        client.messages.create(model=MODEL, max_tokens=16, output_config={"effort": "low"},
                               messages=[{"role": "user", "content": "Reply with: ok"}])
        return {"ok": True, "message": "Connected. The analyst is ready."}
    except anthropic.AuthenticationError:
        return {"ok": False, "message": "That key was rejected. Copy it again from console.anthropic.com → API keys (it starts with sk-ant-)."}
    except anthropic.PermissionDeniedError as e:
        return {"ok": False, "message": f"The key works but lacks access: {e.message}"}
    except anthropic.BadRequestError as e:
        msg = str(e.message)
        if "credit" in msg.lower() or "billing" in msg.lower():
            return {"ok": False, "message": "The key works, but the account has no credits. Add credits in console.anthropic.com → Billing."}
        return {"ok": False, "message": f"API error: {msg}"}
    except anthropic.APIConnectionError:
        return {"ok": False, "message": "Couldn't reach api.anthropic.com. Check your internet connection."}
    except anthropic.APIStatusError as e:
        return {"ok": False, "message": f"API error {e.status_code}: {e.message}"}
    except Exception as e:  # e.g. no credentials at all
        return {"ok": False, "message": f"No credentials found: paste an API key. ({str(e)[:120]})"}


def credentials_status() -> dict:
    import os

    if get_api_key():
        return {"configured": True, "source": "saved key"}
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return {"configured": True, "source": "environment"}
    try:  # an `ant auth login` profile is picked up by the SDK on its own
        from pathlib import Path

        if any((Path.home() / ".config" / "anthropic").glob("**/*")):
            return {"configured": True, "source": "ant auth login"}
    except Exception:
        pass
    return {"configured": False, "source": None}


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def _clean(o: Any) -> Any:
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        return {f.name: _clean(getattr(o, f.name)) for f in dataclasses.fields(o)}
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if hasattr(o, "to_dict") and hasattr(o, "columns"):  # DataFrame
        return [_clean(r) for r in o.to_dict(orient="records")]
    if isinstance(o, float):
        return round(o, 6) if math.isfinite(o) else None
    if hasattr(o, "item"):  # numpy scalar
        return _clean(o.item())
    if hasattr(o, "isoformat"):
        return o.isoformat()
    return o


def _obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": False}


TOOL_DEFS = [
    {"name": "get_market_snapshot",
     "description": "Current prices, returns, volatility, beta to BTC, MSTR/ASST mNAV and treasury metrics, "
                    "preferred yields, ~30-day options positioning, scanner signals and data warnings.",
     "input_schema": _obj({})},
    {"name": "get_suggested_moves",
     "description": "The terminal's ranked suggested moves (conviction 0-100, size, payoff, reasons, risks), "
                    "sized to the person's portfolio and Era cash flow. Includes keep-cash and do-nothing.",
     "input_schema": _obj({})},
    {"name": "get_portfolio",
     "description": "The person's holdings marked to market (P&L, greeks, BTC-equivalent exposure, income), "
                    "allocation vs targets, alerts, and a BTC -50%..+50% scenario table.",
     "input_schema": _obj({})},
    {"name": "run_scenario",
     "description": "Portfolio P&L for custom BTC moves, with an optional implied-vol shift and days forward. "
                    "Holdings move by their beta to BTC; options are repriced.",
     "input_schema": _obj({
         "btc_moves": {"type": "array", "items": {"type": "number"},
                       "description": "BTC moves as decimals, e.g. [-0.3, 0, 0.25]"},
         "iv_shift": {"type": "number", "description": "Vol shift as a decimal, e.g. 0.1 = +10 vol points"},
         "days": {"type": "integer", "description": "Days forward (theta)"}}, ["btc_moves"])},
    {"name": "get_option_chain",
     "description": "Options for one underlying and expiry (nearest ~30 days if omitted): summary (ATM IV, "
                    "expected move, skew, put/call, max pain, walls, gamma) and strikes near spot with greeks.",
     "input_schema": _obj({
         "symbol": {"type": "string", "description": "MSTR, BTC, ASST, ..."},
         "expiry": {"type": "string", "description": "YYYY-MM-DD; omit for ~30 days"},
         "width": {"type": "number", "description": "Strike range around spot, decimal (default 0.2)"}}, ["symbol"])},
    {"name": "screen_premium",
     "description": "Covered calls / cash-secured puts ranked by annualized yield at the bid, with breakeven, "
                    "cushion and probability of keeping the premium.",
     "input_schema": _obj({
         "symbol": {"type": "string"},
         "type": {"type": "string", "enum": ["put", "call", "both"]},
         "max_dte": {"type": "integer"},
         "min_delta": {"type": "number"}, "max_delta": {"type": "number"}}, ["symbol"])},
    {"name": "get_term_structure",
     "description": "ATM implied vol, expected move and skew for each expiry of an underlying.",
     "input_schema": _obj({"symbol": {"type": "string"}}, ["symbol"])},
    {"name": "update_goals",
     "description": "Save the person's investment goals when they tell you them (or ask you to change them). "
                    "These steer the terminal's suggested moves. Only call this for goals the person actually stated.",
     "input_schema": _obj({
         "objective": {"type": "string", "enum": ["income", "growth", "btc", "balanced"],
                       "description": "income = maximize income; growth; btc = accumulate bitcoin exposure; balanced"},
         "income_target_monthly": {"type": "number", "description": "Monthly income goal in USD"},
         "risk": {"type": "string", "enum": ["low", "medium", "high"]},
         "notes": {"type": "string", "description": "Other goals or constraints in the person's words"}})},
    {"name": "era_query",
     "description": "Read the person's Era data (banks, cards, cash flow, spending, transactions, recurring "
                    "charges, holdings). Read-only. Pass an Era tool name and its arguments, e.g. "
                    "{'tool': 'insights__get_cash_flow_summary', 'arguments': {'window': 'last_90_days'}}. "
                    "Allowed tools: " + ", ".join(sorted({
                        "accounts__list_financial_accounts", "insights__get_cash_flow_summary",
                        "insights__get_cash_flow", "insights__analyze_spending",
                        "insights__compare_spending_periods", "insights__forecast_spending",
                        "transactions__search_transactions", "transactions__list_transactions",
                        "transactions__list_recurring_charges", "holdings__list_holdings",
                        "holdings__get_holdings_summary", "knowledge__get_financial_context_and_overview"})),
     "input_schema": _obj({"tool": {"type": "string"}, "arguments": {"type": "object"}}, ["tool"])},
]
ERA_READ_TOOLS = {
    "accounts__list_financial_accounts", "insights__get_cash_flow_summary", "insights__get_cash_flow",
    "insights__analyze_spending", "insights__compare_spending_periods", "insights__forecast_spending",
    "transactions__search_transactions", "transactions__list_transactions", "transactions__list_recurring_charges",
    "holdings__list_holdings", "holdings__get_holdings_summary", "knowledge__get_financial_context_and_overview",
}
for t in TOOL_DEFS:
    t["eager_input_streaming"] = True  # streamed requests: inputs stream as generated; validated in _valid()
TOOL_LABELS = {
    "get_market_snapshot": "Reading the market", "get_suggested_moves": "Checking suggested moves",
    "get_portfolio": "Looking at your portfolio", "run_scenario": "Running scenarios",
    "get_option_chain": "Pulling the option chain", "screen_premium": "Screening option premium",
    "get_term_structure": "Checking the vol term structure", "era_query": "Reading Era",
    "update_goals": "Saving your goals",
}


def _valid(name: str, args: Any) -> str | None:
    """Validate a parsed tool input (eager streaming disables server-side checks)."""
    if not isinstance(args, dict):
        return "input is not an object"
    schema = next(t for t in TOOL_DEFS if t["name"] == name)["input_schema"]
    for r in schema.get("required", []):
        if r not in args:
            return f"missing {r}"
    types = {"string": str, "number": (int, float), "integer": int, "array": list, "object": dict}
    for k, v in args.items():
        spec = schema["properties"].get(k)
        if spec is None:
            return f"unknown field {k}"
        if not isinstance(v, types[spec["type"]]) or isinstance(v, bool):
            return f"{k} has the wrong type"
        if spec.get("enum") and v not in spec["enum"]:
            return f"{k} must be one of {spec['enum']}"
    return None


class Toolbox:
    """Executes tools against the running app. `ctx` is a callable returning
    the app's latest computed state (snapshot, report, moves, ...)."""

    def __init__(self, ctx: Callable[[], dict], provider, cfg, save_goals: Callable[[dict], dict] | None = None):
        self.ctx, self.p, self.cfg, self.save_goals = ctx, provider, cfg, save_goals

    def run(self, name: str, args: dict) -> Any:
        from . import options as O
        from .engine import option_view
        from .portfolio import scenario_grid

        if name == "get_market_snapshot":
            c = self.ctx()
            s = c["snap"]
            return {"as_of": s.asof, "quotes": {k: {kk: v.get(kk) for kk in ("price", "change_pct", "name")}
                                               for k, v in s.quotes.items() if "error" not in v},
                    "tech": s.tech, "treasury": s.treasury, "preferreds": s.prefs,
                    "options_30d": {k: v.summary for k, v in s.vol.items()},
                    "signals": s.signals, "stale_config": s.stale, "errors": s.errors,
                    "data_source": self.p.name}
        if name == "get_suggested_moves":
            return [m.to_dict() for m in self.ctx()["moves"]]
        if name == "get_portfolio":
            c = self.ctx()
            r = c["report"]
            if r is None:
                return {"note": "No portfolio entered yet. The person can add holdings on the Portfolio page."}
            return {"nav": r.nav, "cash": r.cash, "btc_equiv_usd": r.btc_equiv_usd,
                    "btc_equiv_coins": r.btc_equiv_coins, "annual_dividend_income": r.annual_income,
                    "totals": r.totals, "holdings": r.holdings, "allocation": r.weights.reset_index(),
                    "alerts": r.alerts, "notes": r.guidance, "scenario": c["grid"]}
        if name == "run_scenario":
            r = self.ctx()["report"]
            if r is None:
                return {"note": "No portfolio entered yet."}
            moves = [float(m) for m in args["btc_moves"]][:15]
            g = scenario_grid(r, moves, float(args.get("iv_shift", 0)), int(args.get("days", 0)), self.cfg.risk_free)
            return {"nav": r.nav, "rows": g}
        if name == "get_option_chain":
            sym = args["symbol"].upper()
            v = option_view(self.p, self.cfg, sym, args.get("expiry"))
            if v is None:
                return {"note": f"No listed options for {sym}."}
            w = float(args.get("width", 0.2))
            ch = v.chain[(v.chain["strike"] >= v.spot * (1 - w)) & (v.chain["strike"] <= v.spot * (1 + w))]
            cols = ["type", "strike", "bid", "ask", "mid", "volume", "open_interest", "iv", "delta", "theta"]
            return {"symbol": sym, "expiry": v.expiry, "spot": v.spot, "contract_size": v.multiplier,
                    "expiries": self.p.expirations(sym)[:16], "summary": v.summary, "strikes": ch[cols].head(80)}
        if name == "screen_premium":
            import datetime as dt
            import pandas as pd
            sym = args["symbol"].upper()
            spot = self.p.option_spot(sym)
            frames = []
            for e in self.p.expirations(sym):
                d = (dt.date.fromisoformat(e) - dt.date.today()).days
                if 1 <= d <= int(args.get("max_dte", 60)):
                    df = O.enrich_chain(self.p.chain(sym, e), spot, e, self.cfg.risk_free)
                    df["expiry"] = e
                    frames.append(df)
            if not frames:
                return {"note": f"No {sym} options in that window."}
            sc = O.premium_screen(pd.concat(frames, ignore_index=True), spot,
                                  float(args.get("min_delta", 0.10)), float(args.get("max_delta", 0.35)))
            typ = args.get("type", "both")
            if typ != "both":
                sc = sc[sc["type"] == typ]
            cols = ["strategy", "expiry", "dte", "strike", "delta", "iv", "premium", "price_basis", "period_yield", "ann_yield",
                    "breakeven", "cushion", "p_profit", "open_interest"]
            return {"symbol": sym, "spot": spot, "rows": sc[cols].head(20)}
        if name == "get_term_structure":
            return O.term_structure(self.p, args["symbol"].upper(), self.cfg.risk_free, 12)
        if name == "update_goals":
            if not self.save_goals:
                return {"error": "Goals can't be saved here."}
            return {"saved": self.save_goals(args),
                    "note": "Saved. The suggested moves now follow these goals; tell the person what changed."}
        if name == "era_query":
            tool = args["tool"]
            if tool not in ERA_READ_TOOLS:
                return {"error": f"{tool} isn't allowed here (read-only tools only): {sorted(ERA_READ_TOOLS)}"}
            key = E.get_api_key()
            if not key:
                return {"error": "Era isn't connected. The person can add an Era API key on the Settings page."}
            es = {**{"url": E.DEFAULT_URL}, **(self.cfg.raw.get("era") or {})}
            return E.EraClient(key, es.get("url", E.DEFAULT_URL)).call(tool, args.get("arguments") or {})
        raise KeyError(name)


# ---------------------------------------------------------------------------
# Conversations and the streaming loop
# ---------------------------------------------------------------------------

class ChatStore:
    """Conversations saved as JSON in ~/.btcterm/chats/, so they survive restarts and updates.

    Each file holds the exact API history (thinking blocks included, so a resumed
    chat continues correctly) plus a display transcript for the panel."""

    def __init__(self, folder: Path | None = None):
        self.dir = folder or (E.HOME / "chats")
        self._cache: dict[str, dict] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    @staticmethod
    def valid(cid: str | None) -> bool:
        return bool(cid) and len(cid) == 32 and all(c in "0123456789abcdef" for c in cid)

    def _path(self, cid: str) -> Path:
        return self.dir / f"{cid}.json"

    def get(self, cid: str | None) -> tuple[str, dict, threading.Lock]:
        with self._guard:
            if self.valid(cid) and cid in self._cache:
                return cid, self._cache[cid], self._locks[cid]
            chat = None
            if self.valid(cid) and self._path(cid).exists():
                try:
                    chat = json.loads(self._path(cid).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    chat = None
            if chat is None:
                cid = uuid.uuid4().hex
                now = time.time()
                chat = {"id": cid, "title": "", "created": now, "updated": 0, "messages": [], "transcript": []}
            self._cache[cid] = chat
            self._locks[cid] = threading.Lock()
            return cid, chat, self._locks[cid]

    def save(self, chat: dict) -> None:
        if not chat["transcript"]:
            return
        chat["updated"] = time.time()
        self.dir.mkdir(parents=True, exist_ok=True)
        data = dict(chat, messages=[_jsonable_message(m) for m in chat["messages"]])
        tmp = self._path(chat["id"]).with_suffix(".tmp")
        tmp.write_text(json.dumps(data, default=str), encoding="utf-8")
        os.replace(tmp, self._path(chat["id"]))
        try:
            os.chmod(self._path(chat["id"]), 0o600)
        except OSError:
            pass

    def list(self) -> list[dict]:
        out = []
        for f in self.dir.glob("*.json") if self.dir.exists() else []:
            try:
                c = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            out.append({"id": c["id"], "title": c.get("title") or "Untitled", "updated": c.get("updated", 0),
                        "turns": sum(1 for t in c.get("transcript", []) if t.get("role") == "user")})
        return sorted(out, key=lambda c: -c["updated"])

    def transcript(self, cid: str) -> dict | None:
        if not self.valid(cid):
            return None
        _, chat, _ = self.get(cid)
        if not chat["transcript"]:
            return None
        return {"id": chat["id"], "title": chat["title"], "updated": chat["updated"], "transcript": chat["transcript"]}

    def delete(self, cid: str) -> None:
        if not self.valid(cid):
            return
        with self._guard:
            self._cache.pop(cid, None)
            self._locks.pop(cid, None)
        try:
            self._path(cid).unlink()
        except OSError:
            pass


def _jsonable_message(m: dict) -> dict:
    """API history entries hold SDK block objects; store them as plain JSON the API accepts back."""
    content = m["content"]
    if isinstance(content, list):
        content = [b.model_dump(mode="json", exclude_none=True) if hasattr(b, "model_dump") else b for b in content]
    return {"role": m["role"], "content": content}


def _trim(result: Any, limit: int = 60000) -> str:
    s = json.dumps(_clean(result), default=str)
    return s if len(s) <= limit else s[:limit] + '..."[truncated]"'


GOAL_TEXT = {"income": "maximize income", "growth": "growth", "btc": "accumulate bitcoin exposure", "balanced": "balanced"}


def goals_note(goals: dict) -> str:
    if not goals:
        return ("No goals saved yet. If they come up, ask the person about their goals "
                "(income, growth, BTC accumulation; monthly income target) and save them with update_goals.")
    parts = [f"objective: {GOAL_TEXT.get(goals.get('objective'), goals.get('objective'))}"] if goals.get("objective") else []
    if goals.get("income_target_monthly"):
        parts.append(f"income target ${goals['income_target_monthly']:,.0f}/month")
    if goals.get("risk"):
        parts.append(f"risk tolerance: {goals['risk']}")
    if goals.get("notes"):
        parts.append(f"notes: {goals['notes']}")
    return "The person's saved goals: " + "; ".join(parts) + ". Optimize your recommendations for these."


def chat_stream(client, toolbox: Toolbox, history: list, user_text: str, page: str = "",
                goals: dict | None = None, resumed_after: float = 0) -> Iterator[dict]:
    """Run one user turn. Yields UI events: {"type": "text"|"tool"|"tool_done"|"thinking"|"done"|"error", ...}.
    `history` is appended in place, exactly as the API returned it (thinking blocks included)."""
    import anthropic

    note = "\n\n(" + (f"The person is looking at the {page} page. " if page else "") + goals_note(goals or {}) + ")"
    if resumed_after and resumed_after > 3600:
        note += ("\n(This conversation is resumed after "
                 + (f"{resumed_after / 86400:.0f} days" if resumed_after > 86400 else f"{resumed_after / 3600:.0f} hours")
                 + "; numbers from earlier tool results are out of date. Look them up again before relying on them.)")
    start = len(history)
    history.append({"role": "user", "content": user_text + note})
    json_retries = 0
    total = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}

    def rollback():  # leave history as it was before this turn, so the next one is valid
        del history[start:]
    for _ in range(MAX_TURNS):
        try:
            with client.beta.messages.stream(
                model=MODEL,
                max_tokens=32000,
                system=SYSTEM,
                tools=TOOL_DEFS,
                messages=history,
                thinking={"type": "adaptive"},
                output_config={"effort": "medium"},
                cache_control={"type": "ephemeral"},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            ) as stream:
                thinking_announced = False
                for event in stream:
                    if event.type == "content_block_start":
                        if event.content_block.type == "thinking" and not thinking_announced:
                            thinking_announced = True
                            yield {"type": "thinking"}
                        elif event.content_block.type == "tool_use":
                            yield {"type": "tool", "name": event.content_block.name,
                                   "label": TOOL_LABELS.get(event.content_block.name, event.content_block.name)}
                    elif event.type == "text":
                        yield {"type": "text", "text": event.text}
                response = stream.get_final_message()
            json_retries = 0
        except ValueError:
            # The SDK couldn't parse a streamed tool input at all; re-issue the turn (bounded).
            json_retries += 1
            if json_retries > 2:
                rollback()
                yield {"type": "error", "message": "The model produced an unreadable tool call. Please try again."}
                return
            continue
        except anthropic.AuthenticationError:
            rollback()
            yield {"type": "error", "message": "Anthropic rejected the credentials. Add an API key in Settings → AI assistant."}
            return
        except anthropic.RateLimitError:
            rollback()
            yield {"type": "error", "message": "Rate limited by the Anthropic API. Wait a minute and try again."}
            return
        except anthropic.APIStatusError as e:
            rollback()
            yield {"type": "error", "message": f"Anthropic API error {e.status_code}: {e.message}"}
            return
        except anthropic.APIConnectionError:
            rollback()
            yield {"type": "error", "message": "Couldn't reach the Anthropic API. Check your internet connection."}
            return

        history.append({"role": "assistant", "content": response.content})
        u = response.usage
        total["input"] += u.input_tokens or 0
        total["output"] += u.output_tokens or 0
        total["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
        total["cache_write"] += getattr(u, "cache_creation_input_tokens", 0) or 0

        if response.stop_reason == "pause_turn":
            continue
        tool_uses = [b for b in response.content if b.type == "tool_use"]
        if response.stop_reason == "refusal":
            rollback()
            yield {"type": "error", "message": "The model declined this request."}
            return
        if not tool_uses:
            yield {"type": "done", "usage": total}
            return
        if response.stop_reason == "max_tokens":
            rollback()
            yield {"type": "error", "message": "The answer ran past the length limit. Try a narrower question."}
            return

        results = []
        for b in tool_uses:
            problem = _valid(b.name, b.input)
            if problem:
                results.append({"type": "tool_result", "tool_use_id": b.id, "is_error": True,
                                "content": json.dumps({"INVALID_JSON": json.dumps(b.input, default=str), "problem": problem})})
                continue
            try:
                out = toolbox.run(b.name, b.input)
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": _trim(out)})
            except Exception as e:  # report, let the model recover
                results.append({"type": "tool_result", "tool_use_id": b.id, "is_error": True, "content": str(e)[:2000]})
            yield {"type": "tool_done", "name": b.name}
        history.append({"role": "user", "content": results})
    rollback()
    yield {"type": "error", "message": "Stopped after too many tool steps. Try a more specific question."}
