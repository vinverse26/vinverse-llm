"""Find local providers with Claude web search.

The Messages API runs the search. This module keeps a business only when its
web link is one of the URLs in the web_search_tool_result blocks. Phone and
email are kept only when the model copied them from those results. Nothing
here contacts a provider.
"""

from __future__ import annotations

import os
import re
from typing import Any

from app.prompts import extract_json

from .search import Provider, SearchResult

SEARCH_MODEL_ENV = "PROVIDER_SEARCH_MODEL"
DEFAULT_MODEL = "claude-haiku-5-5"
WEB_SEARCH_TOOL_TYPE = "web_search_20260318"
NO_KEY = (
    "ANTHROPIC_API_KEY is not set. Provider search uses that key with "
    f"{DEFAULT_MODEL} and the web_search tool. Set the key, or set "
    "PROVIDER_SEARCH_URL to override it."
)
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_SKIP_HOSTS = ("google.", "bing.com", "duckduckgo.com", "wikipedia.org")


def claude_web_search(*, service: str, address: str, limit: int, client=None) -> SearchResult:
    """Search with Claude. `client` is injectable for tests."""
    if client is None:
        api_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
        if not api_key:
            return SearchResult(available=False, reason=NO_KEY, providers=[])
        from anthropic import Anthropic

        client = Anthropic(api_key=api_key)
    model = os.getenv(SEARCH_MODEL_ENV, "").strip() or DEFAULT_MODEL
    try:
        message = _complete(client, model=model, service=service, address=address, limit=limit)
    except Exception as exc:  # noqa: BLE001 — returned as a search failure, not a crash
        detail = _public_error(exc)
        return SearchResult(available=False, reason=f"Web search failed ({detail}).", providers=[])
    providers = providers_from_message(message, limit=limit)
    return SearchResult(available=True, reason=None, providers=providers)


def providers_from_message(message: Any, *, limit: int) -> list[Provider]:
    """Ground the model's list in the URLs web search actually returned."""
    data = message.model_dump(mode="json") if hasattr(message, "model_dump") else message
    content = data.get("content") or []
    results = _search_results(content)
    allowed = {_norm(item["url"]): item for item in results if _norm(item.get("url") or "")}
    grounded = _from_model_json(_text(content), allowed)
    if not grounded:
        grounded = _from_results(results)
    unique: list[Provider] = []
    seen: set[str] = set()
    for provider in grounded:
        key = _norm(provider.url)
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(provider)
        if len(unique) >= limit:
            break
    return unique


def _complete(client, *, model: str, service: str, address: str, limit: int) -> dict:
    messages: list[dict] = [
        {
            "role": "user",
            "content": (
                f"Find up to {limit} businesses that do {service} and serve {address}. "
                "Use web search. Return JSON only, with no markdown: "
                '{"providers": [{"name", "url", "phone", "email", "area", "summary"}]}. '
                "url must be a page web search returned. "
                "Include phone or email only when that same result shows it. "
                "Do not invent a business, a URL, a phone number, or an email address."
            ),
        }
    ]
    tools = [{"type": WEB_SEARCH_TOOL_TYPE, "name": "web_search", "max_uses": 5}]
    last: dict = {"content": []}
    for _ in range(4):
        response = client.messages.create(
            model=model,
            max_tokens=1200,
            system=(
                "You find local service businesses using web search. "
                "You report only businesses whose pages were returned by the search. "
                "You never invent a URL, phone, or email."
            ),
            messages=messages,
            tools=tools,
        )
        last = response.model_dump(mode="json") if hasattr(response, "model_dump") else response
        if last.get("stop_reason") != "pause_turn":
            return last
        messages = [*messages, {"role": "assistant", "content": last.get("content") or []}]
    return last


def _search_results(content: list) -> list[dict]:
    found = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "web_search_tool_result":
            continue
        inner = block.get("content")
        if not isinstance(inner, list):
            continue
        for item in inner:
            if isinstance(item, dict) and item.get("type") == "web_search_result" and item.get("url"):
                found.append(item)
    return found


def _text(content: list) -> str:
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
            parts.append(str(block["text"]))
    return "\n".join(parts)


def _from_model_json(text: str, allowed: dict[str, dict]) -> list[Provider]:
    if not text.strip():
        return []
    parsed = extract_json(text)
    raw_items = parsed.get("providers") if isinstance(parsed, dict) else None
    if not isinstance(raw_items, list):
        return []
    providers = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        key = _norm(url)
        if key not in allowed:
            continue
        name = str(item.get("name") or "").strip() or str(allowed[key].get("title") or "").strip()
        if not name:
            continue
        providers.append(
            Provider(
                name=name,
                url=str(allowed[key].get("url") or url),
                phone=_phone(item.get("phone")),
                email=_email(item.get("email")),
                area=_text_or_none(item.get("area")),
                summary=_text_or_none(item.get("summary")) or _text_or_none(allowed[key].get("title")),
            )
        )
    return providers


def _from_results(results: list[dict]) -> list[Provider]:
    providers = []
    for item in results:
        url = str(item.get("url") or "").strip()
        if not url or _skipped_host(url):
            continue
        title = str(item.get("title") or "").strip() or url
        providers.append(Provider(name=title, url=url, summary=title))
    return providers


def _phone(value: object) -> str | None:
    text = _text_or_none(value)
    if not text:
        return None
    digits = re.sub(r"\D", "", text)
    if len(digits) < 7:
        return None
    return text


def _email(value: object) -> str | None:
    text = _text_or_none(value)
    if not text or not _EMAIL_RE.match(text):
        return None
    return text


def _text_or_none(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _norm(url: str) -> str:
    text = url.strip().split("#", 1)[0].rstrip("/")
    if not text.lower().startswith(("http://", "https://")):
        return ""
    return text.lower()


def _skipped_host(url: str) -> bool:
    host = url.lower()
    return any(name in host for name in _SKIP_HOSTS)


def _public_error(exc: Exception) -> str:
    text = re.sub(r"sk-ant-[A-Za-z0-9_\-]+", "[redacted]", str(exc))
    text = text.replace("\n", " ").strip()
    if len(text) > 180:
        text = text[:180] + "..."
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__
