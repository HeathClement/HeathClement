"""A stand-in Era MCP server (Streamable HTTP, JSON-RPC) for tests.
Shapes mirror real Era responses; numbers are made up."""
import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

KEY = "test-key-1234"


def make_app(holdings=None, sse=True):
    app = FastAPI()
    calls = []
    app.state.calls = calls

    accounts = {"accounts": [
        {"account_group_key": "uagr_chk", "name": "Checking", "institution": "Bank", "type": "Checking",
         "balance": {"current": 60000.0, "currency": "USD"}, "simulation_mode": "live"},
        {"account_group_key": "uagr_sav", "name": "Savings", "institution": "Bank", "type": "Savings",
         "balance": {"current": 20000.0, "currency": "USD"}, "simulation_mode": "live"},
        {"account_group_key": "uagr_cc", "name": "Card", "institution": "Bank", "type": "CreditCard",
         "balance": {"current": 5000.0, "currency": "USD"}, "simulation_mode": "live"},
    ], "total_count": 3}
    cash_flow = {"income": {"total": {"amount": 45000.0, "currency_code": "USD"},
                            "categories": [{"category_key": "salary", "amount": {"amount": 45000.0, "currency_code": "USD"}}]},
                 "expense": {"total": {"amount": 24000.0, "currency_code": "USD"}, "categories": []},
                 "net": {"amount": 21000.0, "currency_code": "USD"}}

    def tool(name, args):
        calls.append((name, args))
        if name == "accounts__list_financial_accounts":
            return accounts
        if name == "insights__get_cash_flow_summary":
            return cash_flow
        if name == "holdings__list_holdings":
            return {"holdings": holdings or []}
        if name == "accounts__manage_account":
            if args["action"] == "create":
                accounts["accounts"].append({"account_group_key": "uagr_new", "name": args["account_name"],
                                             "type": "Brokerage", "balance": {"current": args.get("initial_balance_minor_units", 0) / 100,
                                                                             "currency": "USD"}, "simulation_mode": "live"})
                return {"account_group_key": "uagr_new"}
            return {"ok": True}
        if name == "knowledge__remember":
            return {"saved": True}
        raise KeyError(name)

    @app.post("/")
    async def root():
        return Response(status_code=404)

    @app.post("/mcp")
    async def mcp(req: Request):
        if req.headers.get("authorization") != f"Bearer {KEY}":
            return Response(status_code=401)
        msg = await req.json()
        if "id" not in msg:
            return Response(status_code=202)
        m = msg["method"]
        if m == "initialize":
            return JSONResponse({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": "2025-06-18", "capabilities": {}}},
                                headers={"Mcp-Session-Id": "sess-1"})
        if m == "tools/list":
            names = ["accounts__list_financial_accounts", "insights__get_cash_flow_summary", "holdings__list_holdings",
                     "accounts__manage_account", "knowledge__remember"]
            res = {"tools": [{"name": n} for n in names]}
        elif m == "tools/call":
            p = msg["params"]
            res = {"content": [{"type": "text", "text": json.dumps(tool(p["name"], p.get("arguments", {})))}]}
        else:
            res = {}
        body = {"jsonrpc": "2.0", "id": msg["id"], "result": res}
        if sse:
            async def gen():
                yield ": ping\n\n"
                yield "data: " + json.dumps(body) + "\n\n"
            return StreamingResponse(gen(), media_type="text/event-stream")
        return JSONResponse(body)

    return app
