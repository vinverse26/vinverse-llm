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

- `use_mcp_tools` (default `true`) lists the MCP server and lets the loop execute those tools. `false` skips MCP and makes one Claude call. A request whose `Origin` is a platform UI origin always runs as `false`, so a browser cannot invoke `deploy_app`. Callers that do not send one of those origins keep the default.
- `max_steps` (default 8, maximum 16) is how many tool rounds the service will run.
- `project_id`, when set, is added to the system prompt so project tools are called with the right id. It is not injected into tool arguments. It is not appended when MCP tools are off.

The JSON response is Claude's message (`id`, `type`, `role`, `content`, `stop_reason`, `usage`, …) plus `vinverse`:

- `steps` — Claude calls made
- `tools_offered` — names Claude could choose
- `tool_calls` — MCP calls that actually ran
- `stopped_reason` — `max_steps`, `client_tool`, or `null`
- `usage_total` — token usage summed across the loop
- `api_version` — `2026-10-21`, or `2023-06-01` when sampling parameters were sent

With `stream: true` the response is `text/event-stream`. It starts with `vinverse.tools` (the names offered to Claude), then Anthropic stream events for each model call, `vinverse.tool_result` after each MCP call, and `vinverse.message` with the same JSON body as the non-streaming response. The platform UI uses the browser shape below, which does not include `vinverse.tool_result`.

### Platform chat from the browser

The UI at `http://localhost:5173` (and `http://127.0.0.1:5173`), `https://vinverse.ai`, and `https://www.vinverse.ai` can call `POST /v1/messages` directly. `OPTIONS` preflight allows `POST` with `Content-Type: application/json` and whatever headers the browser asks to send. The response echoes that origin in `Access-Control-Allow-Origin` and sets `Access-Control-Allow-Credentials: true`, including on a streamed body and on a validation error. Any other origin is rejected at preflight. `CORS_ORIGINS` adds origins; it does not remove these four. It is read when the process starts.

`POST /consult` still makes one Claude call when the question is not a standard triage step. The JSON body keeps `reply` and `proposed_state_changes`, and adds `options` and `why`. A browser `Origin` also adds the CORS headers above.

Send the Master Consultant instruction in the top-level `system` field (a string, or a list of `{ "type": "text", "text": "..." }` blocks). On a platform UI origin the service appends the terse consultant rules to that text. `model`, `max_tokens`, and `messages` are required. The chat model to send is `claude-haiku-5-5`.

### Consultant turns

A request from a platform UI origin, or with `vinverse.consultant` true, triages before calling Claude. The user drives. The service does not ask what is driving the project. For work the user could do or hire, the first question is that choice, with a short why in the same sentence. Whole jobs a contractor could see on Street View (all the gutters, an entire roof) ask for the address instead of measurements. Partial jobs ask for pictures of that part. Facts already in the conversation or in `vinverse.project_context` are not asked again.

Store those facts in the UI project record (today that is browser localStorage) and send them on every request:

```json
"vinverse": {
  "project_id": "VV-1042",
  "project_context": {
    "summary": "install gutters on the entire roof",
    "delivery": "hire",
    "address": "100 Main Street",
    "scope": "entire",
    "service": "gutter installation",
    "pictures": []
  }
}
```

The orchestrator is not the store for those facts. Phase 1 projects live in the browser, and this service only sees what the request carries.

Clickable choices are `vinverse.options`: `[{"id": "hire", "label": "Hire someone"}]`. The UI should render one button per item and send `label` as the next user message. The same list is on `POST /consult` as `options`. `vinverse.why` repeats the reason already written into the reply.

Token counts are `vinverse.usage`: `input_tokens`, `output_tokens`, `model`, `cost_usd`, and `source` (`triage` or `model`). `cost_usd` is null unless `ANTHROPIC_MODEL_PRICES` includes that model id as USD per million input and output tokens. This repo does not ship a price list. A stream emits `vinverse.usage` and, when there are buttons, `vinverse.options`, then text deltas of the reply only, then `vinverse.message`.

When the user has chosen to hire and an address is known, the next step can be `search_bidders`. `POST /v1/projects/VV-1042/bidders/search` stores links and does not email anyone. It uses Claude web search (`claude-haiku-5-5` and the `web_search` tool) with `ANTHROPIC_API_KEY`. A business is returned only when its link was in those results. Phone and email are included only when the result listed them. `PROVIDER_SEARCH_URL`, if set, replaces that search. After the user picks all, 5, or 10, `POST /v1/projects/VV-1042/bidders/outreach` holds the emails, addressed to a public email when one was found. The project id is in the subject and the body. Nothing is sent: delegation is `gmail.readonly` only, and sending needs `https://www.googleapis.com/auth/gmail.send` plus `GOOGLE_PROJECTS_MAIL_SEND=true`.

```json
{
  "model": "claude-haiku-5-5",
  "max_tokens": 1024,
  "stream": true,
  "system": "You are the Master Consultant.\n\nPROJECT CONTEXT:\nproblem: pricing",
  "messages": [{"role": "user", "content": "What should we decide?"}],
  "vinverse": {"use_mcp_tools": false}
}
```

`stream: true` responds with `Content-Type: text/event-stream`, `Cache-Control: no-cache, no-transform`, and `X-Accel-Buffering: no`. `EventSource` only sends GET, so read `response.body` with `fetch`. Frames are separated by a blank line. Each frame is one `event` line and one JSON `data` line:

```
event: vinverse.tools
data: {"tools": []}

event: content_block_delta
data: {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hello"}}

event: content_block_delta
data: {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": " there"}}

event: vinverse.message
data: {"id": "msg_...", "type": "message", "role": "assistant", "content": [{"type": "text", "text": "Hello there"}], "stop_reason": "end_turn", "usage": {"input_tokens": 5, "output_tokens": 7}, "vinverse": {"steps": 1, "tools_offered": [], "tool_calls": [], "stopped_reason": null, "usage_total": {"input_tokens": 5, "output_tokens": 7}, "api_version": "2026-10-21"}}
```

`vinverse.tools` is first. Anthropic events (`message_start`, `content_block_start`, `content_block_delta`, `content_block_stop`, `message_delta`, `message_stop`, and any other type the SDK emits) follow, with `event` set to that type. Append `data.delta.text` when `event` is `content_block_delta` and `data.delta.type` is `text_delta`. `vinverse.message` is last and has the same JSON shape as a non-streaming response. If Claude fails after the stream has started, the last frame is `vinverse.error` (`{"status": <number or null>, "detail": "..."}`) and the HTTP status stays 200. Failures before the stream starts (`422`, missing `ANTHROPIC_API_KEY`, and the other HTTP errors) are JSON, with the same CORS headers.

No new deploy variable is required for the four origins. `ANTHROPIC_API_KEY` must already be set on the task; it is not read from this repo. A proxy in front of the service must not buffer `text/event-stream`.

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

## Projects mailbox

The orchestrator can read `projects@vinverse.ai`, the Google Workspace mailbox shared by many projects. It is read-only: it never sends, deletes, or modifies mail, and it does not apply Gmail labels. The only scope used is `https://www.googleapis.com/auth/gmail.readonly`. A service account with domain-wide delegation impersonates `projects@vinverse.ai`.

Phase 1 projects live in browser localStorage, which this process cannot update. Mail, attribution, and the unmatched queue are stored on the server. The store is a JSON file behind `EmailStore` in `app/mail/store.py`. A database can replace that class later; this service does not add one.

If neither key variable below is set, or the key cannot be loaded, the reader stays disabled and the process still serves `/health`, `/consult`, and `/v1/messages`.

### Run it locally

Install dependencies the same way as the rest of the service (`pip install -r requirements.txt`), then point the process at the service-account JSON. The file on a development machine is local only. Do not commit it, and do not paste it into `.env.example` or the workflow.

```
export GOOGLE_PROJECTS_MAIL_KEY_FILE="C:\Dev\vinverse\vinverse-projects-email-1c5901f98492.json"
uvicorn app.main:app --reload --port 8002
```

On Linux or macOS, use the path where that JSON file actually sits. AWS injects the same JSON through `GOOGLE_PROJECTS_MAIL_KEY_JSON` instead of a file. When both are set, the JSON variable wins.

A background poll starts with the process. `POST /v1/emails/sync` runs one read immediately.

### Environment

| Variable | Default | Role |
| --- | --- | --- |
| `GOOGLE_PROJECTS_MAIL_KEY_FILE` | unset | Path of the service-account JSON. The reader stays off when this and the JSON variable are both empty. |
| `GOOGLE_PROJECTS_MAIL_KEY_JSON` | unset | The service-account JSON itself. This is how ECS should pass the secret. Wins when both key variables are set. |
| `GOOGLE_PROJECTS_MAIL_USER` | `projects@vinverse.ai` | Workspace user the service account impersonates. |
| `GOOGLE_PROJECTS_MAIL_POLL` | `true` | `false` leaves the background loop off. `POST /v1/emails/sync` still runs. |
| `GOOGLE_PROJECTS_MAIL_POLL_SECONDS` | `60` | Seconds between polls. |
| `GOOGLE_PROJECTS_MAIL_LOOKBACK_DAYS` | `7` | On the first sync, and if Gmail expires the history cursor, read mail newer than this many days. |
| `GOOGLE_PROJECTS_MAIL_STORE_PATH` | `data/projects_mail.json` | JSON file for messages, attribution, and the Gmail history cursor. `data/` is gitignored. |

A bad key is not printed. The reader disables itself and `/v1/emails/status` reports a fixed reason.

### Attribution

Project ids look like `VV-1042`. `[VV-1042]` is the same id. The stored value is uppercase.

1. The first id in the subject.
2. Otherwise the first id in the plain-text body. HTML is used only when the message has no plain part. A large text part that Gmail returns as an attachment is read with another GET and treated the same way.
3. Otherwise the project already stored for an earlier message in the same Gmail thread. When several earlier messages have project ids, the latest of those is used.
4. Otherwise the message stays in the unmatched queue.

The same Gmail message id is never applied twice. A later poll does not change a stored subject, body, or project. Assigning a stored message sets that message to the given project and also assigns still-unmatched messages in its thread. Messages that already have a project id are left alone, other than the one named in the request.

### Endpoints

The browser origins from the platform UI apply here too: `http://localhost:5173`, `http://127.0.0.1:5173`, `https://vinverse.ai`, and `https://www.vinverse.ai`, plus anything in `CORS_ORIGINS`. Methods are GET, POST, and OPTIONS.

| Method | Path | Behavior |
| --- | --- | --- |
| `GET` | `/v1/emails/status` | Whether the reader is on, the mailbox user, the last sync time, and store counts. No key material. |
| `GET` | `/v1/projects/VV-1042/emails` | Stored mail for that project, newest first. `400` when the id is not a project id. |
| `GET` | `/v1/emails/unmatched` | Stored mail with no project id, newest first. |
| `POST` | `/v1/emails/sync` | Read new mail once. `503` when the reader is disabled. |
| `POST` | `/v1/emails/{message_id}/assign` | Body `{"project_id": "VV-1042"}`. `404` when that message is not stored. |

Each email is `id`, `thread_id`, `from`, `to`, `subject`, `date` (UTC, from Gmail `internalDate`), `body`, `project_id`, and `attribution` (`subject`, `body`, `thread`, or `manual`).

### AWS

This repository's deploy workflow does not inject the key. Pushing to `main` deploys the image, and an Express Mode update that sets `secrets` replaces the service's secret list. Wiring the secret in that workflow before the secret exists, or without copying secrets the task already has (including however `ANTHROPIC_API_KEY` is provided today), can stop the running service from starting. Do that wiring only after the secret and the IAM grant below exist, and include every secret the task already uses.

The task execution role is `arn:aws:iam::503947800630:role/service-role/ecsTaskExecutionRole`. The service is `vinverse-llm-orchestrator-f1f3` in `us-east-1`.

1. Create the secret from a machine that has the key file. The secret value is the file's JSON, not a wrapper object, and not a value that belongs in git.

```
aws secretsmanager create-secret \
  --region us-east-1 \
  --name vinverse-llm/google-projects-mail-key \
  --description "Service account JSON for projects@vinverse.ai, Gmail readonly" \
  --secret-string file://C:/Dev/vinverse/vinverse-projects-email-1c5901f98492.json
```

`create-secret` prints an ARN ending in a hyphen and six characters. ECS needs that full ARN.

2. Let the execution role read it. The default `aws/secretsmanager` key needs only `secretsmanager:GetSecretValue`. A customer-managed KMS key also needs `kms:Decrypt` for the execution role.

```
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "secretsmanager:GetSecretValue",
      "Resource": "arn:aws:secretsmanager:us-east-1:503947800630:secret:vinverse-llm/google-projects-mail-key-*"
    }
  ]
}
```

3. Inject the secret as `GOOGLE_PROJECTS_MAIL_KEY_JSON` on the Express service container. In the deploy workflow, that is a `secrets` array whose `valueFrom` is the ARN from step 1. Keep any secret the service already injects in that same array. A new deployment is required after the secret value changes; ECS reads it when the task starts.

4. Domain-wide delegation for the service account is already granted in Google Workspace for `https://www.googleapis.com/auth/gmail.readonly`, and the Gmail API is enabled on the Google project. Those are not AWS settings. Do not add `gmail.modify` or `gmail.send`.

5. The JSON store on Fargate is the task's own disk. It is wiped when the task is replaced, and two tasks do not share it. Keep this service at one task until `EmailStore` is backed by a shared database. After a new task starts, the reader rebuilds from the lookback window; manual assignments made on the previous task are gone. `GET /v1/emails/status` shows `"enabled": true` when the injected key loaded. The log line `projects mailbox reader enabled for projects@vinverse.ai` means the same thing.

## Tests

Tests mock Claude, the MCP server, and Gmail. They do not call the real Anthropic API or the projects mailbox.

```
pip install -r requirements-dev.txt
pytest
```

Mailbox tests live in `tests/test_projects_mail.py` and use `tests/fixtures/gmail/`. Pytest clears the two key variables before the app loads, so a local `.env` cannot make the suite read the real mailbox.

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
