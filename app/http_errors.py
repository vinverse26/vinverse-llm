"""Error body documented in Swagger.

FastAPI's HTTPException serializes as `{"detail": "..."}`. Validation failures
keep FastAPI's own HTTPValidationError schema; do not replace that 422 entry
with this model.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class ErrorBody(BaseModel):
    detail: str = Field(description="Why the request failed.")


def error_responses(*items: tuple[int, str]) -> dict[int, dict]:
    """OpenAPI entries for HTTPException responses this service raises."""
    return {
        status: {"model": ErrorBody, "description": description}
        for status, description in items
    }
