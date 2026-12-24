"""Prepare outreach email and hold it.

The projects mailbox credential is domain-wide delegation for
https://www.googleapis.com/auth/gmail.readonly only. That scope cannot send.
Sending needs https://www.googleapis.com/auth/gmail.send granted on the same
service account in Google Workspace admin, and GOOGLE_PROJECTS_MAIL_SEND=true.
Until both are true, drafts are stored and no Gmail write is attempted.
"""

from __future__ import annotations

import base64
import os
from typing import Any

SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
SEND_FLAG = "GOOGLE_PROJECTS_MAIL_SEND"

HELD_REASON = (
    "Outbound mail is not sent. Domain-wide delegation for projects@vinverse.ai "
    f"currently allows only {READONLY_SCOPE}. "
    f"Sending requires {SEND_SCOPE} on that service account, granted in Google Workspace admin, "
    f"and {SEND_FLAG}=true. Drafts stay held until both are in place."
)


def sending_enabled() -> bool:
    """True only when an operator explicitly arms sending.

    The Gmail client in this service still does not call the send API.
    Arming the flag without the scope must not produce a live send.
    """
    return os.getenv(SEND_FLAG, "").strip().lower() in {"1", "true", "yes", "on"}


def hold_reason() -> str:
    if sending_enabled():
        return (
            f"{SEND_FLAG} is true, but this build does not call Gmail send. "
            f"Grant {SEND_SCOPE} and add a sender that uses only that scope before any live mail."
        )
    return HELD_REASON


def select_providers(providers: list[dict], count: str) -> list[dict]:
    if count == "all":
        return list(providers)
    wanted = int(count)
    return list(providers[:wanted])


def build_drafts(
    *,
    project_id: str,
    service: str,
    address: str | None,
    details: str,
    providers: list[dict],
    pictures: list[dict],
) -> list[dict]:
    """One held draft per provider. Subject and body both carry the project id."""
    subject = f"[{project_id}] Quote request: {service}"
    picture_lines = []
    attachments = []
    for picture in pictures:
        filename = picture.get("filename") or "picture"
        media_type = picture.get("media_type") or "application/octet-stream"
        raw = picture.get("content_base64") or ""
        size = _decoded_size(raw)
        picture_lines.append(filename)
        attachments.append(
            {
                "filename": filename,
                "media_type": media_type,
                "content_base64": raw,
                "size": size,
            }
        )
    where = address or "the property the owner described"
    picture_note = ""
    if picture_lines:
        picture_note = "\nPictures attached: " + ", ".join(picture_lines) + ".\n"
    body = (
        f"Project id: {project_id}\n\n"
        f"Please quote {service} at {where}.\n"
        f"{details.strip()}\n"
        f"{picture_note}\n"
        f"Reply to this email. Project id: {project_id}.\n"
    )
    drafts = []
    for provider in providers:
        drafts.append(
            {
                "to": provider.get("email") or "",
                "provider_name": provider.get("name") or "",
                "subject": subject,
                "body": body,
                "attachments": attachments,
                "status": "held",
                "reason": hold_reason(),
            }
        )
    return drafts


def public_draft(draft: dict) -> dict[str, Any]:
    """Drop attachment bytes from API responses."""
    attachments = []
    for item in draft.get("attachments") or []:
        attachments.append(
            {
                "filename": item.get("filename"),
                "media_type": item.get("media_type"),
                "size": item.get("size"),
            }
        )
    return {
        "to": draft.get("to"),
        "provider_name": draft.get("provider_name"),
        "subject": draft.get("subject"),
        "body": draft.get("body"),
        "attachments": attachments,
        "status": "held",
        "reason": draft.get("reason") or hold_reason(),
    }


def _decoded_size(content_base64: str) -> int:
    if not content_base64:
        return 0
    try:
        return len(base64.b64decode(content_base64, validate=False))
    except (ValueError, TypeError):
        return 0
