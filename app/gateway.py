"""
Anthropic-compatible gateway with a server-side tool loop.

POST /v1/messages accepts the current Messages parameters and calls Claude with
ANTHROPIC_API_KEY. When Vinverse MCP tools are enabled (the default for
callers that do not send a platform UI Origin), the gateway lists the live
MCP catalog, offers that catalog to Claude, executes only the tools Claude
selects, and repeats until a final answer or `vinverse.max_steps`.

A request whose Origin is one of the platform UI origins always runs with
MCP tools off, so a browser chat cannot invoke deploy_app. The caller should
still send vinverse.use_mcp_tools false.

Tool selection is the model's, not a hardcoded list. POST /consult still
prefetches only get_project_state and list_project_documents; this module does
not.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from typing import Any, AsyncIterator, Literal, Optional, Union

from anthropic import APIConnectionError, APIStatusError
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .cors import is_ui_origin
from .mcp_client import execute_mcp_tools, list_mcp_tools
from .mcp_client import MCPUnavailable
from .model_router import MissingAPIKey, get_anthropic_client

log = logging.getLogger("vinverse-llm.gateway")

# The current SDK (anthropic 2.x) speaks API version 2026-10-21, which rejects
# temperature, top_p, and top_k. Requests that set them are sent as 2023-06-01.
LEGACY_SAMPLING_API_VERSION = "2023-06-01"
CURRENT_API_VERSION = "2026-10-21"
FAST_MODE_BETA = "fast-mode-2026-02-01"
_SECRET_RE = re.compile(r"sk-ant-[A-Za-z0-9_\-]+")

AGENT_GUIDANCE = (
    "You can call tools to read Vinverse project data and to deploy applications. "
    "The tool list on this request is the live MCP catalog. "
    "Call a tool only when the request needs that data or action, and call only the tools that are needed. "
    "Do not call a tool again when its result is already in the conversation."
)

# Fields that the 2026-10-21 Messages API understands and that we do not send
# when a request has been pinned to 2023-06-01 for sampling parameters.
_NEW_API_FIELDS = (
    "speed",
    "output_config",
    "diagnostics",
    "inference_geo",
    "container",
    "cache_control",
    "user_profile_id",
    "workspace_id",
)


def scrub(text: str) -> str:
    return _SECRET_RE.sub("[redacted]", text)


def to_plain(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", exclude_none=True, by_alias=True)
    if isinstance(value, list):
        return [to_plain(item) for item in value]
    return value


class CacheControl(BaseModel):
    type: Literal["ephemeral"] = Field(description="Mark a prompt-cache breakpoint.")
    ttl: Optional[Literal["5m", "1h"]] = Field(None, description="Cache breakpoint lifetime. Defaults to 5m when omitted.")


class ThinkingEnabled(BaseModel):
    type: Literal["enabled"]
    budget_tokens: int = Field(
        ...,
        ge=1024,
        description="Token budget for extended thinking. Must be at least 1024 and less than max_tokens. Counts toward max_tokens.",
    )
    display: Optional[Literal["summarized", "omitted"]] = Field(
        None,
        description="summarized returns thinking text. omitted redacts it but keeps the signature needed on later turns.",
    )


class ThinkingAdaptive(BaseModel):
    type: Literal["adaptive"] = Field(description="Claude decides when and how much to think.")
    display: Optional[Literal["summarized", "omitted"]] = None


class ThinkingDisabled(BaseModel):
    type: Literal["disabled"]


class ThinkingBetweenTools(BaseModel):
    type: Literal["between_tools"] = Field(description="Think between tool calls.")


ThinkingConfig = Union[ThinkingEnabled, ThinkingAdaptive, ThinkingDisabled, ThinkingBetweenTools]


class ToolChoiceAuto(BaseModel):
    type: Literal["auto"]
    disable_parallel_tool_use: Optional[bool] = None


class ToolChoiceAny(BaseModel):
    type: Literal["any"]
    disable_parallel_tool_use: Optional[bool] = None


class ToolChoiceTool(BaseModel):
    type: Literal["tool"]
    name: str
    disable_parallel_tool_use: Optional[bool] = None


class ToolChoiceNone(BaseModel):
    type: Literal["none"]


ToolChoice = Union[ToolChoiceAuto, ToolChoiceAny, ToolChoiceTool, ToolChoiceNone]


class ToolDefinition(BaseModel):
    """A client tool or an Anthropic server tool.

    Server tools (web search, code execution, and the other typed tools) are
    forwarded to Claude. This service executes only MCP tools.
    """

    model_config = ConfigDict(extra="allow")

    name: Optional[str] = Field(None, description="Required for a client tool. Some Anthropic toolset entries have no name.")
    description: Optional[str] = None
    input_schema: Optional[dict[str, Any]] = Field(
        None,
        description="JSON Schema for the tool input Claude will produce.",
    )
    type: Optional[str] = Field(
        None,
        description="Set for an Anthropic server tool, for example web_search_20260318. Omit for a normal client tool.",
    )
    cache_control: Optional[CacheControl] = None


class InputMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: Literal["user", "assistant", "system"]
    content: Union[str, list[dict[str, Any]]] = Field(
        ...,
        description="A string, or an array of content blocks (text, image, tool_use, tool_result, thinking, and the other Messages block types).",
    )

    @field_validator("content")
    @classmethod
    def content_not_empty(cls, value: Union[str, list]) -> Union[str, list]:
        if isinstance(value, str) and not value.strip():
            raise ValueError("content must not be empty")
        if isinstance(value, list) and len(value) == 0:
            raise ValueError("content must not be empty")
        return value


class JsonSchemaFormat(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    type: Literal["json_schema"]
    schema_: dict[str, Any] = Field(alias="schema", description="JSON Schema the response must follow.")


class OutputConfig(BaseModel):
    effort: Optional[Literal["low", "medium", "high", "xhigh", "max"]] = Field(
        None,
        description="How much effort Claude should spend. Accepted values are low, medium, high, xhigh, and max.",
    )
    format: Optional[JsonSchemaFormat] = None


class Metadata(BaseModel):
    model_config = ConfigDict(extra="allow")

    user_id: Optional[str] = Field(
        None,
        max_length=512,
        description="Opaque end-user id for abuse detection. Do not send a name, email, or phone number.",
    )


class SystemTextBlock(BaseModel):
    model_config = ConfigDict(extra="allow")

    type: Literal["text"] = "text"
    text: str = Field(..., min_length=1)
    cache_control: Optional[CacheControl] = None


class ProjectContext(BaseModel):
    """Durable project facts. The UI should store these and send them back on each request."""

    summary: Optional[str] = Field(None, description="The user's goal in their words.")
    delivery: Optional[Literal["diy", "hire"]] = Field(None, description="Whether the user will do the work or hire.")
    address: Optional[str] = Field(None, description="Property address, once the user has given it.")
    scope: Optional[Literal["entire", "partial"]] = Field(
        None,
        description="entire when the whole visible job is in scope. partial when only a section is.",
    )
    service: Optional[str] = Field(None, description="Short name of the work, such as gutter installation.")
    pictures: list[str] = Field(default_factory=list, description="Filenames the user already uploaded.")


class GatewayOptions(BaseModel):
    """Controls that are not part of the Anthropic Messages API."""

    use_mcp_tools: bool = Field(
        True,
        description=(
            "When true, list the live Vinverse MCP catalog and let Claude call those tools. "
            "The service executes the tools Claude selects and feeds the results back, up to max_steps. "
            "Set false for a single Claude call that does not contact the MCP server. "
            "Requests from a platform UI origin always run with this false, even when the body sets true, "
            "so a browser chat cannot invoke deploy_app. Other clients keep the default of true."
        ),
    )
    max_steps: int = Field(
        8,
        ge=1,
        le=16,
        description=(
            "Maximum number of MCP tool rounds. Each round is one model response that is executed and sent back. "
            "The next model call after the cap, if it still requests tools, is returned with vinverse.stopped_reason max_steps."
        ),
    )
    project_id: Optional[str] = Field(
        None,
        description="Optional hint added to the system prompt so project tools get the right project_id. Not injected into tool arguments. Outreach mail puts this id in the subject and the body; use a VV-1042 style id so replies attribute.",
    )
    consultant: Optional[bool] = Field(
        None,
        description=(
            "Master Consultant triage. Null means on for platform UI origins and off otherwise. "
            "True forces it. False keeps a raw Claude call."
        ),
    )
    project_context: Optional["ProjectContext"] = Field(
        None,
        description=(
            "Facts the UI already stored for this project. Send this on every chat request. "
            "The service will not ask again for delivery, address, scope, or pictures that are set here."
        ),
    )


class GatewayRequest(BaseModel):
    """Body for POST /v1/messages.

    Snake-case fields match the Anthropic Messages API. `vinverse` holds the
    gateway's own options. Sampling parameters (`temperature`, `top_p`,
    `top_k`) are accepted and forwarded on API version 2023-06-01 because the
    current API version, 2026-10-21, rejects them.
    """

    model_config = ConfigDict(
        protected_namespaces=(),
        json_schema_extra={
            "examples": [
                {
                    "model": "claude-sonnet-4-5",
                    "max_tokens": 1024,
                    "system": "You are the Vinverse consultant.",
                    "messages": [{"role": "user", "content": "What documents are on this project?"}],
                    "thinking": {"type": "adaptive"},
                    "vinverse": {"project_id": "prj_123", "max_steps": 8, "use_mcp_tools": True},
                },
                {
                    "model": "claude-haiku-5-5",
                    "max_tokens": 1024,
                    "stream": True,
                    "system": "You are the Master Consultant.\n\nPROJECT CONTEXT:\nproblem: pricing",
                    "messages": [{"role": "user", "content": "What should we decide?"}],
                    "vinverse": {"use_mcp_tools": False},
                },
            ]
        },
    )

    model: str = Field(..., description="Claude model id, for example claude-sonnet-4-5.", min_length=1)
    max_tokens: int = Field(..., ge=0, description="Maximum tokens to generate on each model call. Thinking tokens count toward this.")
    messages: list[InputMessage] = Field(..., min_length=1, description="Conversation turns. At least one message is required.")
    system: Optional[Union[str, list[SystemTextBlock]]] = Field(
        None,
        description="System prompt as a string or as text blocks. When MCP tools are offered, a short tool-use instruction is appended.",
    )
    temperature: Optional[float] = Field(
        None,
        ge=0,
        le=1,
        description=(
            "Sampling temperature. The current Messages API (2026-10-21) rejects this field, so the gateway "
            "forwards it on API version 2023-06-01. Omit it to stay on 2026-10-21. Claude 4.7 and later only "
            "accept the default. Must be 1 when thinking is enabled."
        ),
    )
    top_p: Optional[float] = Field(
        None,
        ge=0,
        le=1,
        description="Nucleus sampling. Forwarded on API version 2023-06-01. Cannot be combined with thinking.",
    )
    top_k: Optional[int] = Field(
        None,
        ge=0,
        description="Sample from the top K tokens. Forwarded on API version 2023-06-01. Cannot be combined with thinking.",
    )
    stream: bool = Field(
        False,
        description=(
            "When true, the response is text/event-stream. Each event is one SSE frame "
            "(an event name, a JSON data line, and a blank line) that a browser fetch reader can split on."
        ),
    )
    stop_sequences: Optional[list[str]] = Field(None, description="Custom strings that stop generation.")
    tools: Optional[list[ToolDefinition]] = Field(
        None,
        description=(
            "Extra tools merged with the MCP catalog. A name that matches an MCP tool keeps the MCP definition, "
            "and the service executes it. Any other client tool is not executed: the response stops with stop_reason tool_use "
            "so the caller can run it. Anthropic server tools are forwarded and are not executed here."
        ),
    )
    tool_choice: Optional[ToolChoice] = Field(None, description="auto, any, none, or a specific tool name.")
    thinking: Optional[ThinkingConfig] = Field(
        None,
        description="Extended thinking. enabled requires budget_tokens. adaptive lets Claude decide. disabled turns thinking off.",
    )
    metadata: Optional[Metadata] = None
    output_config: Optional[OutputConfig] = Field(None, description="Effort and optional JSON schema output. Requires API version 2026-10-21.")
    service_tier: Optional[Literal["auto", "standard_only"]] = None
    speed: Optional[Literal["standard", "fast"]] = Field(
        None,
        description="fast requests high output tokens per second. The gateway adds the fast-mode-2026-02-01 beta header.",
    )
    cache_control: Optional[CacheControl] = Field(None, description="Top-level prompt-cache breakpoint on the last cacheable block.")
    container: Optional[dict[str, Any]] = Field(None, description="Container id and skills, forwarded as-is.")
    diagnostics: Optional[dict[str, Any]] = Field(None, description="Prompt-cache diagnostics, including previous_message_id.")
    inference_geo: Optional[str] = None
    user_profile_id: Optional[str] = Field(None, description="Forwarded to the anthropic-user-profile-id header.")
    workspace_id: Optional[str] = Field(None, description="Forwarded to the anthropic-workspace-id header.")
    vinverse: GatewayOptions = Field(default_factory=GatewayOptions)

    @field_validator("stop_sequences")
    @classmethod
    def stop_sequences_not_blank(cls, value: Optional[list[str]]) -> Optional[list[str]]:
        if value is None:
            return value
        if any(not item for item in value):
            raise ValueError("stop_sequences entries must not be empty")
        return value

    @model_validator(mode="after")
    def check_cross_field_rules(self) -> "GatewayRequest":
        thinking_type = self.thinking.type if self.thinking is not None else None
        active_thinking = thinking_type in {"enabled", "adaptive", "between_tools"}
        if active_thinking:
            if self.temperature is not None and self.temperature != 1:
                raise ValueError("temperature must be omitted or set to 1 when thinking is enabled")
            if self.top_p is not None or self.top_k is not None:
                raise ValueError("top_p and top_k cannot be combined with thinking")
        if thinking_type == "enabled" and self.thinking is not None:
            budget = getattr(self.thinking, "budget_tokens", None)
            if isinstance(budget, int) and budget >= self.max_tokens:
                raise ValueError("thinking.budget_tokens must be less than max_tokens")

        sampling = self.temperature is not None or self.top_p is not None or self.top_k is not None
        if sampling:
            conflicts = [name for name in _NEW_API_FIELDS if getattr(self, name) is not None]
            if conflicts:
                raise ValueError(
                    "temperature, top_p, and top_k are rejected by Anthropic API version 2026-10-21. "
                    "This gateway forwards them on API version 2023-06-01, which cannot be combined with: "
                    + ", ".join(conflicts)
                )
        return self


class ToolCallTrace(BaseModel):
    name: str
    tool_use_id: str
    is_error: bool
    input: dict[str, Any] = Field(default_factory=dict)


class ChatOption(BaseModel):
    """One clickable choice. The UI should send `label` as the next user message."""

    id: str = Field(description="Stable id, for example hire or outreach_5.")
    label: str = Field(description="Button text.")


class TokenReport(BaseModel):
    """Token counts for the UI. cost_usd is null unless ANTHROPIC_MODEL_PRICES prices this model."""

    input_tokens: int
    output_tokens: int
    model: Optional[str] = None
    cost_usd: Optional[float] = Field(None, description="USD estimate from ANTHROPIC_MODEL_PRICES. Null when that model is not priced.")
    source: Literal["model", "triage"] = Field(description="triage means no model call. model means Claude's reported usage.")


class VinverseTrace(BaseModel):
    steps: int = Field(description="Number of Claude calls made for this request.")
    tools_offered: list[str] = Field(description="Tool names Claude was allowed to choose from, MCP catalog first.")
    tool_calls: list[ToolCallTrace] = Field(description="MCP tools that were actually executed, in order.")
    stopped_reason: Optional[Literal["max_steps", "client_tool"]] = Field(
        None,
        description="max_steps when the safety cap stopped the loop. client_tool when a non-MCP tool was requested and handed back.",
    )
    usage_total: dict[str, Any] = Field(description="Token usage summed across every Claude call in the loop.")
    api_version: str = Field(description="Anthropic API version used for the model calls.")
    options: list[ChatOption] = Field(
        default_factory=list,
        description="Clickable choices. Empty when the reply does not ask the user to pick.",
    )
    why: Optional[str] = Field(None, description="Why the consultant asked, also included in the reply text.")
    next_step: Optional[str] = Field(
        None,
        description="ask_delivery, ask_address, ask_pictures, search_bidders, offer_outreach, or confirm_outreach.",
    )
    usage: Optional[TokenReport] = Field(None, description="Counts for this response, plus cost when the model is priced.")


class GatewayResponse(BaseModel):
    """Non-streaming response: an Anthropic message plus a vinverse trace.

    Streaming responses are text/event-stream and are not this object. The
    final SSE event, vinverse.message, has this shape.
    """

    model_config = ConfigDict(protected_namespaces=(), extra="allow")

    id: str
    type: Literal["message"] = "message"
    role: Literal["assistant"] = "assistant"
    model: str
    content: list[dict[str, Any]]
    stop_reason: Optional[str] = None
    stop_sequence: Optional[str] = None
    usage: dict[str, Any]
    vinverse: VinverseTrace


def merge_tools(mcp_tools: list[dict], client_tools: list[dict]) -> tuple[list[dict], set[str]]:
    """MCP tools are executable and win on name clashes. Other tools are forwarded only."""
    merged: list[dict] = []
    seen: set[str] = set()
    executable: set[str] = set()
    for tool in mcp_tools:
        name = tool.get("name")
        if not name or name in seen:
            continue
        seen.add(name)
        executable.add(name)
        merged.append(tool)
    for tool in client_tools:
        name = tool.get("name")
        if name and name in seen:
            continue
        if name:
            seen.add(name)
        merged.append(tool)
    return merged, executable


def compose_system(
    system: Any,
    *,
    mcp_tools: list[dict],
    project_id: Optional[str],
) -> Optional[Union[str, list]]:
    plain = to_plain(system) if system is not None else None
    if isinstance(plain, str) and not plain.strip():
        plain = None
    if not mcp_tools:
        return plain
    guidance = AGENT_GUIDANCE
    if project_id:
        guidance += f' The current project_id is "{project_id}".'
    if plain is None:
        return guidance
    if isinstance(plain, str):
        return plain.rstrip() + "\n\n" + guidance
    if isinstance(plain, list):
        return [*plain, {"type": "text", "text": guidance}]
    return plain


def build_create_params(payload: GatewayRequest, tools: list[dict]) -> tuple[dict[str, Any], str]:
    """Build kwargs for messages.create / messages.stream, plus the API version used.

    `tools` may still carry the internal `_mcp` flag. That flag is removed before
    the list is sent to Claude. It decides whether the MCP guidance is appended
    to the system prompt.
    """
    sampling = payload.temperature is not None or payload.top_p is not None or payload.top_k is not None
    api_version = LEGACY_SAMPLING_API_VERSION if sampling else CURRENT_API_VERSION
    mcp_tools = [tool for tool in tools if tool.get("_mcp")]

    params: dict[str, Any] = {
        "model": payload.model,
        "max_tokens": payload.max_tokens,
        "messages": to_plain(payload.messages),
    }
    system = compose_system(
        payload.system,
        mcp_tools=mcp_tools,
        project_id=payload.vinverse.project_id if mcp_tools else None,
    )
    if system is not None:
        params["system"] = system

    optional_fields = (
        "stop_sequences",
        "tool_choice",
        "thinking",
        "metadata",
        "service_tier",
    )
    for name in optional_fields:
        value = to_plain(getattr(payload, name))
        if value is not None:
            params[name] = value

    public_tools = _strip_internal(tools)
    if public_tools:
        params["tools"] = public_tools

    if not sampling:
        for name in _NEW_API_FIELDS:
            value = to_plain(getattr(payload, name))
            if value is not None:
                params[name] = value

    extra_body: dict[str, Any] = {}
    extra_headers: dict[str, str] = {}
    if sampling:
        extra_headers["anthropic-version"] = LEGACY_SAMPLING_API_VERSION
        if payload.temperature is not None:
            extra_body["temperature"] = payload.temperature
        if payload.top_p is not None:
            extra_body["top_p"] = payload.top_p
        if payload.top_k is not None:
            extra_body["top_k"] = payload.top_k
    if payload.speed == "fast" and not sampling:
        extra_headers["anthropic-beta"] = FAST_MODE_BETA
    if extra_body:
        params["extra_body"] = extra_body
    if extra_headers:
        params["extra_headers"] = extra_headers
    return params, api_version


def _strip_internal(tools: list[dict]) -> list[dict]:
    cleaned = []
    for tool in tools:
        item = dict(tool)
        item.pop("_mcp", None)
        cleaned.append(item)
    return cleaned


def prepare_tools(payload: GatewayRequest, mcp_tools: Optional[list[dict]]) -> tuple[list[dict], set[str]]:
    """Merge the MCP catalog with caller tools. MCP entries are marked with `_mcp`."""
    flagged = []
    for tool in mcp_tools or []:
        flagged.append({**tool, "_mcp": True})
    client_tools = to_plain(payload.tools) if payload.tools else []
    merged, executable = merge_tools(flagged, client_tools)
    if payload.tool_choice is not None and not merged:
        raise HTTPException(
            status_code=422,
            detail="tool_choice was set but there are no tools to offer. Pass tools or enable vinverse.use_mcp_tools.",
        )
    return merged, executable


def _add_usage(total: dict[str, Any], usage: Any) -> None:
    if not isinstance(usage, dict):
        return
    for key, value in usage.items():
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            total[key] = int(total.get(key, 0)) + value
        elif isinstance(value, dict):
            nested = total.setdefault(key, {})
            if isinstance(nested, dict):
                _add_usage(nested, value)


def _public_message(message: Any) -> dict[str, Any]:
    if isinstance(message, dict):
        data = dict(message)
    elif hasattr(message, "model_dump"):
        data = message.model_dump(mode="json")
    else:
        raise TypeError("Claude response could not be serialized")
    data.pop("vinverse", None)
    return data


def _text_from_content(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
    return "".join(parts)


def _tool_uses(content: Any) -> list[dict]:
    if not isinstance(content, list):
        return []
    uses = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            uses.append(block)
    return uses


class AnthropicModelClient:
    def __init__(self, client: Any):
        self._client = client

    async def complete(self, params: dict[str, Any], emit=None) -> Any:
        if emit is None:
            return await self._client.messages.create(**params)
        async with self._client.messages.stream(**params) as stream:
            async for event in stream:
                event_type = getattr(event, "type", "event")
                if hasattr(event, "model_dump"):
                    data = event.model_dump(mode="json")
                else:
                    data = {"type": event_type}
                await emit(event_type, data)
            return await stream.get_final_message()


async def run_gateway(
    payload: GatewayRequest,
    mcp_tools: Optional[list[dict]],
    model_client: AnthropicModelClient,
    emit=None,
    origin: str | None = None,
) -> dict[str, Any]:
    from .consultant.behavior import augment_system
    from .consultant.reply import (
        consultant_enabled,
        facts_from_request,
        parse_model_reply,
        planned_turn,
        triage_message,
    )
    from .consultant.usage import usage_from_message
    from .outreach.flow import resolve_turn

    consultant = consultant_enabled(payload, origin)
    if consultant:
        turn = planned_turn(payload)
        if turn is not None:
            turn = resolve_turn(turn, payload.vinverse.project_id, payload)
            message = triage_message(payload.model, turn, CURRENT_API_VERSION)
            if emit is not None:
                await emit("vinverse.tools", {"tools": []})
                await emit("vinverse.usage", message["vinverse"]["usage"])
                if message["vinverse"]["options"]:
                    await emit("vinverse.options", {"options": message["vinverse"]["options"]})
                await emit(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": turn.reply},
                    },
                )
            return message
        payload = payload.model_copy(deep=True)
        payload.system = augment_system(payload.system, facts_from_request(payload))

    merged, executable = prepare_tools(payload, mcp_tools)
    params, api_version = build_create_params(payload, merged)

    messages = list(params["messages"])
    usage_total: dict[str, Any] = {}
    tool_calls: list[dict[str, Any]] = []
    steps = 0
    stopped_reason: Optional[str] = None
    last_public: Optional[dict[str, Any]] = None
    executed_rounds = 0
    max_steps = payload.vinverse.max_steps
    buffered_deltas: list[dict] = []

    async def consulting_emit(event: str, data: dict) -> None:
        if event == "content_block_delta":
            buffered_deltas.append(data)
            return
        if emit is not None:
            await emit(event, data)

    model_emit = consulting_emit if consultant and emit is not None else emit

    if emit is not None:
        await emit("vinverse.tools", {"tools": [tool.get("name") for tool in merged if tool.get("name")]})

    while True:
        # One more model call than tool rounds is allowed, so the loop can
        # finish with a final answer after the last executed round.
        if steps >= max_steps + 1:
            stopped_reason = stopped_reason or "max_steps"
            break
        steps += 1
        call_params = {**params, "messages": messages}
        message = await model_client.complete(call_params, emit=model_emit)
        last_public = _public_message(message)
        _add_usage(usage_total, last_public.get("usage") or {})
        content = last_public.get("content") or []
        uses = _tool_uses(content)
        stop_reason = last_public.get("stop_reason")
        if stop_reason != "tool_use" or not uses:
            break

        pending_client = [block for block in uses if block.get("name") not in executable]
        if pending_client:
            stopped_reason = "client_tool"
            break
        if executed_rounds >= max_steps:
            stopped_reason = "max_steps"
            break

        calls: list[tuple[str, dict]] = []
        for block in uses:
            raw_input = block.get("input") if isinstance(block.get("input"), dict) else {}
            calls.append((block.get("name") or "", raw_input))
        results = await execute_mcp_tools(calls)
        tool_result_blocks = []
        for block, (name, raw_input), (text, is_error) in zip(uses, calls, results):
            tool_use_id = block.get("id") or ""
            tool_calls.append(
                {"name": name, "tool_use_id": tool_use_id, "is_error": is_error, "input": raw_input}
            )
            tool_result_blocks.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": text,
                    "is_error": is_error,
                }
            )
            if emit is not None:
                await emit(
                    "vinverse.tool_result",
                    {"name": name, "tool_use_id": tool_use_id, "is_error": is_error, "content": text},
                )
        messages = [
            *messages,
            {"role": "assistant", "content": content},
            {"role": "user", "content": tool_result_blocks},
        ]
        executed_rounds += 1

    if last_public is None:
        raise HTTPException(status_code=502, detail="Claude returned no message")

    offered = [tool.get("name") for tool in merged if tool.get("name")]
    options: list[dict] = []
    why = None
    if consultant:
        text = _text_from_content(last_public.get("content"))
        reply, options, why = parse_model_reply(text)
        if reply != text:
            last_public["content"] = [{"type": "text", "text": reply}]
            if emit is not None:
                await emit(
                    "content_block_delta",
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": reply}},
                )
        elif emit is not None:
            for data in buffered_deltas:
                await emit("content_block_delta", data)
    elif emit is not None:
        for data in buffered_deltas:
            await emit("content_block_delta", data)

    usage = usage_from_message(usage_total, payload.model)
    last_public["vinverse"] = {
        "steps": steps,
        "tools_offered": offered,
        "tool_calls": tool_calls,
        "stopped_reason": stopped_reason,
        "usage_total": usage_total,
        "api_version": api_version,
        "options": options,
        "why": why,
        "next_step": None,
        "usage": usage,
    }
    if emit is not None:
        await emit("vinverse.usage", usage)
        if options:
            await emit("vinverse.options", {"options": options})
    log.info(
        "gateway steps=%s tools_offered=%s tool_calls=%s stopped=%s",
        steps,
        len(offered),
        len(tool_calls),
        stopped_reason,
    )
    return last_public


def _api_error_detail(exc: APIStatusError) -> str:
    message = getattr(exc, "message", None) or str(exc)
    return scrub(str(message))


async def iter_gateway_sse(
    payload: GatewayRequest,
    mcp_tools: Optional[list[dict]],
    model_client: AnthropicModelClient,
    origin: str | None = None,
) -> AsyncIterator[str]:
    queue: asyncio.Queue = asyncio.Queue()

    async def emit(event: str, data: dict) -> None:
        await queue.put(("event", event, data))

    async def runner() -> None:
        try:
            result = await run_gateway(payload, mcp_tools, model_client, emit=emit, origin=origin)
            await queue.put(("done", result))
        except Exception as exc:  # noqa: BLE001 — translated into an SSE error event
            await queue.put(("error", exc))

    task = asyncio.create_task(runner())
    try:
        while True:
            item = await queue.get()
            kind = item[0]
            if kind == "event":
                yield _sse(item[1], item[2])
            elif kind == "done":
                yield _sse("vinverse.message", item[1])
                break
            else:
                yield _sse("vinverse.error", _error_payload(item[1]))
                break
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def _error_payload(exc: Exception) -> dict:
    if isinstance(exc, HTTPException):
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        return {"status": exc.status_code, "detail": scrub(detail)}
    if isinstance(exc, APIStatusError):
        return {"status": exc.status_code, "detail": _api_error_detail(exc)}
    return {"status": getattr(exc, "status_code", None), "detail": scrub(str(exc))}


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


def disable_mcp_for_ui_origin(payload: GatewayRequest, origin: str | None) -> None:
    """Keep deploy_app off the browser chat path.

    Server callers do not send a platform UI Origin, so their default stays
    use_mcp_tools true. A browser on an allowed origin can set the flag or
    omit it; either way the catalog is not listed and no MCP tool runs.
    """
    if not is_ui_origin(origin):
        return
    if payload.vinverse.use_mcp_tools:
        log.info("MCP tools disabled for UI origin %s", origin)
    payload.vinverse.use_mcp_tools = False


async def handle_gateway(payload: GatewayRequest, origin: str | None = None):
    disable_mcp_for_ui_origin(payload, origin)
    try:
        client = get_anthropic_client()
    except MissingAPIKey as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    mcp_tools: Optional[list[dict]]
    if payload.vinverse.use_mcp_tools:
        try:
            mcp_tools = await list_mcp_tools()
        except MCPUnavailable as exc:
            raise HTTPException(status_code=503, detail=scrub(str(exc))) from exc
    else:
        mcp_tools = None

    # Reject tool_choice with an empty tool list before a stream starts,
    # so the caller gets a 422 instead of an error event.
    prepare_tools(payload, mcp_tools)

    model_client = AnthropicModelClient(client)
    if payload.stream:
        return StreamingResponse(
            iter_gateway_sse(payload, mcp_tools, model_client, origin=origin),
            media_type="text/event-stream",
            headers={
                # no-transform asks proxies not to compress or buffer the event stream.
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
            },
        )
    try:
        return await run_gateway(payload, mcp_tools, model_client, origin=origin)
    except APIStatusError as exc:
        raise HTTPException(status_code=exc.status_code, detail=_api_error_detail(exc)) from exc
    except APIConnectionError as exc:
        raise HTTPException(status_code=502, detail=scrub(str(exc))) from exc
