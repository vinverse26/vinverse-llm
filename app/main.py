from dotenv import load_dotenv

load_dotenv()

import json
from typing import Optional, List, Dict, Any

from fastapi import FastAPI
from pydantic import BaseModel

from .gateway import GatewayRequest, GatewayResponse, handle_gateway
from .mcp_client import fetch_project_context
from .model_router import call_model
from .prompts import SYSTEM_PROMPT, extract_json

app = FastAPI(
    title="Vinverse LLM Orchestrator",
    description=(
        "POST /consult is the application chat endpoint. "
        "POST /v1/messages is an Anthropic Messages gateway: it forwards the standard "
        "request parameters to Claude and, by default, runs a multi-step loop over the "
        "tools advertised by the Vinverse MCP server."
    ),
)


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
                "with this shape."
            ),
        },
        422: {"description": "The request parameters are invalid."},
        500: {"description": "ANTHROPIC_API_KEY is not configured."},
        502: {"description": "Claude could not be reached."},
        503: {"description": "The MCP server could not be listed, so project tools were unavailable."},
    },
)
async def create_message(payload: GatewayRequest):
    """Send a Claude Messages request, optionally running Vinverse MCP tools.

    Claude chooses which discovered tools to call. This service executes those
    MCP tools and sends the results back until Claude returns a final answer
    or `vinverse.max_steps` is reached. Set `vinverse.use_mcp_tools` to false
    to skip the MCP server and make a single Claude call.
    """
    return await handle_gateway(payload)


@app.get("/health")
def health():
    return {"status": "ok"}
