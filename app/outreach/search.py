"""Provider search.

The gateway does not ship a web-search client. Set PROVIDER_SEARCH_URL to an
HTTP endpoint that accepts query parameters `service`, `address`, and `limit`
and returns JSON `{"providers": [{"name", "url", "phone", "area", "summary"}]}`.
Until that is set, search reports itself unavailable and stores nothing.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Protocol

import httpx

SEARCH_URL = "PROVIDER_SEARCH_URL"
MISSING = (
    "Set PROVIDER_SEARCH_URL to an HTTP search endpoint. "
    "It must accept service, address, and limit, and return JSON providers with name and url."
)


@dataclass
class Provider:
    name: str
    url: str
    phone: str | None = None
    area: str | None = None
    summary: str | None = None

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "url": self.url,
            "phone": self.phone,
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
    """Call PROVIDER_SEARCH_URL when it is set. Otherwise report the gap."""

    def search(self, *, service: str, address: str, limit: int) -> SearchResult:
        endpoint = os.getenv(SEARCH_URL, "").strip()
        if not endpoint:
            return SearchResult(available=False, reason=MISSING, providers=[])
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
                    area=(item.get("area") or None),
                    summary=(item.get("summary") or None),
                )
            )
        return SearchResult(available=True, reason=None, providers=providers[:limit])
