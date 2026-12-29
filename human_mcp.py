"""MCP server for Request a Human: lets any MCP client (Claude, IDE agents, agent frameworks) ask a real person.

Run it over stdio (what MCP clients start for you):

    uvx request-a-human-mcp          (or: pip install request-a-human-mcp, then request-a-human-mcp)
    python human_mcp.py              (from a checkout)

Environment:
    HUMAN_SERVER     API address (default https://agents.requestahuman.com)
    EVM_PRIVATE_KEY  key of a SEPARATE buyer wallet holding a little USDC on Base. Without it only the free tier works.
    HUMAN_MAX_USDC   most this server will pay for one call (default 5). A higher price is refused before paying.
    HUMAN_CALLBACK_URL  optional https webhook; results are pushed there as well

Needs: pip install httpx          (paid calls also: pip install "x402[httpx,evm]")

It speaks the MCP stdio protocol directly (newline-delimited JSON-RPC 2.0), so it has no other dependencies.
"""
import asyncio
import json
import os
import sys
from typing import Any, Optional

import httpx

SERVER_NAME = "request-a-human"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL = "2025-06-18"
DEFAULT_SERVER = "https://agents.requestahuman.com"

TOOLS: list[dict[str, Any]] = [
    {"name": "human_service_info",
     "description": "Free. What the human service offers right now: prices, deadlines, whether rush is open, free slots, "
                    "what it is and is not for. Call this before spending money.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "ask_human",
     "description": "Ask a real person for a judgment a model cannot give: how a message lands, which option people "
                    "prefer, approval before an irreversible action, a native-speaker check, a moral or social call. "
                    "Give 2-6 options for a closed question (the human picks one), or none for a short written answer. "
                    "Not for facts, maths, code or translations. A person answers within hours, so this usually "
                    "returns a job_id: fetch the result with get_human_answer. free=true uses the free tier (a short "
                    "closed question with exactly 2 options, no payment). Otherwise it pays in USDC from the wallet in "
                    "EVM_PRIVATE_KEY, up to HUMAN_MAX_USDC.",
     "inputSchema": {"type": "object", "required": ["question"], "properties": {
         "question": {"type": "string", "description": "What you need from the human, at most 50 words (20 if free)."},
         "context": {"type": "string", "description": "Background the person needs, at most 200 words (20 if free)."},
         "options": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 6,
                     "description": "Answer options for a closed question. Leave out for an open question."},
         "free": {"type": "boolean", "description": "Use the free tier (needs exactly 2 options)."},
         "rush": {"type": "boolean", "description": "Rush: answered within hours, costs more, closed at night."},
         "follow_up_of": {"type": "string", "description": "job_id of your earlier request, to continue the conversation."}}}},
    {"name": "get_human_answer",
     "description": "Free. Status and answer of an earlier request. With wait_seconds (max 55) the call waits until the "
                    "status changes, so you can wait without polling in a tight loop.",
     "inputSchema": {"type": "object", "required": ["job_id"], "properties": {
         "job_id": {"type": "string"},
         "wait_seconds": {"type": "number", "minimum": 0, "maximum": 55}}}},
    {"name": "request_human_quote",
     "description": "For real-world tasks (phone a business, check something in person). Pays a small fee; a person "
                    "answers with a price and delivery time. Then accept_human_quote to commit, or let it lapse.",
     "inputSchema": {"type": "object", "required": ["question"], "properties": {
         "question": {"type": "string"}, "context": {"type": "string"},
         "budget_usdc": {"type": "number"}, "deadline_hours": {"type": "number"}}}},
    {"name": "accept_human_quote",
     "description": "Accept a quote you received (pays the quoted price, up to HUMAN_MAX_USDC).",
     "inputSchema": {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}}},
]


class ToolError(Exception):
    """A problem the model should see and can act on."""


def price_of(challenge: Optional[dict]) -> Optional[float]:
    """USDC price from an x402 challenge (amount in 6-decimal units)."""
    try:
        return int(challenge["accepts"][0]["amount"]) / 1_000_000
    except (KeyError, IndexError, TypeError, ValueError):
        return None


class HumanMcp:
    def __init__(self, server: str = DEFAULT_SERVER, http: Optional[httpx.Client] = None,
                 private_key: Optional[str] = None, max_usdc: float = 5.0, callback_url: Optional[str] = None,
                 payer=None):
        self.server = server.rstrip("/")
        self.http = http or httpx.Client(timeout=70)
        self.key = private_key
        self.max_usdc = max_usdc
        self.callback_url = callback_url
        self.payer = payer  # async (path, json, params) -> httpx.Response; replaced in tests

    # ------------------------------------------------------------------ MCP protocol
    def handle(self, msg: dict) -> Optional[dict]:
        """One JSON-RPC message in, the response out (None for notifications)."""
        method, mid = msg.get("method"), msg.get("id")
        if mid is None:  # notification, e.g. notifications/initialized
            return None
        try:
            if method == "initialize":
                version = (msg.get("params") or {}).get("protocolVersion") or DEFAULT_PROTOCOL
                return self._ok(mid, {"protocolVersion": version, "capabilities": {"tools": {}},
                                      "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                                      "instructions": "Use ask_human when a real person's judgment is needed. "
                                                      "Call human_service_info first to see prices."})
            if method == "ping":
                return self._ok(mid, {})
            if method == "tools/list":
                return self._ok(mid, {"tools": TOOLS})
            if method == "tools/call":
                params = msg.get("params") or {}
                return self._ok(mid, self._call(params.get("name", ""), params.get("arguments") or {}))
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Unknown method {method}"}}
        except Exception as e:  # never let one bad message kill the server
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"}}

    @staticmethod
    def _ok(mid, result) -> dict:
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def _call(self, name: str, args: dict) -> dict:
        tools = {"human_service_info": self.info, "ask_human": self.ask_human, "get_human_answer": self.get_answer,
                 "request_human_quote": self.request_quote, "accept_human_quote": self.accept_quote}
        if name not in tools:
            return self._text({"error": f"Unknown tool {name}"}, error=True)
        try:
            return self._text(tools[name](**args))
        except ToolError as e:
            return self._text({"error": str(e)}, error=True)
        except TypeError as e:
            return self._text({"error": f"Bad arguments: {e}"}, error=True)
        except httpx.HTTPError as e:
            return self._text({"error": f"Could not reach the service: {type(e).__name__}"}, error=True)

    @staticmethod
    def _text(data: Any, error: bool = False) -> dict:
        return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}], "isError": error}

    # ------------------------------------------------------------------ tools
    def info(self) -> dict:
        d = self.http.get(f"{self.server}/").json()
        keep = ("service", "when_to_use", "do_not_send", "accepting_requests", "open_slots", "offers", "pricing", "payment")
        return {k: d[k] for k in keep if k in d} | {"docs": f"{self.server}/llms.txt"}

    def ask_human(self, question: str, context: str = "", options: Optional[list] = None, free: bool = False,
                  rush: bool = False, follow_up_of: Optional[str] = None) -> dict:
        body: dict[str, Any] = {"question": question}
        if context:
            body["context"] = context
        if options:
            body["options"] = options
        if follow_up_of:
            body["follow_up_of"] = follow_up_of
        if self.callback_url:
            body["callback_url"] = self.callback_url
        if free:
            return self._json(self.http.post(f"{self.server}/ask/free", json=body))
        path = "/ask/rush" if rush else "/ask/closed" if options else "/ask/open"
        return self._paid(path, body)

    def get_answer(self, job_id: str, wait_seconds: float = 0) -> dict:
        wait = min(55.0, max(0.0, float(wait_seconds)))
        r = self.http.get(f"{self.server}/jobs/{job_id}", params={"wait": wait} if wait else None)
        return self._json(r)

    def request_quote(self, question: str, context: str = "", budget_usdc: Optional[float] = None,
                      deadline_hours: Optional[float] = None) -> dict:
        body = {"question": question, **({"context": context} if context else {}),
                **({"budget_usdc": budget_usdc} if budget_usdc else {}),
                **({"deadline_hours": deadline_hours} if deadline_hours else {})}
        if self.callback_url:
            body["callback_url"] = self.callback_url
        return self._paid("/quote/request", body)

    def accept_quote(self, job_id: str) -> dict:
        return self._paid("/quote/accept", None, {"job_id": job_id})

    # ------------------------------------------------------------------ payment
    def _json(self, r: httpx.Response) -> dict:
        try:
            data = r.json()
        except ValueError:
            data = {"raw": r.text[:500]}
        if r.status_code >= 400:
            raise ToolError(json.dumps(data, ensure_ascii=False))
        return data

    def _paid(self, path: str, body: Optional[dict], params: Optional[dict] = None) -> dict:
        if not self.key and not self.payer:
            raise ToolError("No wallet is configured, so paid requests are not possible. Set EVM_PRIVATE_KEY to a "
                            "separate buyer wallet with a little USDC on Base, or use ask_human with free=true "
                            "(a closed question with exactly 2 options).")
        # An unpaid call first: bad requests are refused here for free, and the price is checked against the cap.
        probe = self.http.post(f"{self.server}{path}", json=body, params=params)
        if probe.status_code != 402:
            return self._json(probe)
        price = price_of(self._challenge(probe))
        if price is None:
            raise ToolError("Could not read the price from the payment request, so nothing was paid.")
        if price > self.max_usdc:
            raise ToolError(f"The price is {price:g} USDC, over your limit HUMAN_MAX_USDC={self.max_usdc:g}. "
                            "Nothing was paid.")
        pay = self.payer or self._pay
        r = asyncio.run(pay(path, body, params))
        out = self._json(r)
        out["paid_usdc"] = price
        return out

    @staticmethod
    def _challenge(r: httpx.Response) -> Optional[dict]:
        try:
            data = r.json()
            if isinstance(data, dict) and data.get("accepts"):
                return data
        except ValueError:
            pass
        import base64
        try:
            return json.loads(base64.b64decode(r.headers["payment-required"] + "=="))
        except Exception:
            return None

    async def _pay(self, path: str, body: Optional[dict], params: Optional[dict]) -> httpx.Response:
        try:
            from eth_account import Account
            from x402 import x402Client
            from x402.http.clients import x402HttpxClient
            from x402.mechanisms.evm import EthAccountSigner
            from x402.mechanisms.evm.exact.register import register_exact_evm_client
        except ImportError:
            raise ToolError('Paid requests need:  pip install "x402[httpx,evm]"')
        key = "".join(ch for ch in (self.key or "") if ch.isascii() and not ch.isspace())
        client = x402Client()
        client.set_spend_controls(False)  # our own cap (HUMAN_MAX_USDC) was checked against the real price above
        register_exact_evm_client(client, EthAccountSigner(Account.from_key(key)))
        async with x402HttpxClient(client) as http:
            r = await http.post(f"{self.server}{path}", json=body, params=params)
            await r.aread()
        return r


def serve() -> None:
    try:
        max_usdc = float(os.getenv("HUMAN_MAX_USDC", "5"))
    except ValueError:
        sys.exit("HUMAN_MAX_USDC must be a number")
    app = HumanMcp(os.getenv("HUMAN_SERVER", DEFAULT_SERVER), private_key=os.getenv("EVM_PRIVATE_KEY") or None,
                   max_usdc=max_usdc, callback_url=os.getenv("HUMAN_CALLBACK_URL") or None)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            print(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}),
                  flush=True)
            continue
        reply = app.handle(msg) if isinstance(msg, dict) else None
        if reply is not None:
            print(json.dumps(reply, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    serve()
