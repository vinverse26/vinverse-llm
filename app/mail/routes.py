"""HTTP API for stored projects mail.

These routes use the same CORS middleware as POST /v1/messages. Listing and
assigning read the server-side store, so they work while the reader is
disabled. Sync requires a configured key.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field

from ..http_errors import error_responses
from .attribution import canonical_project_id
from .models import EmailRecord, MailStatus, SyncStats
from .service import MailDisabled, MailService

router = APIRouter(tags=["projects-mail"])

_UNINITIALIZED = (503, "The mailbox service is not initialized.")
_SYNC_DISABLED = (
    503,
    "The reader is disabled, or the mailbox service is not initialized. Set GOOGLE_PROJECTS_MAIL_KEY_JSON or GOOGLE_PROJECTS_MAIL_KEY_FILE.",
)
_BAD_PROJECT = (400, "project_id must look like VV-1042. Square brackets, as in [VV-1042], are accepted.")


class EmailList(BaseModel):
    """Stored messages, newest first."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "emails": [
                        {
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
                    ]
                }
            ]
        }
    )

    emails: list[EmailRecord] = Field(description="Matching messages. Empty when none are stored.")


class AssignBody(BaseModel):
    """Project id to apply to one stored message."""

    model_config = ConfigDict(json_schema_extra={"examples": [{"project_id": "VV-1042"}]})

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


@router.get(
    "/v1/emails/status",
    response_model=MailStatus,
    summary="Mailbox reader status",
    responses=error_responses(_UNINITIALIZED),
)
def mail_status(request: Request) -> MailStatus:
    """Report whether the projects mailbox reader is configured.

    The body never includes the service-account key. `enabled` is false when
    neither `GOOGLE_PROJECTS_MAIL_KEY_JSON` nor `GOOGLE_PROJECTS_MAIL_KEY_FILE`
    is set, and the rest of the service still runs.
    """
    return _service(request).status()


@router.get(
    "/v1/emails/unmatched",
    response_model=EmailList,
    summary="List unmatched mail",
    responses=error_responses(_UNINITIALIZED),
)
def list_unmatched(request: Request) -> EmailList:
    """List stored messages that no project id has claimed.

    Listing reads the server-side store. It works while the reader is
    disabled, and returns an empty list when nothing is stored.
    """
    return EmailList(emails=_service(request).list_unmatched())


@router.get(
    "/v1/projects/{project_id}/emails",
    response_model=EmailList,
    summary="List mail for a project",
    responses=error_responses(_BAD_PROJECT, _UNINITIALIZED),
)
def list_project_emails(
    request: Request,
    project_id: str = Path(
        description="Project id, for example VV-1042 or [VV-1042].",
        examples=["VV-1042"],
    ),
) -> EmailList:
    """List stored messages attributed to this project id, newest first.

    The id in the path is normalized to uppercase. `VV-1042` and `[VV-1042]`
    are the same project.
    """
    canonical = _project_or_400(project_id)
    return EmailList(emails=_service(request).list_for_project(canonical))


@router.post(
    "/v1/emails/sync",
    response_model=SyncStats,
    summary="Read new mail once",
    responses=error_responses(_SYNC_DISABLED),
)
def sync_mail(request: Request) -> SyncStats:
    """Read the projects mailbox once, in addition to the background poll.

    Requires a configured service-account key. Messages already stored are
    counted as skipped and are not modified. The call uses Gmail readonly
    scope and does not send, delete, or label mail.
    """
    try:
        return _service(request).sync_once()
    except MailDisabled as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post(
    "/v1/emails/{message_id}/assign",
    response_model=EmailRecord,
    summary="Assign an email to a project",
    responses=error_responses(
        _BAD_PROJECT,
        (404, "No stored email has this Gmail message id."),
        _UNINITIALIZED,
    ),
)
def assign_email(
    body: AssignBody,
    request: Request,
    message_id: str = Path(description="Gmail message id already stored by the reader.", examples=["18f0aa11"]),
) -> EmailRecord:
    """Attribute one stored message to a project id.

    Still-unmatched messages in the same Gmail thread are attributed to that
    project as well. Messages that already have a project id are not changed,
    except the message named in the path. Send `VV-1042` or `[VV-1042]`.
    """
    project_id = _project_or_400(body.project_id)
    try:
        return _service(request).assign_message(message_id, project_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="No stored email with that id.") from None
