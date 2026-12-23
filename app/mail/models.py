"""Records stored for the projects mailbox.

`EmailStore` implementations persist `EmailRecord`. A later database can
replace the JSON file without changing these fields.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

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

    model_config = ConfigDict(populate_by_name=True)

    id: str
    thread_id: str
    from_address: str = Field(alias="from")
    to: str
    subject: str
    date: str
    body: str
    project_id: str | None = None
    attribution: Attribution | None = None


class SyncStats(BaseModel):
    added: int
    skipped: int
    unmatched: int


class MailStatus(BaseModel):
    enabled: bool
    user: str
    poll_seconds: int
    polling: bool
    lookback_days: int
    reason: str | None = None
    last_sync_at: str | None = None
    last_error: str | None = None
    stored: int
    unmatched: int


@dataclass(frozen=True)
class FetchResult:
    messages: list[IncomingMail]
    history_id: str | None
