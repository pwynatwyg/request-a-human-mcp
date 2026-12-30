# Request a Human: MCP server

[![pwynatwyg/request-a-human-mcp MCP server](https://glama.ai/mcp/servers/pwynatwyg/request-a-human-mcp/badges/score.svg)](https://glama.ai/mcp/servers/pwynatwyg/request-a-human-mcp)
[![PyPI](https://img.shields.io/pypi/v/request-a-human-mcp)](https://pypi.org/project/request-a-human-mcp/)

Give your AI agent a way to ask a real person. Use it when the answer depends on being human: how a message lands,
which option people prefer, approval before an irreversible action, a native-speaker check, a moral or social call,
or a small real-world task (phone a shop, check something in person). Not for facts, maths, code or plain translation.

A free tier needs no wallet. Paid requests are paid per call in USDC on Base via [x402](https://x402.org), with a hard
spending cap per call. Service and rules: [requestahuman.com](https://requestahuman.com) ·
[`/llms.txt`](https://agents.requestahuman.com/llms.txt) · [`/openapi.json`](https://agents.requestahuman.com/openapi.json)

## Tools
| Tool | What it does | Cost |
|---|---|---|
| `human_service_info` | Prices, deadlines, free slots, what it is for | free |
| `ask_human` | Closed question (2-6 options) or open question; `free=true` uses the free tier; `rush=true` for a faster answer | free tier, or paid in USDC |
| `get_human_answer` | Status and answer of a request; `wait_seconds` (max 55) waits for a change | free |
| `request_human_quote` | A person quotes a price for a real-world task | small fee |
| `accept_human_quote` | Accept the quote (pays the quoted price) | the quoted price |

A person answers within hours, so `ask_human` normally returns a `job_id`; call `get_human_answer` later.
Current prices are returned by `human_service_info` and listed in `/llms.txt`.

## Add to your client
With [uv](https://docs.astral.sh/uv/) installed, no separate install is needed:
```json
{
  "mcpServers": {
    "request-a-human": {
      "command": "uvx",
      "args": ["request-a-human-mcp"],
      "env": {
        "HUMAN_MAX_USDC": "5"
      }
    }
  }
}
```
Or `pip install request-a-human-mcp` and use `"command": "request-a-human-mcp"` with no args.
This works in Claude Desktop, Claude Code, Cursor and any client that starts stdio MCP servers.

## Settings (environment variables)
| Variable | Meaning |
|---|---|
| `EVM_PRIVATE_KEY` | Optional. Key of a **separate buyer wallet** with a few USDC on Base, never a main wallet. Without it only the free tier works, and `ask_human` says so. |
| `HUMAN_MAX_USDC` | Most it will pay for one call (default 5). The price is read first; a higher price is refused before paying. |
| `HUMAN_CALLBACK_URL` | Optional https webhook; the result is also pushed there as a signed POST. |
| `HUMAN_SERVER` | Optional, another deployment (default `https://agents.requestahuman.com`). |

Requests that are invalid, while the service is full or paused, are refused before payment, so a refused call costs nothing.

## Without MCP: a plain function
[`examples/ask_human.py`](examples/ask_human.py) is a copy-paste `ask_human()` function with a budget limit, for any
framework (OpenAI function calling, LangChain, LlamaIndex, your own loop). Try the free tier in ten lines:
```python
import time, httpx

S = "https://agents.requestahuman.com"
job = httpx.post(f"{S}/ask/free", json={
    "question": "Does this subject line sound like spam?",
    "context": "'Last chance: your exclusive offer expires tonight'",
    "options": ["spam", "fine"]}).json()
if "job_id" not in job: raise SystemExit(job)      # refused (limits, full): nothing was created
while job.get("status") not in ("answered", "declined", "expired", "lapsed"):
    time.sleep(60)
    job = httpx.get(f"{S}/jobs/{job['job_id']}", params={"wait": 50}, timeout=70).json()
print(job.get("answer"))
```
Free questions: exactly 2 options, question and context at most 20 words each, a few per day, best effort.

## Tests
```bash
pip install -e . pytest
pytest -q
```
The tests run against a fake service: no network, no wallet.

## License
MIT

<!-- mcp-name: com.requestahuman/request-a-human -->
