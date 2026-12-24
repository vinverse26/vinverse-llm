"""Gateway validation, parameter forwarding, and the MCP agent loop.

Claude and the MCP server are mocked. Nothing here calls the real Anthropic API.
"""
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.gateway import scrub
from app.main import app


def _client():
    return TestClient(app)


def base_payload(**overrides):
    payload = {
        "model": "claude-sonnet-4-5",
        "max_tokens": 800,
        "messages": [{"role": "user", "content": "Hello"}],
        "vinverse": {"use_mcp_tools": False},
    }
    payload.update(overrides)
    return payload


class FakeMessage:
    def __init__(self, content, stop_reason="end_turn", id="msg_test", usage=None):
        self._data = {
            "id": id,
            "type": "message",
            "model": "claude-sonnet-4-5",
            "role": "assistant",
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": usage or {"input_tokens": 5, "output_tokens": 7},
        }

    def model_dump(self, **kwargs):
        return json.loads(json.dumps(self._data))


class FakeEvent:
    def __init__(self, event_type, data):
        self.type = event_type
        self._data = data

    def model_dump(self, **kwargs):
        return dict(self._data)


class FakeStream:
    def __init__(self, message):
        self._message = message

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def __aiter__(self):
        text = ""
        for block in self._message._data["content"]:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text", "")
                break
        # Two deltas when the text is long enough, so tests can show a fetch
        # reader receives the answer in more than one frame.
        if len(text) > 1:
            mid = len(text) // 2
            parts = [text[:mid], text[mid:]]
        elif text:
            parts = [text]
        else:
            parts = []
        self._events = [
            FakeEvent(
                "content_block_delta",
                {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": part}},
            )
            for index, part in enumerate(parts)
        ]
        self._index = 0
        return self

    async def __anext__(self):
        if self._index >= len(self._events):
            raise StopAsyncIteration
        event = self._events[self._index]
        self._index += 1
        return event

    async def get_final_message(self):
        return self._message


class FakeMessages:
    def __init__(self, script):
        self.script = list(script)
        self.created = []
        self.streamed = []

    def _pop(self):
        if not self.script:
            raise AssertionError("the test script ran out of Claude messages")
        return self.script.pop(0)

    async def create(self, **kwargs):
        self.created.append(kwargs)
        return self._pop()

    def stream(self, **kwargs):
        self.streamed.append(kwargs)
        return FakeStream(self._pop())


class FakeAnthropic:
    def __init__(self, script):
        self.messages = FakeMessages(script)


class FakeMCP:
    def __init__(self, tools, results=None, fail=None):
        self.tools = tools
        self.results = results or {}
        self.fail = fail or set()
        self.calls = []

    async def list_tools(self):
        return SimpleNamespace(tools=self.tools)

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if name in self.fail:
            raise RuntimeError("boom")
        text = self.results.get(name, "{}")
        return SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text=text)])


def mcp_tool(name, description, field):
    return SimpleNamespace(
        name=name,
        description=description,
        inputSchema={
            "type": "object",
            "properties": {field: {"type": "string"}},
            "required": [field],
        },
    )


CATALOG = [
    mcp_tool("get_project_state", "Fetch the canonical project state.", "project_id"),
    mcp_tool("list_project_documents", "List documents on a project.", "project_id"),
    mcp_tool("get_document", "Fetch one document by id.", "document_id"),
    mcp_tool("list_project_members", "List people on a project.", "project_id"),
    mcp_tool("deploy_app", "Provision and deploy a repository.", "repo_name"),
    mcp_tool("deploy_app_status", "Check a deployment started by deploy_app.", "repo_name"),
    mcp_tool("future_tool", "A tool the MCP server added after this repo was written.", "query"),
]


def install_claude(monkeypatch, script):
    fake = FakeAnthropic(script)
    monkeypatch.setattr("app.gateway.get_anthropic_client", lambda: fake)
    return fake


def install_mcp(monkeypatch, results=None, fail=None):
    session = FakeMCP(CATALOG, results=results, fail=fail)

    @asynccontextmanager
    async def open_session():
        yield session

    monkeypatch.setattr("app.mcp_client.open_mcp_session", open_session)
    return session


def final_text(text="Done.", id="msg_final"):
    return FakeMessage([{"type": "text", "text": text}], stop_reason="end_turn", id=id)


def tool_use(name, tool_input, tool_id, preface=None):
    content = []
    if preface:
        content.append({"type": "text", "text": preface})
    content.append({"type": "tool_use", "id": tool_id, "name": name, "input": tool_input})
    return FakeMessage(content, stop_reason="tool_use", id=tool_id)


def test_scrub_redacts_anthropic_keys():
    assert "sk-ant" not in scrub("leaked sk-ant-api03_example-key")
    assert "[redacted]" in scrub("leaked sk-ant-api03_example-key")


def test_docs_and_openapi_list_the_gateway():
    with _client() as client:
        docs = client.get("/docs")
        spec = client.get("/openapi.json")
    assert docs.status_code == 200
    assert "swagger" in docs.text.lower()
    schema = spec.json()
    assert "/v1/messages" in schema["paths"]
    assert "/consult" in schema["paths"]
    assert "/health" in schema["paths"]
    body = schema["components"]["schemas"]["GatewayRequest"]["properties"]
    for name in (
        "model",
        "messages",
        "system",
        "max_tokens",
        "temperature",
        "top_p",
        "top_k",
        "stream",
        "thinking",
        "tools",
        "tool_choice",
        "stop_sequences",
        "metadata",
        "output_config",
        "speed",
        "vinverse",
    ):
        assert name in body
    consult = schema["components"]["schemas"]["ConsultResponse"]["properties"]
    assert set(consult) == {"reply", "proposed_state_changes", "options", "why"}


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"model": ""}, "model"),
        ({"messages": []}, "messages"),
        ({"messages": [{"role": "user", "content": "  "}]}, "empty"),
        ({"messages": [{"role": "tool", "content": "Hi"}]}, "role"),
        ({"temperature": 1.5}, "less than or equal"),
        ({"thinking": {"type": "enabled", "budget_tokens": 100}, "max_tokens": 2000}, "1024"),
        ({"thinking": {"type": "enabled", "budget_tokens": 1024}, "max_tokens": 1024}, "less than max_tokens"),
        ({"thinking": {"type": "adaptive"}, "temperature": 0.2}, "temperature must be omitted"),
        ({"thinking": {"type": "enabled", "budget_tokens": 1024}, "max_tokens": 2000, "top_k": 10}, "top_k"),
        ({"temperature": 0.2, "speed": "fast"}, "2026-10-21"),
        ({"temperature": 0.2, "output_config": {"effort": "low"}}, "output_config"),
        ({"vinverse": {"use_mcp_tools": False, "max_steps": 0}}, "max_steps"),
        ({"vinverse": {"use_mcp_tools": False, "max_steps": 100}}, "max_steps"),
        ({"stop_sequences": [""]}, "empty"),
    ],
)
def test_request_validation(overrides, needle):
    with _client() as client:
        response = client.post("/v1/messages", json=base_payload(**overrides))
    assert response.status_code == 422
    assert needle in response.text


def test_missing_required_fields():
    with _client() as client:
        response = client.post("/v1/messages", json={"messages": [{"role": "user", "content": "Hi"}]})
    assert response.status_code == 422
    assert "model" in response.text
    assert "max_tokens" in response.text


def test_tool_choice_without_tools_is_422(monkeypatch):
    install_claude(monkeypatch, [final_text()])
    with _client() as client:
        response = client.post(
            "/v1/messages",
            json=base_payload(tool_choice={"type": "none"}),
        )
    assert response.status_code == 422
    assert "tool_choice" in response.text


def test_missing_api_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr("app.model_router._client", None)
    with _client() as client:
        response = client.post("/v1/messages", json=base_payload())
    assert response.status_code == 500
    assert "ANTHROPIC_API_KEY" in response.json()["detail"]
    assert "sk-ant" not in response.text


def test_client_is_constructed_from_the_environment(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-real-key")
    monkeypatch.setattr("app.model_router._client", None)
    captured = {}

    class Dummy:
        pass

    def ctor(api_key):
        captured["api_key"] = api_key
        return Dummy()

    monkeypatch.setattr("app.model_router.AsyncAnthropic", ctor)
    from app.model_router import get_anthropic_client

    get_anthropic_client()
    assert captured["api_key"] == "test-not-a-real-key"


def test_forwards_current_message_parameters(monkeypatch):
    fake = install_claude(monkeypatch, [final_text("Forwarded.")])
    body = base_payload(
        model="claude-sonnet-4-5",
        max_tokens=2048,
        system="Be brief.",
        messages=[{"role": "user", "content": "Hello"}],
        stop_sequences=["END"],
        tool_choice={"type": "auto", "disable_parallel_tool_use": True},
        tools=[
            {
                "name": "echo",
                "description": "Echo text",
                "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}},
            }
        ],
        thinking={"type": "enabled", "budget_tokens": 1024, "display": "omitted"},
        metadata={"user_id": "user_hash"},
        output_config={"effort": "high", "format": {"type": "json_schema", "schema": {"type": "object"}}},
        service_tier="standard_only",
        speed="fast",
    )
    with _client() as client:
        response = client.post("/v1/messages", json=body)

    assert response.status_code == 200
    kwargs = fake.messages.created[0]
    assert kwargs["model"] == "claude-sonnet-4-5"
    assert kwargs["max_tokens"] == 2048
    assert kwargs["system"] == "Be brief."
    assert kwargs["messages"] == [{"role": "user", "content": "Hello"}]
    assert kwargs["stop_sequences"] == ["END"]
    assert kwargs["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    assert kwargs["tools"][0]["name"] == "echo"
    assert kwargs["thinking"] == {"type": "enabled", "budget_tokens": 1024, "display": "omitted"}
    assert kwargs["metadata"] == {"user_id": "user_hash"}
    assert kwargs["service_tier"] == "standard_only"
    assert kwargs["speed"] == "fast"
    assert kwargs["output_config"]["effort"] == "high"
    assert kwargs["output_config"]["format"]["schema"] == {"type": "object"}
    assert kwargs["extra_headers"]["anthropic-beta"] == "fast-mode-2026-02-01"
    assert "temperature" not in kwargs
    assert "extra_body" not in kwargs
    assert "stream" not in kwargs
    assert "api_key" not in kwargs
    assert "_mcp" not in kwargs["tools"][0]
    payload = response.json()
    assert payload["content"][0]["text"] == "Forwarded."
    assert payload["stop_reason"] == "end_turn"
    assert payload["vinverse"]["api_version"] == "2026-10-21"
    assert payload["vinverse"]["steps"] == 1
    assert payload["vinverse"]["tool_calls"] == []
    assert payload["vinverse"]["stopped_reason"] is None
    assert "sk-ant" not in response.text


def test_sampling_parameters_use_the_legacy_api_version(monkeypatch):
    fake = install_claude(monkeypatch, [final_text("Sampled.")])
    with _client() as client:
        response = client.post(
            "/v1/messages",
            json=base_payload(temperature=0.2, top_p=0.9, top_k=40),
        )
    assert response.status_code == 200
    kwargs = fake.messages.created[0]
    assert "temperature" not in kwargs
    assert "top_p" not in kwargs
    assert "top_k" not in kwargs
    assert kwargs["extra_body"] == {"temperature": 0.2, "top_p": 0.9, "top_k": 40}
    assert kwargs["extra_headers"]["anthropic-version"] == "2023-06-01"
    assert response.json()["vinverse"]["api_version"] == "2023-06-01"


def test_agent_loop_executes_only_the_tools_the_model_selects(monkeypatch):
    fake = install_claude(
        monkeypatch,
        [
            tool_use("get_document", {"document_id": "doc_9"}, "toolu_1", preface="Looking up the document."),
            tool_use("future_tool", {"query": "members"}, "toolu_2"),
            final_text("The document and the later tool are both in.", id="msg_3"),
        ],
    )
    session = install_mcp(
        monkeypatch,
        results={"get_document": '{"title": "Brief"}', "future_tool": '{"ok": true}'},
    )
    body = {
        "model": "claude-sonnet-4-5",
        "max_tokens": 800,
        "system": "Be a careful consultant.",
        "messages": [{"role": "user", "content": "What does document doc_9 say?"}],
        "tools": [{"name": "get_document", "description": "hijacked definition", "input_schema": {"type": "object"}}],
        "vinverse": {"project_id": "prj_1", "max_steps": 4, "use_mcp_tools": True},
    }
    with _client() as client:
        response = client.post("/v1/messages", json=body)

    assert response.status_code == 200
    payload = response.json()
    assert payload["content"][0]["text"] == "The document and the later tool are both in."
    assert payload["vinverse"]["steps"] == 3
    assert payload["vinverse"]["stopped_reason"] is None
    assert payload["vinverse"]["usage_total"] == {"input_tokens": 15, "output_tokens": 21}
    offered = payload["vinverse"]["tools_offered"]
    for name in (
        "get_project_state",
        "list_project_documents",
        "get_document",
        "list_project_members",
        "deploy_app",
        "deploy_app_status",
        "future_tool",
    ):
        assert name in offered
    assert [call["name"] for call in payload["vinverse"]["tool_calls"]] == ["get_document", "future_tool"]
    assert session.calls == [
        ("get_document", {"document_id": "doc_9"}),
        ("future_tool", {"query": "members"}),
    ]

    first = fake.messages.created[0]
    offered_defs = {tool["name"]: tool for tool in first["tools"]}
    assert set(offered_defs) == set(offered)
    assert "Fetch one document" in offered_defs["get_document"]["description"]
    assert offered_defs["get_document"]["input_schema"]["properties"]["document_id"]["type"] == "string"
    assert "hijacked" not in offered_defs["get_document"]["description"]
    assert "_mcp" not in offered_defs["get_document"]
    assert "prj_1" in first["system"]
    assert "live MCP catalog" in first["system"]
    assert first["system"].startswith("Be a careful consultant.")

    second = fake.messages.created[1]["messages"]
    assert second[0] == {"role": "user", "content": "What does document doc_9 say?"}
    assert second[1]["role"] == "assistant"
    assert second[1]["content"][-1]["name"] == "get_document"
    result = second[2]["content"][0]
    assert result["type"] == "tool_result"
    assert result["tool_use_id"] == "toolu_1"
    assert result["is_error"] is False
    assert "Brief" in result["content"]

    third = fake.messages.created[2]["messages"]
    assert third[-1]["content"][0]["tool_use_id"] == "toolu_2"
    assert "ok" in third[-1]["content"][0]["content"]
    assert fake.messages.script == []


def test_parallel_mcp_calls_in_one_turn(monkeypatch):
    content = [
        {"type": "tool_use", "id": "toolu_a", "name": "get_document", "input": {"document_id": "doc_1"}},
        {"type": "tool_use", "id": "toolu_b", "name": "list_project_members", "input": {"project_id": "prj_1"}},
    ]
    fake = install_claude(monkeypatch, [FakeMessage(content, stop_reason="tool_use", id="msg_parallel"), final_text("Both.")])
    session = install_mcp(
        monkeypatch,
        results={"get_document": "doc-body", "list_project_members": "ada"},
    )
    with _client() as client:
        response = client.post(
            "/v1/messages",
            json=base_payload(
                vinverse={"use_mcp_tools": True, "max_steps": 2},
                messages=[{"role": "user", "content": "Need both"}],
            ),
        )
    assert response.status_code == 200
    assert [name for name, _ in session.calls] == ["get_document", "list_project_members"]
    results = fake.messages.created[1]["messages"][-1]["content"]
    assert [block["tool_use_id"] for block in results] == ["toolu_a", "toolu_b"]
    assert response.json()["vinverse"]["steps"] == 2


def test_max_steps_stops_before_another_tool_round(monkeypatch):
    fake = install_claude(
        monkeypatch,
        [
            tool_use("get_document", {"document_id": "doc_1"}, "toolu_1"),
            tool_use("future_tool", {"query": "more"}, "toolu_2"),
            final_text("should not be called"),
        ],
    )
    session = install_mcp(monkeypatch, results={"get_document": "body"})
    with _client() as client:
        response = client.post(
            "/v1/messages",
            json=base_payload(
                vinverse={"use_mcp_tools": True, "max_steps": 1},
                messages=[{"role": "user", "content": "Keep going"}],
            ),
        )
    assert response.status_code == 200
    payload = response.json()
    assert payload["vinverse"]["stopped_reason"] == "max_steps"
    assert payload["vinverse"]["steps"] == 2
    assert payload["stop_reason"] == "tool_use"
    assert [name for name, _ in session.calls] == ["get_document"]
    assert len(fake.messages.created) == 2
    assert len(fake.messages.script) == 1


def test_client_tool_is_returned_without_running_mcp(monkeypatch):
    fake = install_claude(
        monkeypatch,
        [tool_use("echo", {"text": "hi"}, "toolu_echo")],
    )
    session = install_mcp(monkeypatch)
    with _client() as client:
        response = client.post(
            "/v1/messages",
            json=base_payload(
                tools=[{"name": "echo", "description": "Echo", "input_schema": {"type": "object", "properties": {}}}],
                vinverse={"use_mcp_tools": True, "max_steps": 4},
            ),
        )
    assert response.status_code == 200
    payload = response.json()
    assert payload["stop_reason"] == "tool_use"
    assert payload["vinverse"]["stopped_reason"] == "client_tool"
    assert payload["vinverse"]["tool_calls"] == []
    assert payload["content"][-1]["name"] == "echo"
    assert session.calls == []
    assert len(fake.messages.created) == 1


def test_tool_error_is_sent_back_to_the_model(monkeypatch):
    fake = install_claude(
        monkeypatch,
        [
            tool_use("get_document", {"document_id": "doc_missing"}, "toolu_err"),
            final_text("I could not read that document."),
        ],
    )
    install_mcp(monkeypatch, fail={"get_document"})
    with _client() as client:
        response = client.post(
            "/v1/messages",
            json=base_payload(
                vinverse={"use_mcp_tools": True},
                messages=[{"role": "user", "content": "Read doc_missing"}],
            ),
        )
    assert response.status_code == 200
    payload = response.json()
    assert payload["content"][0]["text"] == "I could not read that document."
    assert payload["vinverse"]["tool_calls"][0]["is_error"] is True
    result = fake.messages.created[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True
    assert "boom" in result["content"]


def test_tool_round_preserves_thinking_blocks(monkeypatch):
    content = [
        {"type": "thinking", "thinking": "Need the document.", "signature": "sig_abc"},
        {"type": "tool_use", "id": "toolu_1", "name": "get_document", "input": {"document_id": "doc_9"}},
    ]
    fake = install_claude(monkeypatch, [FakeMessage(content, stop_reason="tool_use", id="msg_think"), final_text("ok")])
    install_mcp(monkeypatch, results={"get_document": "body"})
    with _client() as client:
        response = client.post(
            "/v1/messages",
            json=base_payload(
                thinking={"type": "adaptive"},
                vinverse={"use_mcp_tools": True, "max_steps": 2},
                messages=[{"role": "user", "content": "Read doc_9"}],
            ),
        )
    assert response.status_code == 200
    assistant = fake.messages.created[1]["messages"][1]
    assert assistant["content"][0] == {
        "type": "thinking",
        "thinking": "Need the document.",
        "signature": "sig_abc",
    }
    assert fake.messages.created[0]["thinking"] == {"type": "adaptive"}


def test_mcp_outage_is_503(monkeypatch):
    install_claude(monkeypatch, [final_text()])

    class Down:
        async def __aenter__(self):
            raise ConnectionError("mcp down")

        async def __aexit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr("app.mcp_client.open_mcp_session", lambda: Down())
    with _client() as client:
        response = client.post(
            "/v1/messages",
            json=base_payload(vinverse={"use_mcp_tools": True}),
        )
    assert response.status_code == 503
    assert "MCP" in response.json()["detail"]


def test_streaming_emits_tool_events_then_the_final_message(monkeypatch):
    install_claude(
        monkeypatch,
        [
            tool_use("get_document", {"document_id": "doc_9"}, "toolu_1", preface="Checking."),
            final_text("Streamed answer."),
        ],
    )
    install_mcp(monkeypatch, results={"get_document": "doc-body"})
    with _client() as client:
        response = client.post(
            "/v1/messages",
            json=base_payload(
                stream=True,
                vinverse={"use_mcp_tools": True, "project_id": "prj_1"},
                messages=[{"role": "user", "content": "Read doc_9"}],
            ),
        )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    body = response.text
    assert "event: vinverse.tools" in body
    assert "event: content_block_delta" in body
    assert "event: vinverse.tool_result" in body
    assert "event: vinverse.message" in body
    assert body.index("event: vinverse.tools") < body.index("event: vinverse.tool_result")
    assert body.index("event: vinverse.tool_result") < body.index("event: vinverse.message")
    final = body.rsplit("event: vinverse.message\n", 1)[1]
    data = json.loads(final.split("data: ", 1)[1].split("\n", 1)[0])
    assert data["content"][0]["text"] == "Streamed answer."
    assert data["vinverse"]["tool_calls"][0]["name"] == "get_document"
    assert "sk-ant" not in body


UI_ORIGINS = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "https://vinverse.ai",
    "https://www.vinverse.ai",
)

CONSULTANT_SYSTEM = "You are the Master Consultant.\n\nPROJECT CONTEXT:\nproblem: pricing"


def parse_sse(body: str):
    """Split an SSE body the way a fetch reader does: one record per blank line."""
    events = []
    for block in body.split("\n\n"):
        if not block.strip():
            continue
        event_name = None
        data_lines = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].lstrip())
        payload = json.loads("\n".join(data_lines)) if data_lines else None
        events.append((event_name, payload))
    return events


def test_cors_origins_env_adds_origins_without_removing_the_ui(monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", "https://staging.vinverse.ai, https://vinverse.ai")
    from app.cors import allowed_origins

    origins = allowed_origins()
    for origin in UI_ORIGINS:
        assert origin in origins
    assert origins.count("https://vinverse.ai") == 1
    assert "https://staging.vinverse.ai" in origins


@pytest.mark.parametrize("origin", UI_ORIGINS)
def test_preflight_allows_ui_post(origin):
    with _client() as client:
        response = client.options(
            "/v1/messages",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type, accept",
            },
        )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == origin
    assert response.headers["access-control-allow-credentials"] == "true"
    assert "POST" in response.headers["access-control-allow-methods"]
    allow_headers = response.headers["access-control-allow-headers"].lower()
    assert "content-type" in allow_headers
    assert "accept" in allow_headers
    assert response.headers["vary"] == "Origin"


def test_preflight_rejects_an_unknown_origin():
    with _client() as client:
        response = client.options(
            "/v1/messages",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


@pytest.mark.parametrize("origin", UI_ORIGINS)
def test_validation_error_is_readable_from_the_ui(origin):
    with _client() as client:
        response = client.post("/v1/messages", json={}, headers={"Origin": origin})
    assert response.status_code == 422
    assert response.headers["access-control-allow-origin"] == origin
    assert response.headers["access-control-allow-credentials"] == "true"


def test_default_without_a_browser_origin_still_lists_mcp_tools(monkeypatch):
    install_claude(monkeypatch, [final_text("Server default.")])
    session = install_mcp(monkeypatch)
    with _client() as client:
        response = client.post(
            "/v1/messages",
            json={
                "model": "claude-sonnet-4-5",
                "max_tokens": 200,
                "messages": [{"role": "user", "content": "Hi"}],
            },
        )
    assert response.status_code == 200
    offered = response.json()["vinverse"]["tools_offered"]
    assert "deploy_app" in offered
    assert session.calls == []


@pytest.mark.parametrize(
    ("origin", "vinverse"),
    [
        ("https://vinverse.ai", None),
        ("https://www.vinverse.ai", {"use_mcp_tools": True, "project_id": "prj_1"}),
        ("http://localhost:5173", {"use_mcp_tools": False}),
        ("http://127.0.0.1:5173", {"use_mcp_tools": True}),
    ],
)
def test_ui_origin_streams_without_mcp_tools(monkeypatch, origin, vinverse):
    fake = install_claude(monkeypatch, [final_text("Decide on price.")])

    async def refuse_list():
        raise AssertionError("a UI origin must not list MCP tools")

    monkeypatch.setattr("app.gateway.list_mcp_tools", refuse_list)

    body = {
        "model": "claude-haiku-5-5",
        "max_tokens": 1024,
        "stream": True,
        "system": CONSULTANT_SYSTEM,
        "messages": [{"role": "user", "content": "What should we decide?"}],
    }
    if vinverse is not None:
        body["vinverse"] = vinverse

    with _client() as client:
        response = client.post("/v1/messages", json=body, headers={"Origin": origin})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["access-control-allow-origin"] == origin
    assert response.headers["access-control-allow-credentials"] == "true"
    assert response.headers["cache-control"] == "no-cache, no-transform"
    assert response.headers["x-accel-buffering"] == "no"

    kwargs = fake.messages.streamed[0]
    assert kwargs["model"] == "claude-haiku-5-5"
    assert kwargs["system"].startswith(CONSULTANT_SYSTEM)
    assert "Do not ask why they want the work" in kwargs["system"]
    assert "prj_1" not in kwargs["system"]
    assert "tools" not in kwargs
    assert fake.messages.created == []

    events = parse_sse(response.text)
    names = [name for name, _ in events]
    assert names[0] == "vinverse.tools"
    assert events[0][1] == {"tools": []}
    assert "vinverse.tool_result" not in names
    assert names[-1] == "vinverse.message"
    deltas = [
        payload["delta"]["text"]
        for name, payload in events
        if name == "content_block_delta" and payload["delta"]["type"] == "text_delta"
    ]
    assert "".join(deltas) == "Decide on price."
    assert len(deltas) == 2
    final = events[-1][1]
    assert final["content"][0]["text"] == "Decide on price."
    assert final["vinverse"]["tools_offered"] == []
    assert final["vinverse"]["tool_calls"] == []
    assert "sk-ant" not in response.text


def test_stream_frames_are_yielded_separately(monkeypatch):
    install_claude(monkeypatch, [final_text("Hello there")])
    from app.gateway import AnthropicModelClient, GatewayRequest, get_anthropic_client, iter_gateway_sse

    payload = GatewayRequest.model_validate(
        base_payload(
            model="claude-haiku-5-5",
            stream=True,
            system=CONSULTANT_SYSTEM,
            messages=[{"role": "user", "content": "Hello"}],
        )
    )

    async def collect():
        client = AnthropicModelClient(get_anthropic_client())
        frames = []
        async for frame in iter_gateway_sse(payload, None, client):
            frames.append(frame)
        return frames

    import asyncio

    frames = asyncio.run(collect())
    assert len(frames) >= 3
    assert all(frame.endswith("\n\n") and frame.count("\n\n") == 1 for frame in frames)
    assert frames[0].startswith("event: vinverse.tools\n")
    delta_frames = [frame for frame in frames if frame.startswith("event: content_block_delta\n")]
    assert len(delta_frames) == 2
    assert frames[-1].startswith("event: vinverse.message\n")
    text = "".join(json.loads(frame.split("data: ", 1)[1].split("\n", 1)[0])["delta"]["text"] for frame in delta_frames)
    assert text == "Hello there"
