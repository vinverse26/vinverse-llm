"""Projects mailbox attribution, duplicate skipping, and the HTTP API.

Gmail is represented by fixture payloads and a fake client. Nothing here
calls the real mailbox or Google's token endpoint.
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.mail.attribution import attribute
from app.mail.config import GMAIL_READONLY_SCOPE, load_settings
from app.mail.gmail import GoogleGmailClient
from app.mail.ingest import ingest
from app.mail.models import FetchResult, IncomingMail
from app.mail.parsing import parse_gmail_message
from app.mail.service import MailService
from app.mail.store import JsonEmailStore
from app.main import app

FIXTURE = Path("tests/fixtures/gmail/multipart_vv_1042.json")
UI_ORIGIN = "http://localhost:5173"


def mail(**overrides) -> IncomingMail:
    values = {
        "id": "m1",
        "thread_id": "t1",
        "from_address": "Ada <ada@example.com>",
        "to": "projects@vinverse.ai",
        "subject": "Hello",
        "date": "2026-01-01T00:00:00Z",
        "body": "",
    }
    values.update(overrides)
    return IncomingMail(**values)


def settings(tmp_path: Path, **overrides):
    from app.mail.config import MailSettings

    values = {
        "enabled": True,
        "user": "projects@vinverse.ai",
        "poll_seconds": 3600,
        "poll": False,
        "lookback_days": 7,
        "store_path": tmp_path / "mail.json",
        "reason": None,
        "credentials": None,
    }
    values.update(overrides)
    return MailSettings(**values)


class FakeGmail:
    def __init__(self, results):
        self._results = list(results)
        self.calls = []
        self.closed = False

    def fetch(self, history_id, lookback_days):
        self.calls.append((history_id, lookback_days))
        if self._results:
            return self._results.pop(0)
        return FetchResult(messages=[], history_id=history_id)

    def close(self):
        self.closed = True


class FakeCreds:
    valid = True
    token = "test-token"

    def refresh(self, request):
        raise AssertionError("a valid test token must not be refreshed")


def _service_account_info() -> dict:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return {
        "type": "service_account",
        "project_id": "example",
        "private_key_id": "test",
        "private_key": pem,
        "client_email": "mail-reader@example.iam.gserviceaccount.com",
        "client_id": "123",
        "token_uri": "https://oauth2.googleapis.com/token",
    }


@pytest.mark.parametrize(
    ("subject", "body", "thread_project", "expected"),
    [
        ("[VV-1042] hi", "see VV-7", None, ("VV-1042", "subject")),
        ("Re: [vv-1042]", "VV-7", "VV-1", ("VV-1042", "subject")),
        ("Hello", "please see [VV-1042] today", None, ("VV-1042", "body")),
        ("Hello", "no id here", "VV-1042", ("VV-1042", "thread")),
        ("Hello", "no id here", None, (None, None)),
        ("vv-9 and VV-8", "VV-1", None, ("VV-9", "subject")),
        ("AVV-1042", "VV-5", None, ("VV-5", "body")),
        ("Project VV-1042.", "", None, ("VV-1042", "subject")),
    ],
)
def test_attribution_order(subject, body, thread_project, expected):
    assert attribute(subject, body, thread_project) == expected


def test_fixture_prefers_plain_text_over_html_only_ids():
    payload = json.loads(FIXTURE.read_text())
    parsed = parse_gmail_message(payload)
    assert parsed.id == "18f0aa11"
    assert parsed.thread_id == "18f0aa11"
    assert parsed.from_address == "Ada <ada@example.com>"
    assert parsed.to == "projects@vinverse.ai"
    assert parsed.subject == "[VV-1042] Site update"
    assert parsed.date == "2024-12-23T04:00:00Z"
    assert parsed.body == "The crane is on site.\nProject note is in the subject."
    assert "VV-9999" not in parsed.body
    assert attribute(parsed.subject, parsed.body, None) == ("VV-1042", "subject")


def test_html_only_body_is_text_and_can_carry_a_project_id():
    html = "<html><body><p>See [VV-15] please</p></body></html>"
    encoded = base64.urlsafe_b64encode(html.encode()).decode()
    parsed = parse_gmail_message(
        {
            "id": "h1",
            "threadId": "t-html",
            "internalDate": "1734926400000",
            "payload": {
                "mimeType": "text/html",
                "headers": [
                    {"name": "From", "value": "Bea <bea@example.com>"},
                    {"name": "To", "value": "projects@vinverse.ai"},
                    {"name": "Subject", "value": "Hello"},
                ],
                "body": {"data": encoded},
            },
        }
    )
    assert "<p>" not in parsed.body
    assert "VV-15" in parsed.body
    assert attribute(parsed.subject, parsed.body, None) == ("VV-15", "body")


def test_thread_attribution_follows_an_earlier_message_in_the_same_batch(tmp_path):
    store = JsonEmailStore(tmp_path / "mail.json")
    earlier = mail(
        id="a",
        thread_id="thread",
        date="2026-01-01T00:00:00Z",
        subject="[VV-1042] start",
        body="body says VV-9",
    )
    later = mail(
        id="b",
        thread_id="thread",
        date="2026-01-02T00:00:00Z",
        subject="Re: hello",
        body="no id here",
    )
    # Passed newest-first on purpose. Ingest sorts by date before attributing.
    stats = ingest([later, earlier], store)
    assert stats.added == 2
    assert stats.unmatched == 0
    assert store.get("a").attribution == "subject"
    assert store.get("a").project_id == "VV-1042"
    saved = store.get("b")
    assert saved.project_id == "VV-1042"
    assert saved.attribution == "thread"


def test_a_later_message_does_not_attribute_an_earlier_one(tmp_path):
    store = JsonEmailStore(tmp_path / "mail.json")
    ingest(
        [mail(id="later", thread_id="t", date="2026-02-01T00:00:00Z", subject="[VV-1042] later")],
        store,
    )
    stats = ingest(
        [mail(id="earlier", thread_id="t", date="2026-01-01T00:00:00Z", subject="Hello", body="no id")],
        store,
    )
    assert stats.unmatched == 1
    assert store.get("earlier").project_id is None
    assert store.get("later").project_id == "VV-1042"


def test_subject_on_a_later_message_beats_the_thread(tmp_path):
    store = JsonEmailStore(tmp_path / "mail.json")
    ingest(
        [
            mail(id="a", thread_id="thread", date="2026-01-01T00:00:00Z", subject="[VV-1042] start"),
            mail(id="b", thread_id="thread", date="2026-01-02T00:00:00Z", subject="[VV-7] other"),
        ],
        store,
    )
    assert store.get("b").project_id == "VV-7"
    assert store.get("b").attribution == "subject"


def test_duplicate_message_is_not_processed_twice(tmp_path):
    store = JsonEmailStore(tmp_path / "mail.json")
    first = mail(id="same", subject="[VV-1042] one", body="VV-9999")
    first_stats = ingest([first], store)
    assert first_stats.added == 1
    assert first_stats.skipped == 0

    second = mail(id="same", subject="VV-1 replaced", body="a different body")
    second_stats = ingest([second, first], store)
    assert second_stats.added == 0
    assert second_stats.skipped == 2

    saved = store.get("same")
    assert saved.subject == "[VV-1042] one"
    assert saved.body == "VV-9999"
    assert saved.project_id == "VV-1042"
    assert saved.attribution == "subject"
    assert store.counts() == (1, 0)

    reloaded = JsonEmailStore(tmp_path / "mail.json")
    assert reloaded.get("same").model_dump(by_alias=True)["from"] == "Ada <ada@example.com>"
    assert reloaded.get("same").project_id == "VV-1042"


def test_service_skips_a_duplicate_and_advances_history(tmp_path):
    store = JsonEmailStore(tmp_path / "mail.json")
    original = mail(id="m1", subject="[VV-1042] first", body="keep this body")
    changed = mail(id="m1", subject="VV-1 replaced", body="changed body")
    fake = FakeGmail(
        [
            FetchResult([original], "h1"),
            FetchResult([changed], "h2"),
        ]
    )
    service = MailService(settings(tmp_path), store, fake)
    first = service.sync_once()
    second = service.sync_once()
    assert first.added == 1
    assert first.skipped == 0
    assert second.added == 0
    assert second.skipped == 1
    assert fake.calls == [(None, 7), ("h1", 7)]
    assert store.get_history_id() == "h2"
    assert store.get("m1").subject == "[VV-1042] first"
    assert store.get("m1").body == "keep this body"


def test_unmatched_messages_and_manual_assign(tmp_path):
    store = JsonEmailStore(tmp_path / "mail.json")
    ingest(
        [
            mail(id="a", thread_id="t", date="2026-01-01T00:00:00Z", subject="Hello", body="no id"),
            mail(id="b", thread_id="t", date="2026-01-02T00:00:00Z", subject="Re: Hello", body="still none"),
            mail(id="c", thread_id="other", date="2026-01-03T00:00:00Z", subject="[VV-7] kept"),
            mail(id="d", thread_id="t", date="2026-01-04T00:00:00Z", subject="[VV-3] explicit"),
        ],
        store,
    )
    assert [item.id for item in store.list_unmatched()] == ["b", "a"]
    assigned = store.assign("a", "VV-1042")
    assert assigned.project_id == "VV-1042"
    assert assigned.attribution == "manual"
    assert store.get("b").project_id == "VV-1042"
    assert store.get("b").attribution == "thread"
    assert store.get("d").project_id == "VV-3"
    assert store.get("d").attribution == "subject"
    assert store.get("c").project_id == "VV-7"
    assert store.list_unmatched() == []
    with pytest.raises(KeyError):
        store.assign("missing", "VV-1042")


def test_corrupt_store_is_renamed_and_not_served(tmp_path):
    path = tmp_path / "mail.json"
    path.write_text("{not json")
    store = JsonEmailStore(path)
    assert store.counts() == (0, 0)
    assert not path.exists()
    assert (tmp_path / "mail.json.bad").read_text() == "{not json"


def test_reader_stays_disabled_when_no_key_is_set(monkeypatch):
    monkeypatch.setenv("GOOGLE_PROJECTS_MAIL_KEY_JSON", "")
    monkeypatch.setenv("GOOGLE_PROJECTS_MAIL_KEY_FILE", "  ")
    loaded = load_settings()
    assert loaded.enabled is False
    assert "GOOGLE_PROJECTS_MAIL_KEY_JSON" in loaded.reason


def test_invalid_key_json_does_not_echo_the_value(monkeypatch):
    secret = "BEGIN PRIVATE KEY super-secret-value"
    monkeypatch.setenv("GOOGLE_PROJECTS_MAIL_KEY_JSON", "{" + secret)
    monkeypatch.setenv("GOOGLE_PROJECTS_MAIL_KEY_FILE", "/no/such/key.json")
    loaded = load_settings()
    assert loaded.enabled is False
    assert loaded.reason == "GOOGLE_PROJECTS_MAIL_KEY_JSON is not valid JSON."
    assert secret not in (loaded.reason or "")


def test_missing_key_file_disables_the_reader(monkeypatch, tmp_path):
    monkeypatch.setenv("GOOGLE_PROJECTS_MAIL_KEY_JSON", "")
    monkeypatch.setenv("GOOGLE_PROJECTS_MAIL_KEY_FILE", str(tmp_path / "missing.json"))
    loaded = load_settings()
    assert loaded.enabled is False
    assert loaded.reason == "GOOGLE_PROJECTS_MAIL_KEY_FILE does not exist."


def test_malformed_key_disables_the_reader(monkeypatch):
    monkeypatch.setenv("GOOGLE_PROJECTS_MAIL_KEY_JSON", "{}")
    monkeypatch.setenv("GOOGLE_PROJECTS_MAIL_KEY_FILE", "")
    loaded = load_settings()
    assert loaded.enabled is False
    assert loaded.reason == "The service account key could not be loaded."


def test_valid_key_enables_readonly_impersonation(monkeypatch):
    info = _service_account_info()
    monkeypatch.setenv("GOOGLE_PROJECTS_MAIL_KEY_JSON", json.dumps(info))
    monkeypatch.setenv("GOOGLE_PROJECTS_MAIL_KEY_FILE", "")
    monkeypatch.setenv("GOOGLE_PROJECTS_MAIL_USER", "")
    loaded = load_settings()
    assert loaded.enabled is True
    assert loaded.reason is None
    assert loaded.user == "projects@vinverse.ai"
    assert loaded.credentials._subject == "projects@vinverse.ai"
    assert list(loaded.credentials.scopes) == [GMAIL_READONLY_SCOPE]
    assert GMAIL_READONLY_SCOPE == "https://www.googleapis.com/auth/gmail.readonly"


def test_key_file_enables_the_reader(monkeypatch, tmp_path):
    path = tmp_path / "reader.json"
    path.write_text(json.dumps(_service_account_info()))
    monkeypatch.setenv("GOOGLE_PROJECTS_MAIL_KEY_JSON", "")
    monkeypatch.setenv("GOOGLE_PROJECTS_MAIL_KEY_FILE", str(path))
    loaded = load_settings()
    assert loaded.enabled is True
    assert loaded.credentials._subject == "projects@vinverse.ai"


def test_gmail_client_only_gets_and_falls_back_when_history_expires():
    fixture = json.loads(FIXTURE.read_text())
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, dict(request.url.params)))
        assert request.headers["authorization"] == "Bearer test-token"
        path = request.url.path
        if path.endswith("/history"):
            return httpx.Response(404, json={"error": {"code": 404, "message": "not found"}})
        if path.endswith("/profile"):
            return httpx.Response(
                200,
                json={"emailAddress": "projects@vinverse.ai", "historyId": "77"},
            )
        if path.endswith("/messages") and not path.endswith("/messages/" + fixture["id"]):
            if request.url.params.get("pageToken") == "page-2":
                return httpx.Response(200, json={"messages": [{"id": fixture["id"]}]})
            return httpx.Response(
                200,
                json={"messages": [{"id": "gone"}], "nextPageToken": "page-2"},
            )
        if path.endswith("/messages/gone"):
            return httpx.Response(404, json={"error": {"code": 404}})
        if path.endswith("/messages/" + fixture["id"]):
            return httpx.Response(200, json=fixture)
        return httpx.Response(500, text=f"unexpected {path}")

    client = GoogleGmailClient(
        FakeCreds(),
        user="projects@vinverse.ai",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    result = client.fetch(history_id="50", lookback_days=7)
    client.close()
    assert result.history_id == "77"
    assert [message.id for message in result.messages] == ["18f0aa11"]
    assert result.messages[0].subject == "[VV-1042] Site update"
    methods = {method for method, _, _ in calls}
    assert methods == {"GET"}
    listed = [params for _, path, params in calls if path.endswith("/messages")]
    assert listed[0]["q"] == "newer_than:7d"
    assert any(params.get("pageToken") == "page-2" for params in listed)


def test_gmail_history_is_read_with_get_only():
    fixture = json.loads(FIXTURE.read_text())
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.method)
        if request.url.path.endswith("/history"):
            return httpx.Response(
                200,
                json={
                    "historyId": "55",
                    "history": [
                        {"messagesAdded": [{"message": {"id": fixture["id"]}}]},
                        {"messagesAdded": [{"message": {"id": fixture["id"]}}]},
                    ],
                },
            )
        if request.url.path.endswith("/messages/" + fixture["id"]):
            return httpx.Response(200, json=fixture)
        return httpx.Response(500, text=request.url.path)

    client = GoogleGmailClient(
        FakeCreds(),
        user="projects@vinverse.ai",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    result = client.fetch(history_id="50", lookback_days=7)
    assert result.history_id == "55"
    assert len(result.messages) == 1
    assert seen == ["GET", "GET"]


def test_large_plain_text_part_is_read_as_an_attachment():
    encoded = base64.urlsafe_b64encode(b"Notes for VV-1042").decode()
    message = {
        "id": "big",
        "threadId": "big",
        "internalDate": "1734926400000",
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "Ada <ada@example.com>"},
                {"name": "To", "value": "projects@vinverse.ai"},
                {"name": "Subject", "value": "Hello"},
            ],
            "body": {"attachmentId": "att/1", "size": 18},
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        path = request.url.path
        if path.endswith("/history"):
            return httpx.Response(
                200,
                json={"historyId": "9", "history": [{"messagesAdded": [{"message": {"id": "big"}}]}]},
            )
        if path.endswith("/messages/big"):
            return httpx.Response(200, json=message)
        if path.endswith("/messages/big/attachments/att/1") or path.endswith("/messages/big/attachments/att%2F1"):
            return httpx.Response(200, json={"data": encoded, "size": 18})
        return httpx.Response(500, text=path)

    client = GoogleGmailClient(
        FakeCreds(),
        user="projects@vinverse.ai",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    result = client.fetch(history_id="1", lookback_days=7)
    assert result.messages[0].body == "Notes for VV-1042"
    assert attribute(result.messages[0].subject, result.messages[0].body, None) == ("VV-1042", "body")


def test_gmail_client_source_does_not_write():
    source = Path("app/mail/gmail.py").read_text()
    for forbidden in (".post(", ".delete(", ".patch(", ".put(", "messages/send", "batchModify"):
        assert forbidden not in source


def test_poller_syncs_and_stops(tmp_path):
    message = mail(id="polled", subject="[VV-1042] polled")
    fake = FakeGmail([FetchResult([message], "h9")])
    service = MailService(settings(tmp_path, poll=True, poll_seconds=3600), JsonEmailStore(tmp_path / "mail.json"), fake)

    async def run():
        await service.start()
        for _ in range(50):
            if fake.calls:
                break
            await asyncio.sleep(0.02)
        await service.stop()

    asyncio.run(run())
    assert fake.calls == [(None, 7)]
    assert service.store.get("polled").project_id == "VV-1042"
    assert service._task is None
    assert fake.closed is True


def test_http_lists_assigns_and_uses_ui_cors(monkeypatch, tmp_path):
    store = JsonEmailStore(tmp_path / "mail.json")
    ingest(
        [
            mail(id="a", thread_id="t", date="2026-01-01T00:00:00Z", subject="Hello", body="no id"),
            mail(id="b", thread_id="t", date="2026-01-02T00:00:00Z", subject="Also", body="still none"),
            mail(id="c", thread_id="other", date="2026-01-03T00:00:00Z", subject="[VV-7] kept"),
        ],
        store,
    )
    service = MailService(
        settings(tmp_path, enabled=False, reason="Set GOOGLE_PROJECTS_MAIL_KEY_JSON or GOOGLE_PROJECTS_MAIL_KEY_FILE."),
        store,
        None,
    )
    monkeypatch.setattr("app.main.build_mail_service", lambda: service)
    with TestClient(app) as client:
        status = client.get("/v1/emails/status", headers={"Origin": UI_ORIGIN})
        assert status.status_code == 200
        assert status.headers["access-control-allow-origin"] == UI_ORIGIN
        assert status.json()["enabled"] is False
        assert status.json()["stored"] == 3
        assert status.json()["unmatched"] == 2
        assert "private_key" not in status.text

        foreign = client.get("/v1/emails/unmatched", headers={"Origin": "https://evil.example"})
        assert "access-control-allow-origin" not in foreign.headers

        unmatched = client.get("/v1/emails/unmatched", headers={"Origin": UI_ORIGIN})
        assert unmatched.status_code == 200
        assert [item["id"] for item in unmatched.json()["emails"]] == ["b", "a"]
        assert unmatched.json()["emails"][0]["from"] == "Ada <ada@example.com>"

        denied = client.post("/v1/emails/sync")
        assert denied.status_code == 503
        assert "GOOGLE_PROJECTS_MAIL_KEY_JSON" in denied.json()["detail"]

        assert client.get("/v1/projects/nope/emails").status_code == 400
        assert client.post("/v1/emails/missing/assign", json={"project_id": "VV-1042"}).status_code == 404

        assigned = client.post(
            "/v1/emails/a/assign",
            json={"project_id": "[vv-1042]"},
            headers={"Origin": UI_ORIGIN},
        )
        assert assigned.status_code == 200
        assert assigned.headers["access-control-allow-credentials"] == "true"
        assert assigned.json()["project_id"] == "VV-1042"
        assert assigned.json()["attribution"] == "manual"
        assert assigned.json()["from"] == "Ada <ada@example.com>"

        project = client.get("/v1/projects/VV-1042/emails", headers={"Origin": UI_ORIGIN})
        got = {item["id"]: item["attribution"] for item in project.json()["emails"]}
        assert got == {"b": "thread", "a": "manual"}
        kept = client.get("/v1/projects/VV-7/emails")
        assert [item["id"] for item in kept.json()["emails"]] == ["c"]
        assert client.get("/v1/emails/unmatched").json()["emails"] == []


def test_http_sync_skips_a_second_copy(monkeypatch, tmp_path):
    store = JsonEmailStore(tmp_path / "mail.json")
    original = mail(id="m1", subject="[VV-1042] first", body="keep")
    changed = mail(id="m1", subject="VV-1 replaced", body="changed")
    fake = FakeGmail([FetchResult([original], "h1"), FetchResult([changed], "h2")])
    service = MailService(settings(tmp_path), store, fake)
    monkeypatch.setattr("app.main.build_mail_service", lambda: service)
    with TestClient(app) as client:
        preflight = client.options(
            "/v1/emails/sync",
            headers={
                "Origin": UI_ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert preflight.status_code == 200
        assert "POST" in preflight.headers["access-control-allow-methods"]
        first = client.post("/v1/emails/sync", headers={"Origin": UI_ORIGIN})
        second = client.post("/v1/emails/sync", headers={"Origin": UI_ORIGIN})
    assert first.status_code == 200
    assert first.headers["access-control-allow-origin"] == UI_ORIGIN
    assert first.json() == {"added": 1, "skipped": 0, "unmatched": 0}
    assert second.json() == {"added": 0, "skipped": 1, "unmatched": 0}
    assert store.get("m1").body == "keep"
    assert store.get("m1").project_id == "VV-1042"
    listed = client_list(store)
    assert len(listed) == 1


def client_list(store: JsonEmailStore):
    return store.list_for_project("VV-1042")


def test_health_stays_up_when_the_reader_is_disabled():
    with TestClient(app) as client:
        health = client.get("/health")
        status = client.get("/v1/emails/status")
        sync = client.post("/v1/emails/sync")
        empty = client.get("/v1/emails/unmatched")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert status.status_code == 200
    assert status.json()["enabled"] is False
    assert sync.status_code == 503
    assert empty.status_code == 200
    assert empty.json() == {"emails": []}
