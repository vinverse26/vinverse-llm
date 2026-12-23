"""HTTP API for stored projects mail.

These routes use the same CORS middleware as POST /v1/messages. Listing and
assigning read the server-side store, so they work while the reader is
disabled. Sync requires a configured key.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .attribution import canonical_project_id
from .models import EmailRecord, MailStatus, SyncStats
from .service import MailDisabled, MailService

router = APIRouter(tags=["projects-mail"])


class EmailList(BaseModel):
    emails: list[EmailRecord]


class AssignBody(BaseModel):
    project_id: str = Field(description="Project id, for example VV-1042 or [VV-1042].")


def _service(request: Request) -> MailService:
    service = getattr(request.app.state, "mail", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Projects mailbox reader is not initialized.")
    return service


def _project_or_400(value: str) -> str:
    try:
        return canonical_project_id(value)
    except ValueError:
        raise HTTPException(status_code=400, detail="project_id must look like VV-1042") from None


@router.get("/v1/emails/status", response_model=MailStatus)
def mail_status(request: Request) -> MailStatus:
    """Report whether the reader is configured, without returning key material."""
    return _service(request).status()


@router.get("/v1/emails/unmatched", response_model=EmailList)
def list_unmatched(request: Request) -> EmailList:
    """List stored messages that no project id has claimed."""
    return EmailList(emails=_service(request).list_unmatched())


@router.get("/v1/projects/{project_id}/emails", response_model=EmailList)
def list_project_emails(project_id: str, request: Request) -> EmailList:
    """List stored messages attributed to this project id."""
    canonical = _project_or_400(project_id)
    return EmailList(emails=_service(request).list_for_project(canonical))


@router.post("/v1/emails/sync", response_model=SyncStats)
def sync_mail(request: Request) -> SyncStats:
    """Read new mail once, in addition to the background poll."""
    try:
        return _service(request).sync_once()
    except MailDisabled as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/v1/emails/{message_id}/assign", response_model=EmailRecord)
def assign_email(message_id: str, body: AssignBody, request: Request) -> EmailRecord:
    """Attribute a stored message to a project id.

    Still-unmatched messages in the same Gmail thread are attributed to that
    project as well. Messages that already have a project id are not changed,
    except the message named in the path.
    """
    project_id = _project_or_400(body.project_id)
    try:
        return _service(request).assign_message(message_id, project_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="No stored email with that id.") from None
