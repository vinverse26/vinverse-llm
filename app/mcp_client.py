"""
MCP client — this is what makes the Orchestrator an MCP *client* rather than
just another service calling the Application API directly.

`fetch_project_context` is the narrow path used by POST /consult: it always
reads get_project_state and list_project_documents.

The gateway does not assume that pair. It calls `list_mcp_tools()` and
executes whatever the live server advertises. As of the vinverse-mcp server
and its README, that catalog is:

- get_project_state(project_id)
- list_project_documents(project_id)
- get_document(document_id)
- list_project_members(project_id)
- deploy_app(repo_name, project_type, github_repo, ...)
- deploy_app_status(repo_name, project_type, github_repo)

New server tools show up on the next list_tools call without a code change here.

Note on the mcp SDK: the ClientSession / streamablehttp_client API shown here
matches recent versions of the `mcp` Python package. If your installed
version's import paths differ, check `python -c "import mcp; print(mcp.__file__)"`
and the package's own examples — this has moved around across releases.
"""
import json
import os
from contextlib import asynccontextmanager

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

MCP_SERVER_URL = os.getenv("MCP_SERVER_URL", "http://localhost:8001/mcp")


class MCPUnavailable(RuntimeError):
    """The MCP server could not be listed. Tool execution failures are separate."""


def _extract_tool_json(tool_result):
    for block in tool_result.content:
        if getattr(block, "type", None) == "text":
            try:
                return json.loads(block.text)
            except json.JSONDecodeError:
                return block.text
    return None


@asynccontextmanager
async def open_mcp_session():
    async with streamablehttp_client(MCP_SERVER_URL) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


def anthropic_tool_from_mcp(tool) -> dict:
    """Convert an MCP tool descriptor into an Anthropic client tool."""
    schema = getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", None)
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}}
    description = getattr(tool, "description", None) or ""
    return {
        "name": tool.name,
        "description": description,
        "input_schema": schema,
    }


def mcp_tool_result_payload(result) -> tuple[str, bool]:
    """Flatten an MCP CallToolResult into text plus an error flag."""
    is_error = bool(getattr(result, "isError", False) or getattr(result, "is_error", False))
    chunks: list[str] = []
    for block in getattr(result, "content", None) or []:
        if isinstance(block, dict):
            text = block.get("text")
        else:
            text = getattr(block, "text", None)
        if text:
            chunks.append(text)
    text = "\n".join(chunks).strip()
    if not text:
        text = "Tool failed with no details." if is_error else "(no content)"
    return text, is_error


async def list_mcp_tools() -> list[dict]:
    """Return every tool the configured MCP server currently exposes."""
    try:
        async with open_mcp_session() as session:
            listed = await session.list_tools()
    except Exception as exc:
        raise MCPUnavailable(
            f"Could not list tools from the MCP server at {MCP_SERVER_URL}: {exc.__class__.__name__}: {exc}"
        ) from exc
    tools = getattr(listed, "tools", None) or []
    return [anthropic_tool_from_mcp(tool) for tool in tools]


async def execute_mcp_tools(calls: list[tuple[str, dict]]) -> list[tuple[str, bool]]:
    """Run one round of MCP tool calls on a single session, in order.

    A connection failure marks every call in the round as an error result so
    the model can recover, instead of dropping the HTTP request mid-loop.
    """
    if not calls:
        return []
    try:
        async with open_mcp_session() as session:
            results: list[tuple[str, bool]] = []
            for name, arguments in calls:
                try:
                    result = await session.call_tool(name, arguments or {})
                    results.append(mcp_tool_result_payload(result))
                except Exception as exc:  # noqa: BLE001 — one bad tool should not kill the round
                    results.append((f"Tool execution failed: {exc}", True))
            return results
    except Exception as exc:  # noqa: BLE001 — surfaced to the model as tool errors
        message = f"Tool execution failed: {exc}"
        return [(message, True) for _ in calls]


async def fetch_project_context(project_id: str) -> dict:
    async with open_mcp_session() as session:
        state_result = await session.call_tool("get_project_state", {"project_id": project_id})
        docs_result = await session.call_tool("list_project_documents", {"project_id": project_id})
        return {
            "state": _extract_tool_json(state_result) or {},
            "documents": _extract_tool_json(docs_result) or [],
        }
