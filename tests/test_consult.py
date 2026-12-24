"""POST /consult stays a single Claude call with the existing response shape."""
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.main import app
from app.model_router import call_model
from app.prompts import SYSTEM_PROMPT


def test_health():
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_consult_without_project_does_not_fetch_context(monkeypatch):
    captured = {}

    async def fake_call(system_prompt, messages):
        captured["system"] = system_prompt
        captured["messages"] = messages
        return json.dumps({"reply": "hello", "proposed_state_changes": None})

    async def fake_fetch(project_id):
        raise AssertionError("fetch_project_context should not run without project_id")

    monkeypatch.setattr("app.main.call_model", fake_call)
    monkeypatch.setattr("app.main.fetch_project_context", fake_fetch)

    with TestClient(app) as client:
        response = client.post(
            "/consult",
            json={
                "message": "What next?",
                "history": [
                    {"role": "user", "content": "earlier"},
                    {"role": "assistant", "content": "ack"},
                ],
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["reply"] == "hello"
    assert body["proposed_state_changes"] is None
    assert body["options"] == []
    assert captured["system"] == SYSTEM_PROMPT
    assert captured["messages"][0] == {"role": "user", "content": "earlier"}
    assert captured["messages"][1] == {"role": "assistant", "content": "ack"}
    assert captured["messages"][2]["content"].endswith("USER MESSAGE:\nWhat next?")
    assert "CURRENT PROJECT STATE" not in captured["messages"][2]["content"]


def test_consult_with_project_keeps_response_shape(monkeypatch):
    captured = {}

    async def fake_fetch(project_id):
        assert project_id == "prj_1"
        return {"state": {"problem": "pricing"}, "documents": [{"id": "doc_1"}]}

    async def fake_call(system_prompt, messages):
        captured["messages"] = messages
        return '```json\n{"reply": "noted", "proposed_state_changes": {"problem": "pricing"}}\n```'

    monkeypatch.setattr("app.main.fetch_project_context", fake_fetch)
    monkeypatch.setattr("app.main.call_model", fake_call)

    with TestClient(app) as client:
        response = client.post("/consult", json={"project_id": "prj_1", "message": "Update it"})

    assert response.status_code == 200
    body = response.json()
    assert body["reply"] == "noted"
    assert body["proposed_state_changes"] == {"problem": "pricing"}
    user_text = captured["messages"][-1]["content"]
    assert "CURRENT PROJECT STATE" in user_text
    assert "pricing" in user_text
    assert "doc_1" in user_text
    assert user_text.endswith("USER MESSAGE:\nUpdate it")


def test_consult_plain_text_when_model_does_not_return_json(monkeypatch):
    async def fake_call(system_prompt, messages):
        return "just text"

    monkeypatch.setattr("app.main.call_model", fake_call)

    with TestClient(app) as client:
        response = client.post("/consult", json={"message": "Hi"})

    assert response.status_code == 200
    body = response.json()
    assert body["reply"] == "just text"
    assert body["proposed_state_changes"] is None
    assert body["options"] == []


def test_consult_response_shape_is_unchanged_for_a_browser_origin(monkeypatch):
    async def fake_call(system_prompt, messages):
        return json.dumps({"reply": "hello", "proposed_state_changes": None})

    monkeypatch.setattr("app.main.call_model", fake_call)

    with TestClient(app) as client:
        response = client.post(
            "/consult",
            json={"message": "Hi"},
            headers={"Origin": "https://vinverse.ai"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["reply"] == "hello"
    assert body["proposed_state_changes"] is None
    assert response.headers["access-control-allow-origin"] == "https://vinverse.ai"


def test_consult_requires_message():
    with TestClient(app) as client:
        response = client.post("/consult", json={"project_id": "prj_1"})
    assert response.status_code == 422


def test_call_model_is_one_shot_with_fixed_budget(monkeypatch):
    captured = {}

    class FakeMessages:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="answer")])

    class FakeClient:
        messages = FakeMessages()

    monkeypatch.setattr("app.model_router.MODEL_PROVIDER", "anthropic")
    monkeypatch.setattr("app.model_router.get_anthropic_client", lambda: FakeClient())

    import asyncio

    text = asyncio.run(call_model("system text", [{"role": "user", "content": "Hi"}]))

    assert text == "answer"
    assert captured["max_tokens"] == 1500
    assert captured["system"] == "system text"
    assert captured["messages"] == [{"role": "user", "content": "Hi"}]
    assert "tools" not in captured
    assert "thinking" not in captured
    assert "temperature" not in captured
    assert "stream" not in captured
