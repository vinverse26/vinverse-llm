from dotenv import load_dotenv

load_dotenv()

import json
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Literal, Optional

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field

from .consultant.plan import Facts, plan_turn
from .cors import add_cors
from .gateway import GatewayRequest, GatewayResponse, handle_gateway
from .http_errors import error_responses
from .mail.routes import router as mail_router
from .outreach.routes import router as outreach_router
from .mail.service import build_mail_service
from .mcp_client import fetch_project_context
from .model_router import call_model
from .prompts import SYSTEM_PROMPT, extract_json


@asynccontextmanager
async def lifespan(app: FastAPI):
    service = build_mail_service()
    app.state.mail = service
    await service.start()
    try:
        yield
    finally:
        await service.stop()


app = FastAPI(
    title="Vinverse LLM Orchestrator",
    description=(
        "POST /consult is the application chat endpoint. "
        "POST /v1/messages is an Anthropic Messages gateway: it forwards the standard "
        "request parameters to Claude and, by default, runs a multi-step loop over the "
        "tools advertised by the Vinverse MCP server. "
        "A browser request from the platform UI origins always skips that loop. "
        "The projects-mail routes read the shared projects@vinverse.ai mailbox when "
        "that reader is configured. Every application route is listed in this schema."
    ),
    lifespan=lifespan,
    openapi_tags=[
        {"name": "health", "description": "Process liveness for the load balancer."},
        {
            "name": "consult",
            "description": "One Claude call. This path does not run the MCP tool loop.",
        },
        {
            "name": "gateway",
            "description": "Anthropic Messages gateway. MCP tools run unless the caller turns them off or the request comes from the platform UI.",
        },
        {
            "name": "projects-mail",
            "description": "Read-only projects@vinverse.ai mailbox. Stays disabled until a service-account key is configured.",
        },
        {
            "name": "outreach",
            "description": "Find local providers and hold quote emails. This service does not send mail.",
        },
    ],
)
add_cors(app)
app.include_router(mail_router)
app.include_router(outreach_router)


class ConsultRequest(BaseModel):
    """One user turn for POST /consult."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "project_id": "prj_123",
                    "message": "What should we decide next?",
                    "history": [
                        {"role": "user", "content": "earlier"},
                        {"role": "assistant", "content": "ack"},
                    ],
                }
            ]
        }
    )

    project_id: Optional[str] = Field(
        None,
        description="When set, project state and documents are fetched from the MCP server before Claude is called.",
        examples=["prj_123"],
    )
    message: str = Field(description="The user's message.", examples=["What should we decide next?"])
    history: List[Dict[str, str]] = Field(
        default_factory=list,
        description="Earlier turns. Each item has role (user or assistant) and content.",
        examples=[[{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "ack"}]],
    )


class ConsultOption(BaseModel):
    """Clickable choice. Send `label` as the next user message."""

    id: str
    label: str


class ConsultResponse(BaseModel):
    """Reply text, plus state changes the model proposed. Changes are not applied here."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "reply": "Do you want to do this yourself, or hire someone? Asking so I follow the path you want.",
                    "proposed_state_changes": None,
                    "options": [
                        {"id": "diy", "label": "I'll do it myself"},
                        {"id": "hire", "label": "Hire someone"},
                    ],
                    "why": "DIY and hiring need different next steps.",
                }
            ]
        }
    )

    reply: str = Field(description="Text to show the user. Questions include a short why.")
    proposed_state_changes: Optional[Any] = Field(
        None,
        description="State changes parsed from the model JSON, or null when the model proposed none.",
    )
    options: list[ConsultOption] = Field(
        default_factory=list,
        description="Buttons for the UI. Empty when the reply does not ask for a choice.",
    )
    why: Optional[str] = Field(None, description="Why the consultant asked. Also written into reply.")


class HealthResponse(BaseModel):
    """Load-balancer check. Does not report mailbox or model configuration."""

    status: Literal["ok"] = Field(description="ok when the process is serving requests.", examples=["ok"])


@app.post(
    "/consult",
    response_model=ConsultResponse,
    tags=["consult"],
    summary="Consult on a project message",
    responses=error_responses(
        (
            500,
            "The model call failed. This includes a missing ANTHROPIC_API_KEY, an unimplemented MODEL_PROVIDER, or an MCP fetch error.",
        ),
    ),
)
async def consult(payload: ConsultRequest):
    """Ask Claude one question. Does not run the multi-step tool loop.

    When `project_id` is set, the service prefetches project state and
    documents through the MCP server and places them in the user message.
    `max_tokens` is fixed at 1500 and the model comes from `ANTHROPIC_MODEL`.
    A 422 means the JSON body failed validation. Try the example body in Swagger.
    """
    prior = [item.get("content", "") for item in payload.history if item.get("role") == "user" and item.get("content")]
    turn = plan_turn(payload.message, prior, Facts())
    if turn is not None:
        return ConsultResponse(
            reply=turn.reply,
            proposed_state_changes=None,
            options=[ConsultOption(id=option.id, label=option.label) for option in turn.options],
            why=turn.why,
        )

    context_block = ""
    if payload.project_id:
        context = await fetch_project_context(payload.project_id)
        context_block = (
            f"CURRENT PROJECT STATE:\n{json.dumps(context['state'], indent=2)}\n\n"
            f"PROJECT DOCUMENTS:\n{json.dumps(context['documents'], indent=2)}\n\n"
        )

    messages = list(payload.history)
    messages.append({"role": "user", "content": context_block + "USER MESSAGE:\n" + payload.message})

    raw_text = await call_model(SYSTEM_PROMPT, messages)
    result = extract_json(raw_text)
    options = []
    for item in result.get("options") or []:
        if isinstance(item, dict) and item.get("id") and item.get("label"):
            options.append(ConsultOption(id=str(item["id"]), label=str(item["label"])))
    why = result.get("why") if isinstance(result.get("why"), str) else None
    return ConsultResponse(
        reply=result.get("reply", raw_text),
        proposed_state_changes=result.get("proposed_state_changes"),
        options=options,
        why=why,
    )


@app.post(
    "/v1/messages",
    tags=["gateway"],
    summary="Send a Claude message",
    response_model=None,
    responses={
        200: {
            "model": GatewayResponse,
            "description": (
                "Claude's message plus a vinverse trace when stream is false or omitted. "
                "When stream is true the body is text/event-stream instead: a vinverse.tools event, "
                "Anthropic stream events, vinverse.tool_result for each MCP call, and a final "
                "vinverse.message event with this JSON shape. Each event is one SSE frame a browser "
                "fetch reader can split on a blank line. Browser requests from the platform UI do not "
                "run MCP tools, so they omit vinverse.tool_result. Swagger's Try it out shows the JSON "
                "response; leave stream false for that."
            ),
        },
        **error_responses(
            (500, "ANTHROPIC_API_KEY is not configured."),
            (502, "Claude could not be reached, or returned no message."),
            (503, "The MCP server could not be listed, so project tools were unavailable."),
        ),
    },
)
async def create_message(payload: GatewayRequest, request: Request):
    """Send a Claude Messages request, optionally running Vinverse MCP tools.

    Claude chooses which discovered tools to call. This service executes those
    MCP tools and sends the results back until Claude returns a final answer
    or `vinverse.max_steps` is reached. Set `vinverse.use_mcp_tools` to false
    to skip the MCP server and make a single Claude call.

    Requests whose Origin is a platform UI origin (localhost:5173, vinverse.ai,
    www.vinverse.ai) always skip MCP tools, including deploy_app. Pass the
    Master Consultant instruction and project context in `system`. Set `stream`
    to true for text/event-stream frames a browser can read with fetch.
    """
    return await handle_gateway(payload, origin=request.headers.get("origin"))


@app.get(
    "/health",
    response_model=HealthResponse,
    tags=["health"],
    summary="Service health",
)
def health() -> HealthResponse:
    """Load balancer check.

    A 200 means this process is serving HTTP. It does not mean the mailbox
    reader is enabled or that `ANTHROPIC_API_KEY` is set. Use
    `GET /v1/emails/status` for the reader.
    """
    return HealthResponse(status="ok")
