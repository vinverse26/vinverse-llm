"""Browser origins allowed to call this service.

The platform UI posts to /v1/messages from a different origin. These values
are always allowed. CORS_ORIGINS, read when the process starts, adds more.
It does not remove the built-in list.
"""
from __future__ import annotations

import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# Vite on localhost and on 127.0.0.1 are different origins. The production
# site is served with and without www.
BUILTIN_UI_ORIGINS = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "https://vinverse.ai",
    "https://www.vinverse.ai",
)


def _normalize(origin: str) -> str:
    return origin.strip().rstrip("/")


def allowed_origins() -> list[str]:
    """Built-in UI origins, plus any comma-separated extras in CORS_ORIGINS."""
    seen: list[str] = []
    configured = os.getenv("CORS_ORIGINS", "")
    for item in [*BUILTIN_UI_ORIGINS, *configured.split(",")]:
        origin = _normalize(item)
        if origin and origin not in seen:
            seen.append(origin)
    return seen


def is_ui_origin(origin: str | None) -> bool:
    """True when the request Origin is a browser origin this service allows."""
    if not origin:
        return False
    return _normalize(origin) in set(allowed_origins())


def add_cors(app: FastAPI) -> None:
    """Allow the platform UI to POST, including preflight and streamed bodies.

    Credentials are allowed so a fetch that sends cookies still passes the
    browser check. The messages endpoint does not read cookies. Origins are
    an explicit list, which is required when credentials are allowed.
    """
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins(),
        allow_credentials=True,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )
