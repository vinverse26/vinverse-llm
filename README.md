# Vinverse LLM Orchestrator

The "brain" service: the Application API's chat endpoints call this instead of
calling an LLM directly. This service is an **MCP client** — it fetches the
Project State and documents it needs from the
[MCP Server](../vinverse-mcp-server) via the Model Context Protocol, builds
the Master Consultant prompt, and routes to a model provider.

```
Application API  --POST /consult-->  Orchestrator  --MCP tool calls-->  MCP Server  --HTTP-->  Application API (/internal/*)
                                          |
                                          v
                                    Model Router --> Anthropic (only provider today)
```

Yes, the Orchestrator calls back toward the Application API indirectly (via
the MCP server) — that's intentional. The Application API remains the single
source of truth for project data; the Orchestrator never touches a database
directly.

## Running it

```
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# edit .env: set ANTHROPIC_API_KEY, and confirm MCP_SERVER_URL points at a
# running MCP server instance
uvicorn app.main:app --reload --port 8002
```

Start order matters: **Application API → MCP Server → Orchestrator**. Then
point the Application API's `ORCHESTRATOR_URL` at wherever this ends up
running (`.env` in the backend repo).

`ANTHROPIC_API_KEY` is read from the environment (or from `.env` in this
directory). `.env` is gitignored. `.env.example` only has a placeholder —
do not put a real key in the repo.

```
cp .env.example .env
# then edit .env and set ANTHROPIC_API_KEY to a key from the Anthropic console
```

You can also export it in the shell instead of using a file:

```
export ANTHROPIC_API_KEY="your-anthropic-api-key"
```

## Gateway: POST /v1/messages

`POST /consult` is unchanged: one Claude call, `max_tokens` 1500, model from
`ANTHROPIC_MODEL`, and — when `project_id` is set — a prefetch of
`get_project_state` and `list_project_documents`.

`POST /v1/messages` is the gateway. Swagger at `/docs` shows the body. It
follows the Anthropic Messages API and calls Claude with `ANTHROPIC_API_KEY`.
A minimal request:

```json
{
  "model": "claude-sonnet-4-5",
  "max_tokens": 1024,
  "system": "You are the Vinverse consultant.",
  "messages": [{"role": "user", "content": "What is on this project?"}],
  "vinverse": {"project_id": "prj_123", "max_steps": 8, "use_mcp_tools": true}
}
```

### Parameters forwarded to Claude

| Field | Notes |
| --- | --- |
| `model`, `max_tokens`, `messages` | Required. `messages` is the conversation; `system` is separate. |
| `system` | String or a list of text blocks. |
| `stream` | `false` returns one JSON message. `true` returns `text/event-stream`. |
| `thinking` | `enabled` (with `budget_tokens` ≥ 1024 and less than `max_tokens`), `adaptive`, `between_tools`, or `disabled`. `display` may be `summarized` or `omitted`. |
| `tools`, `tool_choice` | Client tools and Anthropic server tools (web search, code execution, and the other typed tools). |
| `stop_sequences`, `metadata`, `service_tier` | Forwarded as on the Messages API. |
| `output_config` | `effort` (`low`, `medium`, `high`, `xhigh`, `max`) and an optional JSON schema `format`. |
| `speed` | `standard` or `fast`. `fast` also sends the `fast-mode-2026-02-01` beta header. |
| `cache_control`, `container`, `diagnostics`, `inference_geo` | Forwarded. |
| `user_profile_id`, `workspace_id` | Forwarded to the SDK, which sets the matching headers. |
| `temperature`, `top_p`, `top_k` | See the limitation below. |

`vinverse` is not sent to Claude:

- `use_mcp_tools` (default `true`) lists the MCP server and lets the loop execute those tools. `false` skips MCP and makes one Claude call.
- `max_steps` (default 8, maximum 16) is how many tool rounds the service will run.
- `project_id`, when set, is added to the system prompt so project tools are called with the right id. It is not injected into tool arguments.

The JSON response is Claude's message (`id`, `type`, `role`, `content`, `stop_reason`, `usage`, …) plus `vinverse`:

- `steps` — Claude calls made
- `tools_offered` — names Claude could choose
- `tool_calls` — MCP calls that actually ran
- `stopped_reason` — `max_steps`, `client_tool`, or `null`
- `usage_total` — token usage summed across the loop
- `api_version` — `2026-10-21`, or `2023-06-01` when sampling parameters were sent

With `stream: true` the response is `text/event-stream`. It starts with `vinverse.tools` (the names offered to Claude), then Anthropic stream events for each model call, `vinverse.tool_result` after each MCP call, and `vinverse.message` with the same JSON body as the non-streaming response.

### How tools are selected

1. If `use_mcp_tools` is true, the gateway calls MCP `list_tools` and keeps that schema. It does not hardcode the two tools `/consult` prefetches. The Vinverse MCP server currently advertises `get_project_state`, `list_project_documents`, `get_document`, `list_project_members`, `deploy_app`, and `deploy_app_status`. A tool added on the server is offered on the next request.
2. Caller `tools` are merged in. A name that matches an MCP tool keeps the MCP definition. Anthropic server tools are forwarded and are not run here.
3. Claude sees that list (`tool_choice` defaults to auto) and decides what to call.
4. If every `tool_use` block is an MCP tool, the service runs those calls, appends `tool_result` blocks, and calls Claude again.
5. If any requested tool is not an MCP tool, the loop stops and returns that assistant message (`stopped_reason: client_tool`) so the caller can run it. MCP tools in that same turn are not run.
6. The loop stops on a final answer (`end_turn`, `max_tokens`, and the other non-`tool_use` stop reasons) or after `max_steps` tool rounds. The extra model call after the cap is returned with `stopped_reason: max_steps` and its tools are not run.

`deploy_app` is in the catalog. If Claude selects it, the MCP server may change AWS. This repo does not call AWS itself.

### What the current API does not support

- **Sampling on the current API version.** `anthropic` 2.x speaks Messages API `2026-10-21`, which rejects `temperature`, `top_p`, and `top_k` (the SDK no longer has those arguments). The gateway still accepts them and forwards them by sending that request as API version `2023-06-01`. They cannot be combined with `speed`, `output_config`, `diagnostics`, `inference_geo`, `container`, `cache_control`, `user_profile_id`, or `workspace_id`. Claude 4.7 and later only accept default sampling, so a non-default value can still 400 on those models. Omit the three fields to stay on `2026-10-21`.
- **Thinking constraints.** With `enabled`, `adaptive`, or `between_tools`, `temperature` must be omitted or `1`, and `top_p` / `top_k` cannot be set. `budget_tokens` must be ≥ 1024 and less than `max_tokens`.
- **Server tools and caller tools** are not executed by this process. Anthropic runs its own server tools inside the API. Other caller tools are handed back.
- **No OpenAI `/v1/chat/completions` translation**, token-counting endpoint, or Batches API.
- **`/consult` does not use this loop.** It is still one non-streaming call with a fixed `max_tokens` of 1500.

## Tests

Tests mock Claude and the MCP server. They do not call the real Anthropic API.

```
pip install -r requirements-dev.txt
pytest
```

## Multi-model routing

`app/model_router.py` is deliberately a single seam. Today it only implements
Anthropic. Adding GPT or Gemini later means adding another branch there, each
using its own organizational API credential — **not** a fellow's personal
ChatGPT/Claude subscription. This matters because OpenAI in particular
separates ChatGPT and API billing entirely; there's no way to "consume" a
personal subscription programmatically. Vinverse needs its own authorized API
connections regardless of what any individual fellow already pays for.

## A note on the MCP SDK version

Same caveat as the MCP server's README: the `mcp` Python package's client API
(`ClientSession`, `streamablehttp_client`) matches recent releases as of this
writing, but import paths and the default HTTP route (`/mcp`) have shifted
across versions. If `fetch_project_context` fails to connect, check your
installed version against the MCP server's actual listening path.
