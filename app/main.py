from dotenv import load_dotenv

load_dotenv()

import json
from contextlib import asynccontextmanager
from typing import Optional, List, Dict, Any

from fastapi import FastAPI, Request
from pydantic import BaseModel

from .cors import add_cors
from .gateway import GatewayRequest, GatewayResponse, handle_gateway
from .mail.routes import router as mail_router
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
        "GET /v1/projects/{project_id}/emails and GET /v1/emails/unmatched read mail "
        "from the shared projects mailbox when that reader is configured."
    ),
    lifespan=lifespan,
)
add_cors(app)
app.include_router(mail_router)


class ConsultRequest(BaseModel):
    project_id: Optional[str] = None
    message: str
    history: List[Dict[str, str]] = []


class ConsultResponse(BaseModel):
    reply: str
    proposed_state_changes: Optional[Any] = None


@app.post("/consult", response_model=ConsultResponse)
async def consult(payload: ConsultRequest):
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
    return ConsultResponse(reply=result.get("reply", raw_text), proposed_state_changes=result.get("proposed_state_changes"))


@app.post(
    "/v1/messages",
    tags=["gateway"],
    response_model=None,
    responses={
        200: {
            "model": GatewayResponse,
            "description": (
                "Claude's message plus a vinverse trace. When stream is true the body is "
                "text/event-stream instead: a vinverse.tools event, Anthropic stream events, "
                "vinverse.tool_result for each MCP call, and a final vinverse.message event "
                "with this shape. Each event is one SSE frame a browser fetch reader can split "
                "on a blank line. Browser requests from the platform UI do not run MCP tools, "
                "so they omit vinverse.tool_result."
            ),
        },
        422: {"description": "The request parameters are invalid."},
        500: {"description": "ANTHROPIC_API_KEY is not configured."},
        502: {"description": "Claude could not be reached."},
        503: {"description": "The MCP server could not be listed, so project tools were unavailable."},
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


@app.get("/health")
def health():
    return {"status": "ok"}
