"""Read Gmail as the delegated projects mailbox user.

This module only issues HTTP GET. The granted scope is
https://www.googleapis.com/auth/gmail.readonly, which cannot send, delete,
or change labels. Processed ids live in the EmailStore, not in Gmail.
"""

from __future__ import annotations

import logging
from typing import Iterator
from urllib.parse import quote

import httpx

from .models import FetchResult, IncomingMail
from .parsing import parse_gmail_message

logger = logging.getLogger(__name__)

_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"


class HistoryExpired(Exception):
    """The stored history id is no longer accepted by Gmail."""


class GmailNotFound(Exception):
    """The message id was not found. It is skipped and not retried."""


class GmailError(Exception):
    """A Gmail read failed and the sync should be retried."""


class HttpxAuthRequest:
    """google-auth transport implemented with the httpx client already in use."""

    def __init__(self, client: httpx.Client):
        self._client = client

    def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kwargs):
        response = self._client.request(method, url, content=body, headers=headers, timeout=timeout or 30)
        return _AuthResponse(response)


class _AuthResponse:
    def __init__(self, response: httpx.Response):
        self.status = response.status_code
        self.headers = {key: value for key, value in response.headers.items()}
        self.data = response.content


class GoogleGmailClient:
    """Gmail REST client for one delegated user.

    `fetch` returns messages added since `history_id`. The first sync, and a
    sync whose history id Gmail has expired, lists mail newer than
    `lookback_days` instead. The returned history id is the cursor to store
    after those messages are accepted.
    """

    def __init__(self, credentials, user: str, http: httpx.Client | None = None):
        self._credentials = credentials
        self._user = user
        self._http = http or httpx.Client(timeout=30.0)
        self._owns_http = http is None

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def fetch(self, history_id: str | None, lookback_days: int) -> FetchResult:
        if history_id:
            try:
                return self._from_history(history_id)
            except HistoryExpired:
                logger.warning(
                    "Gmail history id expired; reading messages from the last %s days",
                    lookback_days,
                )
        cursor = self._history_cursor()
        message_ids = self._list_ids(f"newer_than:{int(lookback_days)}d")
        return FetchResult(self._load_messages(message_ids), cursor)

    def _from_history(self, start: str) -> FetchResult:
        message_ids: list[str] = []
        cursor = start
        params = {"startHistoryId": start, "historyTypes": "messageAdded", "maxResults": 100}
        for page in self._pages("/history", params):
            if page.get("historyId") is not None:
                cursor = str(page["historyId"])
            for item in page.get("history") or []:
                for added in item.get("messagesAdded") or []:
                    message_id = (added.get("message") or {}).get("id")
                    if message_id:
                        message_ids.append(message_id)
        return FetchResult(self._load_messages(dict.fromkeys(message_ids)), cursor)

    def _history_cursor(self) -> str | None:
        profile = self._get("/profile")
        email = str(profile.get("emailAddress") or "")
        if email and email.lower() != self._user.lower():
            raise GmailError(f"Gmail profile is {email}, expected {self._user}")
        history_id = profile.get("historyId")
        if history_id is None:
            return None
        return str(history_id)

    def _list_ids(self, query: str) -> list[str]:
        message_ids: list[str] = []
        for page in self._pages("/messages", {"q": query, "maxResults": 100}):
            for item in page.get("messages") or []:
                if item.get("id"):
                    message_ids.append(item["id"])
        return message_ids

    def _load_messages(self, message_ids) -> list[IncomingMail]:
        messages: list[IncomingMail] = []
        for message_id in message_ids:
            try:
                payload = self._get(f"/messages/{message_id}", {"format": "full"})
            except GmailNotFound:
                logger.warning("Gmail message %s was not found", message_id)
                continue
            part = payload.get("payload")
            if isinstance(part, dict):
                self._fill_text_attachments(str(message_id), part)
            messages.append(parse_gmail_message(payload))
        return messages

    def _fill_text_attachments(self, message_id: str, part: dict) -> None:
        """Copy text that Gmail stored as an attachment into the part body.

        `format=full` omits `body.data` for a large part and returns an
        attachment id instead. Reading that attachment is still a GET.
        """
        mime = str(part.get("mimeType") or "").split(";", 1)[0].strip().lower()
        body = part.get("body")
        if (
            isinstance(body, dict)
            and mime in {"text/plain", "text/html"}
            and not body.get("data")
            and body.get("attachmentId")
        ):
            attachment_id = quote(str(body["attachmentId"]), safe="")
            try:
                attachment = self._get(f"/messages/{message_id}/attachments/{attachment_id}")
            except GmailNotFound:
                logger.warning("Gmail attachment for message %s was not found", message_id)
            else:
                if attachment.get("data"):
                    body["data"] = attachment["data"]
        for child in part.get("parts") or []:
            if isinstance(child, dict):
                self._fill_text_attachments(message_id, child)

    def _pages(self, path: str, params: dict) -> Iterator[dict]:
        seen: set[str] = set()
        page_token: str | None = None
        while True:
            query = dict(params)
            if page_token:
                if page_token in seen:
                    raise GmailError(f"Gmail {path} repeated a page token")
                seen.add(page_token)
                query["pageToken"] = page_token
            page = self._get(path, query)
            yield page
            page_token = page.get("nextPageToken")
            if not page_token:
                return

    def _headers(self) -> dict[str, str]:
        if not getattr(self._credentials, "valid", False):
            self._credentials.refresh(HttpxAuthRequest(self._http))
        token = getattr(self._credentials, "token", None)
        if not token:
            raise GmailError("Gmail credentials did not produce an access token")
        return {"Authorization": f"Bearer {token}"}

    def _get(self, path: str, params: dict | None = None) -> dict:
        response = self._http.get(f"{_BASE}{path}", headers=self._headers(), params=params)
        if response.status_code == 404 and path == "/history":
            raise HistoryExpired()
        if response.status_code == 404:
            raise GmailNotFound(path)
        if response.status_code >= 400:
            raise GmailError(f"Gmail {path} returned {response.status_code}: {response.text[:300]}")
        return response.json()
