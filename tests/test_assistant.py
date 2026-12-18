import json

import anthropic
from fastapi.testclient import TestClient

from btcterm import assistant as AI
from btcterm import era as E
from btcterm.portfolio import EXAMPLE

import fake_anthropic
from fake_era import KEY as ERA_KEY, make_app as make_era
from test_era import _serve


def _events(resp_text):
    return [json.loads(l[5:].strip()) for l in resp_text.splitlines() if l.startswith("data:")]


def test_chat_runs_tools_reads_era_and_streams(tmp_path, monkeypatch):
    monkeypatch.setattr(E, "SECRETS", tmp_path / "secrets.json")
    monkeypatch.setattr(E, "STATE", tmp_path / "state.json")
    monkeypatch.delenv("ERA_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    fake = fake_anthropic.make_app()
    s1, api_url = _serve(fake)
    era = make_era()
    s2, era_url = _serve(era)
    monkeypatch.setattr(AI, "make_client", lambda: anthropic.Anthropic(api_key="test", base_url=api_url))
    try:
        from btcterm.web.server import create_app
        pf = tmp_path / "pf.yaml"; pf.write_text(EXAMPLE)
        c = TestClient(create_app(demo=True, portfolio_path=str(pf)))
        c.put("/api/era", json={"api_key": ERA_KEY, "url": era_url})
        r = c.post("/api/chat", json={"message": "What should I do?", "page": "moves"})
        evs = _events(r.text)
        types = [e["type"] for e in evs]
        assert types[0] == "start" and types[-1] == "done", evs
        assert [e["name"] for e in evs if e["type"] == "tool"] == ["get_portfolio", "era_query", "era_query"]
        assert "".join(e["text"] for e in evs if e["type"] == "text").startswith("**Answer:**")
        # request 1: model, fallbacks, cached system, eager tool inputs
        b1 = fake.state.requests[0]["body"]
        assert b1["model"] == "claude-opus-5-5" and b1["fallbacks"] == "default"
        assert "server-side-fallback-2026-07-01" in fake.state.requests[0]["headers"].get("anthropic-beta", "")
        assert all(t.get("eager_input_streaming") for t in b1["tools"])
        assert "moves page" in b1["messages"][0]["content"]
        # request 2 carries the tool results: portfolio data, real Era data, and a refusal of the write tool
        results = {x["tool_use_id"]: x for x in fake.state.requests[1]["body"]["messages"][-1]["content"]}
        assert '"nav"' in results["toolu_1"]["content"]
        assert "45000" in results["toolu_2"]["content"]
        assert "isn't allowed" in results["toolu_3"]["content"]
        assert not any(n == "accounts__manage_account" for n, _ in era.state.calls)
        # the conversation continues with history
        cid = evs[0]["conversation_id"]
        r2 = c.post("/api/chat", json={"message": "and then?", "conversation_id": cid})
        assert _events(r2.text)[-1]["type"] == "done"
        # user, assistant(tools), results, assistant(text), user, assistant(tools), results
        assert [m["role"] for m in fake.state.requests[-1]["body"]["messages"]] == ["user", "assistant", "user", "assistant", "user", "assistant", "user"]
    finally:
        s1.should_exit = s2.should_exit = True


def test_invalid_tool_input_is_reported_not_run():
    assert AI._valid("run_scenario", {}) == "missing btc_moves"
    assert AI._valid("run_scenario", {"btc_moves": "x"}) == "btc_moves has the wrong type"
    assert AI._valid("screen_premium", {"symbol": "MSTR", "type": "nope"}).startswith("type must be")
    assert AI._valid("get_option_chain", {"symbol": "MSTR", "bogus": 1}) == "unknown field bogus"
    assert AI._valid("get_option_chain", {"symbol": "MSTR"}) is None
