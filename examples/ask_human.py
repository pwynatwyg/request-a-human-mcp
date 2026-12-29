"""Copy-paste example: give ANY agent a tool that asks a real person, with a spending limit.

Free (no wallet):   python ask_human.py --free
Paid (x402, USDC):  EVM_PRIVATE_KEY=0x... python ask_human.py          (a separate buyer wallet with a little USDC on Base)

pip install httpx                       # free tier
pip install "x402[httpx,evm]"           # paid requests

`ask_human()` is a plain function: register it as a tool in your framework (OpenAI function calling, LangChain @tool,
LlamaIndex FunctionTool, a custom loop ...). Its docstring is the tool description the model reads.
"""
import argparse
import asyncio
import os
import time

import httpx

SERVER = os.getenv("HUMAN_SERVER", "https://agents.requestahuman.com")
MAX_USDC = float(os.getenv("HUMAN_MAX_USDC", "5"))    # the most this agent may spend on one call


def ask_human(question: str, options: list[str] | None = None, context: str = "", free: bool = False,
              wait_hours: float = 0.0) -> dict:
    """Ask a real person for a judgment a model cannot give: tone, taste, fairness, approval before an irreversible
    action, a native-speaker check. Give 2-6 options to let the person pick one, or none for a short written answer.
    Not for facts, maths or code. Returns the job; with wait_hours > 0 it waits for the answer (people take hours)."""
    body = {"question": question, **({"context": context} if context else {}), **({"options": options} if options else {})}
    if free:                                                   # no payment, exactly 2 options, short texts
        job = httpx.post(f"{SERVER}/ask/free", json=body, timeout=30).json()
    else:
        path = "/ask/closed" if options else "/ask/open"
        job = asyncio.run(_paid_post(path, body))
    if "status_url" not in job or not wait_hours:
        return job
    end = time.time() + wait_hours * 3600
    while time.time() < end:                                   # long poll: the server holds each request up to 55 s
        view = httpx.get(job["status_url"], params={"wait": 55}, timeout=70).json()
        if view["status"] not in ("open", "processing_payment", "quote_requested"):
            return view
    return {**job, "status": "still_waiting"}


async def _paid_post(path: str, body: dict) -> dict:
    from eth_account import Account
    from x402 import x402Client
    from x402.http.clients import x402HttpxClient
    from x402.mechanisms.evm import EthAccountSigner
    from x402.mechanisms.evm.exact.register import register_exact_evm_client

    key = os.environ["EVM_PRIVATE_KEY"]
    # 1. Unpaid call: refused for free if the request is bad, otherwise answers 402 with the price.
    probe = httpx.post(f"{SERVER}{path}", json=body, timeout=30)
    if probe.status_code != 402:
        return probe.json()
    price = int(probe.json()["accepts"][0]["amount"]) / 1_000_000
    if price > MAX_USDC:                                       # 2. your budget limit, checked before paying
        return {"error": "over_budget", "price_usdc": price, "limit_usdc": MAX_USDC}
    client = x402Client()
    client.set_spend_controls(False)                           # we just checked the price ourselves
    register_exact_evm_client(client, EthAccountSigner(Account.from_key(key)))
    async with x402HttpxClient(client) as http:                # 3. pay and repeat the same request
        r = await http.post(f"{SERVER}{path}", json=body)
        await r.aread()
    return r.json()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--free", action="store_true")
    args = ap.parse_args()
    print(ask_human("Does this apology sound sincere or defensive?",
                    options=["sincere", "defensive"] if args.free else ["sincere", "defensive", "mixed"],
                    context="'We're sorry you feel the delivery was late. Our records show it left on time.'",
                    free=args.free))
