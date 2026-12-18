"""A stand-in for the Anthropic Messages API (streaming only) for tests.
Turn 1 calls tools; turn 2 answers in text."""
import json

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse


def _sse(ev):
    return f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n"


def make_app():
    app = FastAPI()
    app.state.requests = []

    @app.post("/v1/messages")
    async def messages(req: Request):
        body = await req.json()
        app.state.requests.append({"body": body, "headers": dict(req.headers)})
        last = body["messages"][-1]
        has_results = isinstance(last["content"], list) and any(
            isinstance(c, dict) and c.get("type") == "tool_result" for c in last["content"])
        msg = {"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"], "content": [],
               "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1200, "output_tokens": 1}}

        def gen():
            yield _sse({"type": "message_start", "message": msg})
            if not has_results:
                calls = [("toolu_1", "get_portfolio", {}),
                         ("toolu_2", "era_query", {"tool": "insights__get_cash_flow_summary",
                                                    "arguments": {"window": "last_90_days"}}),
                         ("toolu_3", "era_query", {"tool": "accounts__manage_account", "arguments": {"action": "delete"}})]
                for i, (tid, name, inp) in enumerate(calls):
                    yield _sse({"type": "content_block_start", "index": i,
                                "content_block": {"type": "tool_use", "id": tid, "name": name, "input": {}}})
                    yield _sse({"type": "content_block_delta", "index": i,
                                "delta": {"type": "input_json_delta", "partial_json": json.dumps(inp)}})
                    yield _sse({"type": "content_block_stop", "index": i})
                stop = "tool_use"
            else:
                text = "**Answer:** keep cash.\n\n| Item | Value |\n|---|---|\n| NAV | $1 |"
                yield _sse({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
                for piece in (text[:10], text[10:]):
                    yield _sse({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": piece}})
                yield _sse({"type": "content_block_stop", "index": 0})
                stop = "end_turn"
            yield _sse({"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                        "usage": {"output_tokens": 42}})
            yield _sse({"type": "message_stop"})

        return StreamingResponse(gen(), media_type="text/event-stream")

    return app
