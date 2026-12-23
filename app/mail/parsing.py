"""Turn a Gmail API message resource into IncomingMail.

The reader stores the text/plain part. When a message has only HTML, tags
are stripped so a project id in the text can still be found. HTML is ignored
when a plain part exists, so an id that appears only in markup is not used.
"""

from __future__ import annotations

import base64
import html
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from .models import IncomingMail

_HIDDEN_BLOCK = re.compile(r"(?is)<(script|style)\b[^>]*>.*?</\1>")
_TAG = re.compile(r"(?s)<[^>]+>")


def parse_gmail_message(data: dict) -> IncomingMail:
    payload = data.get("payload") or {}
    headers = payload.get("headers") or []
    return IncomingMail(
        id=str(data.get("id") or ""),
        thread_id=str(data.get("threadId") or ""),
        from_address=_header(headers, "From"),
        to=_header(headers, "To"),
        subject=_header(headers, "Subject"),
        date=_date(data.get("internalDate"), headers),
        body=_body(payload),
    )


def _header(headers: list, name: str) -> str:
    values = [
        header.get("value", "")
        for header in headers
        if str(header.get("name", "")).lower() == name.lower() and header.get("value")
    ]
    return ", ".join(values)


def _date(internal_date: object, headers: list) -> str:
    if internal_date not in (None, ""):
        try:
            instant = datetime.fromtimestamp(int(str(internal_date)) / 1000, tz=timezone.utc)
            return instant.strftime("%Y-%m-%dT%H:%M:%SZ")
        except (TypeError, ValueError, OSError, OverflowError):
            pass
    raw = _header(headers, "Date")
    if not raw:
        return ""
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError, OverflowError):
        return raw
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _body(payload: dict) -> str:
    parts = _collect_text(payload)
    plain = [text for mime, text in parts if mime == "text/plain" and text.strip()]
    if plain:
        return "\n".join(plain).strip()
    html_parts = [text for mime, text in parts if mime == "text/html" and text.strip()]
    if html_parts:
        return _html_to_text("\n".join(html_parts))
    return ""


def _collect_text(payload: dict) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    mime = str(payload.get("mimeType") or "").split(";", 1)[0].strip().lower()
    data = (payload.get("body") or {}).get("data")
    if data and mime in {"text/plain", "text/html"}:
        found.append((mime, _decode(data)))
    for part in payload.get("parts") or []:
        found.extend(_collect_text(part))
    return found


def _decode(data: str) -> str:
    padded = data + "=" * (-len(data) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, UnicodeError):
        return ""
    return raw.decode("utf-8", errors="replace")


def _html_to_text(value: str) -> str:
    text = _HIDDEN_BLOCK.sub(" ", value)
    text = _TAG.sub(" ", text)
    text = html.unescape(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
