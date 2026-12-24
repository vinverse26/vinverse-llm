"""Consultant triage, options, usage, and held bidder outreach.

No test calls Claude, Gmail, or a search endpoint.
"""

from __future__ import annotations

import base64
import json

import pytest
from fastapi.testclient import TestClient

from app.consultant.behavior import BEHAVIOR_RULES
from app.consultant.plan import Facts, plan_turn
from app.consultant.usage import estimate_cost_usd
from app.main import app
from app.outreach.mail import SEND_SCOPE, build_drafts
from app.outreach.search import Provider, SearchResult
from app.outreach.web_search import NO_KEY, WEB_SEARCH_TOOL_TYPE, providers_from_message

GUTTER = "i would like to install gutters on the entire roof"


def test_gutter_conversation_stays_short_and_does_not_ask_why():
    first = plan_turn(GUTTER, [], Facts())
    assert first is not None
    assert "driving" not in first.reply.lower()
    assert "yourself" in first.reply.lower()
    assert "hire" in first.reply.lower()
    assert "Asking" in first.reply
    assert [option.id for option in first.options] == ["diy", "hire"]
    assert len(first.reply) < 180

    second = plan_turn("no gutters, new gutter", [GUTTER], Facts())
    assert second is not None
    assert second.next_step == "ask_delivery"
    assert "driving" not in second.reply.lower()
    assert "measur" not in second.reply.lower()
    assert [option.id for option in second.options] == ["diy", "hire"]

    third = plan_turn("hire someone", [GUTTER, "no gutters, new gutter"], Facts())
    assert third is not None
    assert third.next_step == "ask_address"
    assert "address" in third.reply.lower()
    assert "street view" in third.reply.lower()
    assert "driving" not in third.reply.lower()
    assert third.options == []


def test_partial_work_asks_for_pictures_after_the_hire_choice():
    turn = plan_turn(
        "hire someone",
        ["replace only part of the gutters on one side"],
        Facts(),
    )
    assert turn is not None
    assert turn.next_step == "ask_pictures"
    assert "picture" in turn.reply.lower()
    assert "address" not in turn.reply.lower()


def test_known_delivery_is_not_asked_again():
    turn = plan_turn(GUTTER, [], Facts(delivery="hire", address="100 Main Street"))
    assert turn is not None
    assert turn.next_step == "search_bidders"
    assert "yourself" not in turn.reply.lower()


def test_detail_request_goes_to_the_model():
    assert plan_turn("explain in detail what to ask a contractor", [GUTTER, "hire someone"], Facts()) is None


def test_behavior_rules_forbid_the_long_gutter_reply():
    assert "what is driving" in BEHAVIOR_RULES
    assert "Street View" in BEHAVIOR_RULES
    assert "checklist" in BEHAVIOR_RULES.lower()


def test_cost_is_null_without_a_price_table(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_MODEL_PRICES", raising=False)
    assert estimate_cost_usd("claude-haiku-5-5", 1000, 1000) is None


def test_cost_uses_only_the_configured_price(monkeypatch):
    monkeypatch.setenv(
        "ANTHROPIC_MODEL_PRICES",
        json.dumps({"claude-haiku-5-5": {"input_per_million": 1, "output_per_million": 5}}),
    )
    assert estimate_cost_usd("claude-haiku-5-5", 1_000_000, 1_000_000) == 6
    assert estimate_cost_usd("claude-sonnet-4-5", 1_000_000, 1_000_000) is None


def test_chat_triage_does_not_call_claude_and_returns_options(monkeypatch):
    called = False

    async def fail_create(**kwargs):
        nonlocal called
        called = True
        raise AssertionError("triage must not call Claude")

    class Messages:
        def stream(self, **kwargs):
            raise AssertionError("triage must not stream Claude")

        async def create(self, **kwargs):
            return await fail_create(**kwargs)

    class Client:
        messages = Messages()

    monkeypatch.setattr("app.gateway.get_anthropic_client", lambda: Client())

    with TestClient(app) as client:
        response = client.post(
            "/v1/messages",
            headers={"Origin": "http://localhost:5173"},
            json={
                "model": "claude-haiku-5-5",
                "max_tokens": 200,
                "messages": [{"role": "user", "content": GUTTER}],
                "vinverse": {"use_mcp_tools": False, "project_id": "VV-1042"},
            },
        )
    assert response.status_code == 200
    body = response.json()
    assert called is False
    assert "driving" not in body["content"][0]["text"].lower()
    assert [item["id"] for item in body["vinverse"]["options"]] == ["diy", "hire"]
    assert body["vinverse"]["usage"]["source"] == "triage"
    assert body["vinverse"]["usage"]["input_tokens"] == 0
    assert body["vinverse"]["usage"]["cost_usd"] is None
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_stream_triage_emits_reply_options_and_usage(monkeypatch):
    monkeypatch.setattr("app.gateway.get_anthropic_client", lambda: object())
    with TestClient(app) as client:
        response = client.post(
            "/v1/messages",
            headers={"Origin": "https://vinverse.ai"},
            json={
                "model": "claude-haiku-5-5",
                "max_tokens": 200,
                "stream": True,
                "messages": [{"role": "user", "content": GUTTER}],
                "vinverse": {"project_id": "VV-1042"},
            },
        )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = []
    for block in response.text.split("\n\n"):
        if not block.strip():
            continue
        name = None
        data = None
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data = json.loads(line.split(":", 1)[1])
        events.append((name, data))
    names = [name for name, _ in events]
    assert names[0] == "vinverse.tools"
    assert "vinverse.options" in names
    assert "vinverse.usage" in names
    assert names[-1] == "vinverse.message"
    text = "".join(
        payload["delta"]["text"]
        for name, payload in events
        if name == "content_block_delta" and payload.get("delta", {}).get("type") == "text_delta"
    )
    assert "hire" in text.lower()
    assert "{" not in text
    final = events[-1][1]
    assert final["vinverse"]["options"][1]["id"] == "hire"
    assert final["vinverse"]["usage"]["output_tokens"] == 0


def test_search_without_a_key_is_reported_and_not_contacted(monkeypatch):
    monkeypatch.delenv("PROVIDER_SEARCH_URL", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with TestClient(app) as client:
        client.app.state.provider_search = None
        response = client.post(
            "/v1/projects/VV-1042/bidders/search",
            json={"service": "gutter installation", "address": "100 Main Street"},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is False
    assert "ANTHROPIC_API_KEY" in body["reason"]
    assert body["providers"] == []
    assert NO_KEY in body["reason"]


def test_outreach_holds_drafts_and_never_sends(monkeypatch, tmp_path):
    monkeypatch.setenv("OUTREACH_STORE_PATH", str(tmp_path / "outreach.json"))
    monkeypatch.setenv("GOOGLE_PROJECTS_MAIL_SEND", "true")

    class FakeSearch:
        def search(self, *, service, address, limit):
            return SearchResult(
                available=True,
                reason=None,
                providers=[
                    Provider(name=f"Co {index}", url=f"https://example.com/{index}")
                    for index in range(1, 8)
                ],
            )

    picture = base64.b64encode(b"fake-jpeg").decode()
    with TestClient(app) as client:
        client.app.state.outreach = None
        client.app.state.provider_search = FakeSearch()
        saved = client.post(
            "/v1/projects/VV-1042/bidders/search",
            json={"service": "gutter installation", "address": "100 Main Street", "limit": 10},
        )
        assert saved.status_code == 200
        assert len(saved.json()["providers"]) == 7
        held = client.post(
            "/v1/projects/[VV-1042]/bidders/outreach",
            json={
                "count": "5",
                "service": "gutter installation",
                "address": "100 Main Street",
                "details": "New gutters for the entire roof.",
                "pictures": [
                    {"filename": "front.jpg", "media_type": "image/jpeg", "content_base64": picture}
                ],
            },
        )
    assert held.status_code == 200
    body = held.json()
    assert body["status"] == "held"
    assert body["sent"] == 0
    assert SEND_SCOPE in body["reason"]
    assert len(body["drafts"]) == 5
    draft = body["drafts"][0]
    assert draft["subject"].startswith("[VV-1042]")
    assert "Project id: VV-1042" in draft["body"]
    assert "content_base64" not in json.dumps(draft)
    assert draft["attachments"][0]["filename"] == "front.jpg"
    assert "gmail" not in json.dumps(body).lower() or "gmail.send" in body["reason"]


def test_web_search_keeps_only_links_from_the_results():
    message = {
        "content": [
            {
                "type": "web_search_tool_result",
                "tool_use_id": "toolu_search",
                "content": [
                    {
                        "type": "web_search_result",
                        "title": "Ada Gutters",
                        "url": "https://ada.example/gutters",
                        "page_age": None,
                        "encrypted_content": "hidden",
                    },
                    {
                        "type": "web_search_result",
                        "title": "Best gutters near you",
                        "url": "https://www.google.com/search?q=gutters",
                        "page_age": None,
                        "encrypted_content": "hidden",
                    },
                ],
            },
            {
                "type": "text",
                "text": json.dumps(
                    {
                        "providers": [
                            {
                                "name": "Ada Gutters",
                                "url": "https://ada.example/gutters",
                                "phone": "(512) 555-0100",
                                "email": "quotes@ada.example",
                                "area": "Austin",
                                "summary": "Installs gutters in Austin.",
                            },
                            {
                                "name": "Invented Co",
                                "url": "https://invented.example",
                                "phone": "(512) 555-0199",
                                "email": "hi@invented.example",
                                "area": "Austin",
                                "summary": "Not in the results.",
                            },
                        ]
                    }
                ),
            },
        ]
    }
    providers = providers_from_message(message, limit=5)
    assert len(providers) == 1
    assert providers[0].name == "Ada Gutters"
    assert providers[0].url == "https://ada.example/gutters"
    assert providers[0].email == "quotes@ada.example"
    assert providers[0].phone == "(512) 555-0100"
    assert all(item.url != "https://invented.example" for item in providers)


def test_web_search_request_uses_haiku_and_the_search_tool():
    calls = []

    class Messages:
        def create(self, **kwargs):
            calls.append(kwargs)
            return {
                "stop_reason": "end_turn",
                "content": [
                    {
                        "type": "web_search_tool_result",
                        "tool_use_id": "toolu_1",
                        "content": [
                            {
                                "type": "web_search_result",
                                "title": "Bea Roofing",
                                "url": "https://bea.example",
                                "encrypted_content": "x",
                            }
                        ],
                    },
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "providers": [
                                    {
                                        "name": "Bea Roofing",
                                        "url": "https://bea.example/",
                                        "phone": None,
                                        "email": "not-an-email",
                                        "area": "Austin",
                                        "summary": "Roofs in Austin.",
                                    }
                                ]
                            }
                        ),
                    },
                ],
            }

    class Client:
        messages = Messages()

    from app.outreach.web_search import claude_web_search

    result = claude_web_search(service="roof work", address="100 Main Street", limit=3, client=Client())
    assert calls[0]["model"] == "claude-haiku-5-5"
    assert calls[0]["tools"] == [{"type": WEB_SEARCH_TOOL_TYPE, "name": "web_search", "max_uses": 5}]
    assert result.available is True
    assert result.providers[0].name == "Bea Roofing"
    assert result.providers[0].email is None
    assert result.providers[0].url == "https://bea.example"


def test_provider_search_url_overrides_web_search(monkeypatch):
    monkeypatch.setenv("PROVIDER_SEARCH_URL", "https://search.example/providers")

    def fake_get(url, params, timeout):
        assert url == "https://search.example/providers"
        assert params["service"] == "gutter installation"

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"providers": [{"name": "Ada Gutters", "url": "https://ada.example", "email": "a@ada.example"}]}

        return Response()

    monkeypatch.setattr("app.outreach.search.httpx.get", fake_get)
    from app.outreach.search import ConfiguredProviderSearch

    result = ConfiguredProviderSearch().search(service="gutter installation", address="100 Main Street", limit=5)
    assert result.available is True
    assert result.providers[0].email == "a@ada.example"


def test_draft_subject_and_body_both_carry_the_project_id():
    drafts = build_drafts(
        project_id="VV-9",
        service="gutter installation",
        address="100 Main Street",
        details="Entire roof.",
        providers=[{"name": "Ada Gutters", "url": "https://ada.example"}],
        pictures=[],
    )
    assert drafts[0]["status"] == "held"
    assert "[VV-9]" in drafts[0]["subject"]
    assert "Project id: VV-9" in drafts[0]["body"]


@pytest.mark.parametrize("count", ["all", "5", "10"])
def test_outreach_rejects_a_missing_list(count):
    with TestClient(app) as client:
        response = client.post(
            "/v1/projects/VV-7/bidders/outreach",
            json={"count": count, "service": "roof work", "details": ""},
        )
    assert response.status_code == 404
