"""The MCP server (human_mcp.py) against a fake human service. No network, no wallet."""
import base64
import json
import pathlib
import subprocess
import sys

import httpx
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from human_mcp import HumanMcp, TOOLS, price_of  # noqa: E402


class FakeService:
    def __init__(self, price_units=1_000_000, probe_status=402):
        self.calls = []
        self.price_units = price_units
        self.probe_status = probe_status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, dict(request.url.params), body))
        path = request.url.path
        if path == "/":
            return httpx.Response(200, json={"service": "x", "open_slots": 3, "offers": {"closed": {"price_usdc": 1}},
                                             "secret_internal": "not forwarded"})
        if path == "/ask/free":
            return httpx.Response(200, json={"job_id": "ab" * 8, "status": "open", "kind": "free"})
        if path.startswith("/jobs/"):
            return httpx.Response(200, json={"job_id": path[6:], "status": "answered", "answer": "sincere"})
        if self.probe_status == 422:
            return httpx.Response(422, json={"error": "invalid_request", "message": "Nothing was charged."})
        challenge = {"x402Version": 2, "accepts": [{"amount": str(self.price_units), "payTo": "0x" + "ab" * 20}]}
        return httpx.Response(402, json=challenge)


def make(price_units=1_000_000, max_usdc=5.0, key="0xabc", probe_status=402, **kw):
    svc = FakeService(price_units, probe_status)
    paid = []

    async def payer(path, body, params):
        paid.append((path, body, params))
        return httpx.Response(200, json={"job_id": "cd" * 8, "status": "open", "price_usdc": 1.0})

    app = HumanMcp("http://svc", http=httpx.Client(transport=httpx.MockTransport(svc)), private_key=key,
                   max_usdc=max_usdc, payer=payer, **kw)
    return app, svc, paid


def call(app, name, **args):
    out = app.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    result = out["result"]
    return result["isError"], json.loads(result["content"][0]["text"])


def test_initialize_lists_tools_and_ignores_notifications():
    app, _, _ = make()
    init = app.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
    assert init["result"]["protocolVersion"] == "2024-11-05" and "tools" in init["result"]["capabilities"]
    assert app.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    names = [t["name"] for t in app.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]]
    assert names == ["human_service_info", "ask_human", "get_human_answer", "request_human_quote", "accept_human_quote"]
    assert all(t["inputSchema"]["type"] == "object" and len(t["description"]) > 40 for t in TOOLS)
    assert app.handle({"jsonrpc": "2.0", "id": 3, "method": "nope"})["error"]["code"] == -32601


def test_info_forwards_only_the_public_summary():
    app, _, _ = make()
    err, data = call(app, "human_service_info")
    assert not err and data["open_slots"] == 3 and "secret_internal" not in data and data["docs"].endswith("/llms.txt")


def test_free_question_needs_no_wallet_and_no_payment():
    app, svc, paid = make(key=None)
    err, data = call(app, "ask_human", question="Which?", options=["a", "b"], free=True)
    assert not err and data["job_id"] == "ab" * 8 and paid == []
    assert svc.calls[-1][1] == "/ask/free" and svc.calls[-1][3] == {"question": "Which?", "options": ["a", "b"]}


def test_paid_question_without_a_wallet_explains_how_and_calls_nothing():
    app, svc, paid = make(key=None)
    app.payer = None                                       # no wallet and no payer: nothing can be paid
    err, data = call(app, "ask_human", question="Which?", options=["a", "b"])
    assert err and "EVM_PRIVATE_KEY" in data["error"] and "free=true" in data["error"]
    assert svc.calls == [] and paid == []


@pytest.mark.parametrize("args,path", [({"options": ["a", "b"]}, "/ask/closed"), ({}, "/ask/open"),
                                       ({"rush": True}, "/ask/rush")])
def test_paid_question_goes_to_the_right_route_and_pays_once(args, path):
    app, svc, paid = make()
    err, data = call(app, "ask_human", question="Which?", **args)
    assert not err and data["paid_usdc"] == 1.0 and [p[0] for p in paid] == [path]
    assert svc.calls[0][1] == path                        # the unpaid probe went to the same route first


def test_a_price_over_the_cap_is_refused_before_paying():
    app, _, paid = make(price_units=9_000_000, max_usdc=5)
    err, data = call(app, "ask_human", question="Which?", options=["a", "b"])
    assert err and "over your limit" in data["error"] and paid == []


def test_a_refused_request_costs_nothing_and_shows_the_reason():
    app, _, paid = make(probe_status=422)
    err, data = call(app, "ask_human", question="Which?", options=["a", "b"])
    assert err and "invalid_request" in data["error"] and paid == []


def test_wait_is_capped_and_passed_on():
    app, svc, _ = make()
    err, data = call(app, "get_human_answer", job_id="ab" * 8, wait_seconds=500)
    assert not err and data["answer"] == "sincere" and svc.calls[-1][2] == {"wait": "55.0"}
    call(app, "get_human_answer", job_id="ab" * 8)
    assert svc.calls[-1][2] == {}


def test_callback_url_from_the_environment_is_sent_along():
    app, svc, _ = make(callback_url="https://me.example/hook")
    call(app, "ask_human", question="Which?", options=["a", "b"], free=True)
    assert svc.calls[-1][3]["callback_url"] == "https://me.example/hook"


def test_quote_and_accept_use_the_quote_routes():
    app, svc, paid = make()
    assert not call(app, "request_human_quote", question="Call them", budget_usdc=20)[0]
    assert not call(app, "accept_human_quote", job_id="ab" * 8)[0]
    assert [p[0] for p in paid] == ["/quote/request", "/quote/accept"] and paid[1][2] == {"job_id": "ab" * 8}


def test_unknown_tool_and_bad_arguments_are_errors_not_crashes():
    app, _, _ = make()
    assert call(app, "nope")[0]
    err, data = call(app, "ask_human", wrong="x")
    assert err and "Bad arguments" in data["error"]


def test_price_is_read_from_the_challenge_body_or_header():
    assert price_of({"accepts": [{"amount": "3000000"}]}) == 3.0 and price_of({}) is None
    r = httpx.Response(402, json={}, headers={"payment-required": base64.b64encode(
        json.dumps({"accepts": [{"amount": "1000000"}]}).encode()).decode()})
    assert price_of(HumanMcp._challenge(r)) == 1.0


def test_stdio_server_answers_over_the_real_protocol():
    lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
             {"jsonrpc": "2.0", "method": "notifications/initialized"},
             {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    out = subprocess.run([sys.executable, "-I", str(ROOT / "human_mcp.py")], capture_output=True, text=True,
                         input="\n".join(json.dumps(m) for m in lines) + "\nnot json\n", timeout=30)
    replies = [json.loads(x) for x in out.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2, None] and replies[2]["error"]["code"] == -32700
    assert len(replies[1]["result"]["tools"]) == 5
