"""Records stored for the projects mailbox.

`EmailStore` implementations persist `EmailRecord`. A later database can
replace the JSON file without changing these fields.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

_EMAIL_EXAMPLE = {
    "id": "18f0aa11",
    "thread_id": "18f0aa11",
    "from": "Ada <ada@example.com>",
    "to": "projects@vinverse.ai",
    "subject": "[VV-1042] Site update",
    "date": "2024-12-23T04:00:00Z",
    "body": "The crane is on site.",
    "project_id": "VV-1042",
    "attribution": "subject",
}

Attribution = Literal["subject", "body", "thread", "manual"]


@dataclass(frozen=True)
class IncomingMail:
    """One Gmail message, before attribution."""

    id: str
    thread_id: str
    from_address: str
    to: str
    subject: str
    date: str
    body: str


class EmailRecord(BaseModel):
    """A message the reader has already accepted.

    `from` is the Gmail From header. `attribution` records which rule
    selected `project_id`: subject, body, an earlier message in the thread,
    or a manual assignment. Both are null when the message is unmatched.
    """

    model_config = ConfigDict(
        populate_by_name=True,
        json_schema_extra={"examples": [_EMAIL_EXAMPLE]},
    )

    id: str = Field(description="Gmail message id. A later sync does not change a stored message.")
    thread_id: str = Field(description="Gmail thread id.")
    from_address: str = Field(alias="from", description="From header.")
    to: str = Field(description="To header.")
    subject: str = Field(description="Subject header. The first project id here wins attribution.")
    date: str = Field(description="UTC time from Gmail internalDate, formatted YYYY-MM-DDTHH:MM:SSZ.")
    body: str = Field(
        description="Plain-text body. HTML is used only when the message has no text/plain part."
    )
    project_id: str | None = Field(
        None,
        description="Attributed project id, such as VV-1042. Null when the message is unmatched.",
    )
    attribution: Attribution | None = Field(
        None,
        description="Which rule chose project_id: subject, body, thread, or manual. Null when unmatched.",
    )


class SyncStats(BaseModel):
    """Counts from one mailbox read. Already-stored Gmail ids are skipped."""

    model_config = ConfigDict(
        json_schema_extra={"examples": [{"added": 1, "skipped": 2, "unmatched": 0}]}
    )

    added: int = Field(description="Messages stored for the first time during this sync.")
    skipped: int = Field(description="Gmail message ids that were already stored and left unchanged.")
    unmatched: int = Field(description="Messages stored during this sync with no project id.")


class MailStatus(BaseModel):
    """Whether the projects mailbox reader is configured. Contains no key material."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "enabled": False,
                    "user": "projects@vinverse.ai",
                    "poll_seconds": 60,
                    "polling": False,
                    "lookback_days": 7,
                    "reason": "Set GOOGLE_PROJECTS_MAIL_KEY_JSON or GOOGLE_PROJECTS_MAIL_KEY_FILE.",
                    "last_sync_at": None,
                    "last_error": None,
                    "stored": 0,
                    "unmatched": 0,
                }
            ]
        }
    )

    enabled: bool = Field(description="True when a usable service-account key is configured.")
    user: str = Field(description="Workspace user the service account impersonates.")
    poll_seconds: int = Field(description="Seconds between background polls.")
    polling: bool = Field(description="True when the background poll loop is running.")
    lookback_days: int = Field(description="How many days the first sync, or an expired history cursor, reads.")
    reason: str | None = Field(None, description="Why the reader is off. Null when it is enabled.")
    last_sync_at: str | None = Field(None, description="UTC time of the last successful sync. Null before the first one.")
    last_error: str | None = Field(None, description="Short message from the last failed sync. Null after a success.")
    stored: int = Field(description="Messages kept in the server-side store.")
    unmatched: int = Field(description="Stored messages with no project id.")


@dataclass(frozen=True)
class FetchResult:
    messages: list[IncomingMail]
    history_id: str | None
