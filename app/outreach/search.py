"""Provider search.

PROVIDER_SEARCH_URL, when set, is an HTTP override. Otherwise search uses
Claude web search with ANTHROPIC_API_KEY and claude-haiku-5-5. Results are
businesses whose links came back from that search. Nothing is contacted.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Protocol

import httpx

SEARCH_URL = "PROVIDER_SEARCH_URL"


@dataclass
class Provider:
    name: str
    url: str
    phone: str | None = None
    email: str | None = None
    area: str | None = None
    summary: str | None = None

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "url": self.url,
            "phone": self.phone,
            "email": self.email,
            "area": self.area,
            "summary": self.summary,
        }


@dataclass
class SearchResult:
    available: bool
    reason: str | None
    providers: list[Provider] = field(default_factory=list)


class ProviderSearch(Protocol):
    def search(self, *, service: str, address: str, limit: int) -> SearchResult:
        """Return providers for a service near an address. Do not contact them."""


class ConfiguredProviderSearch:
    """Use PROVIDER_SEARCH_URL when set. Otherwise search the web with Claude."""

    def search(self, *, service: str, address: str, limit: int) -> SearchResult:
        endpoint = os.getenv(SEARCH_URL, "").strip()
        if not endpoint:
            from .web_search import claude_web_search

            return claude_web_search(service=service, address=address, limit=limit)
        try:
            response = httpx.get(
                endpoint,
                params={"service": service, "address": address, "limit": limit},
                timeout=10.0,
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            return SearchResult(available=False, reason=f"Provider search failed ({type(exc).__name__}).", providers=[])
        providers = []
        for item in payload.get("providers") or []:
            name = str(item.get("name") or "").strip()
            url = str(item.get("url") or "").strip()
            if not name or not url:
                continue
            providers.append(
                Provider(
                    name=name,
                    url=url,
                    phone=(item.get("phone") or None),
                    email=(item.get("email") or None),
                    area=(item.get("area") or None),
                    summary=(item.get("summary") or None),
                )
            )
        return SearchResult(available=True, reason=None, providers=providers[:limit])
