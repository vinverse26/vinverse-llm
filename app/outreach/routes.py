"""Bidder search and held outreach. These routes never send email."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Path as PathParam, Request
from pydantic import BaseModel, ConfigDict, Field

from ..http_errors import error_responses
from ..mail.attribution import canonical_project_id
from .mail import build_drafts, hold_reason, public_draft, select_providers
from .search import ConfiguredProviderSearch, ProviderSearch
from .store import OutreachStore

router = APIRouter(tags=["outreach"])

_BAD_PROJECT = (400, "project_id must look like VV-1042. Square brackets, as in [VV-1042], are accepted.")
_BAD_COUNT = (400, "count must be all, 5, or 10.")
_NO_PROVIDERS = (404, "No providers are saved for this project. Search before preparing email.")


class ProviderOut(BaseModel):
    name: str = Field(description="Company or person name.")
    url: str = Field(description="Web link. This is also where a held draft is addressed until a real email is known.")
    phone: str | None = Field(None, description="Public phone from the search result, or null.")
    email: str | None = Field(None, description="Public email from the search result, or null. Outreach uses this as the recipient.")
    area: str | None = None
    summary: str | None = None


class SearchBody(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {"service": "gutter installation", "address": "100 Main Street", "limit": 10}
            ]
        }
    )

    service: str = Field(description="Kind of work, for example gutter installation.")
    address: str = Field(description="Property address used to limit the search to that area.")
    limit: int = Field(10, ge=1, le=25, description="Maximum providers to keep.")


class SearchResponse(BaseModel):
    available: bool = Field(description="False when web search could not run.")
    reason: str | None = Field(None, description="Why search did not run, or null when it did.")
    providers: list[ProviderOut]


class PictureIn(BaseModel):
    filename: str
    media_type: str = "image/jpeg"
    content_base64: str = Field(description="File bytes. They are stored with the held draft and are not returned.")


class OutreachBody(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "count": "5",
                    "service": "gutter installation",
                    "address": "100 Main Street",
                    "details": "New gutters for the entire roof. No gutters today.",
                    "pictures": [],
                }
            ]
        }
    )

    count: str = Field(description="all, 5, or 10.")
    service: str
    address: str | None = None
    details: str = ""
    pictures: list[PictureIn] = Field(default_factory=list)


class AttachmentOut(BaseModel):
    filename: str
    media_type: str | None = None
    size: int | None = None


class DraftOut(BaseModel):
    to: str | None = None
    provider_name: str | None = None
    subject: str
    body: str
    attachments: list[AttachmentOut]
    status: str = Field(description="held. This service does not send.")
    reason: str


class OutreachResponse(BaseModel):
    status: str
    sent: int = Field(description="Always 0. Live send is not authorized.")
    reason: str
    drafts: list[DraftOut]


def _project_or_400(value: str) -> str:
    try:
        return canonical_project_id(value)
    except ValueError:
        raise HTTPException(status_code=400, detail="project_id must look like VV-1042") from None


def get_store(request: Request) -> OutreachStore:
    store = getattr(request.app.state, "outreach", None)
    if store is None:
        path = Path(os.getenv("OUTREACH_STORE_PATH", "").strip() or "data/outreach.json")
        store = OutreachStore(path)
        request.app.state.outreach = store
    return store


def get_search(request: Request) -> ProviderSearch:
    search = getattr(request.app.state, "provider_search", None)
    if search is None:
        search = ConfiguredProviderSearch()
        request.app.state.provider_search = search
    return search


@router.post(
    "/v1/projects/{project_id}/bidders/search",
    response_model=SearchResponse,
    summary="Search for local providers",
    responses=error_responses(_BAD_PROJECT),
)
def search_bidders(
    body: SearchBody,
    request: Request,
    project_id: str = PathParam(description="Project id, for example VV-1042.", examples=["VV-1042"]),
) -> SearchResponse:
    """Look up providers for this project and store their links.

    Uses Claude web search with ANTHROPIC_API_KEY unless PROVIDER_SEARCH_URL
    is set. Does not email anyone. A provider is kept only when its link was
    in the search results.
    """
    canonical = _project_or_400(project_id)
    result = get_search(request).search(service=body.service, address=body.address, limit=body.limit)
    if result.providers:
        get_store(request).save_providers(canonical, [item.as_dict() for item in result.providers])
    return SearchResponse(
        available=result.available,
        reason=result.reason,
        providers=[ProviderOut(**item.as_dict()) for item in result.providers],
    )


@router.get(
    "/v1/projects/{project_id}/bidders",
    response_model=SearchResponse,
    summary="List saved providers",
    responses=error_responses(_BAD_PROJECT),
)
def list_bidders(
    request: Request,
    project_id: str = PathParam(description="Project id, for example VV-1042.", examples=["VV-1042"]),
) -> SearchResponse:
    """Return providers already saved for this project. Does not search or email."""
    canonical = _project_or_400(project_id)
    saved = get_store(request).providers(canonical)
    return SearchResponse(
        available=True,
        reason=None,
        providers=[ProviderOut(**item) for item in saved],
    )


@router.post(
    "/v1/projects/{project_id}/bidders/outreach",
    response_model=OutreachResponse,
    summary="Hold outreach email",
    responses=error_responses(
        (400, "project_id must look like VV-1042, and count must be all, 5, or 10."),
        _NO_PROVIDERS,
    ),
)
def hold_outreach(
    body: OutreachBody,
    request: Request,
    project_id: str = PathParam(description="Project id placed in the subject and the body.", examples=["VV-1042"]),
) -> OutreachResponse:
    """Prepare emails for the chosen number of saved providers and hold them.

    count is all, 5, or 10. The project id is written in the subject and the
    body so replies attribute to this project. No message is sent.
    """
    canonical = _project_or_400(project_id)
    if body.count not in {"all", "5", "10"}:
        raise HTTPException(status_code=400, detail="count must be all, 5, or 10.")
    providers = get_store(request).providers(canonical)
    if not providers:
        raise HTTPException(status_code=404, detail="No providers are saved for this project. Search before preparing email.")
    chosen = select_providers(providers, body.count)
    drafts = build_drafts(
        project_id=canonical,
        service=body.service,
        address=body.address,
        details=body.details,
        providers=chosen,
        pictures=[picture.model_dump() for picture in body.pictures],
    )
    get_store(request).save_drafts(canonical, drafts)
    public = [DraftOut(**public_draft(draft)) for draft in drafts]
    return OutreachResponse(status="held", sent=0, reason=hold_reason(), drafts=public)
