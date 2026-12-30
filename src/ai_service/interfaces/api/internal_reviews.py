"""Internal platform review API (AIuditor-only)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, status
from ai_service.deps import require_aiuditor_service, require_review_tenant_header
from ai_service.domain.review_dtos import ReviewRequest, ReviewResponse
from ai_service import review_runtime

router = APIRouter(prefix="/reviews", tags=["Internal reviews"])


@router.post(
    "",
    response_model=ReviewResponse,
    status_code=status.HTTP_200_OK,
    openapi_extra={"security": [{"BearerAuth": []}]},
)
async def create_review(
    request: Request,
    body: ReviewRequest,
    _: dict = Depends(require_aiuditor_service),
) -> ReviewResponse:
    await require_review_tenant_header(request, body.subject.tenant_id)
    return await review_runtime.execute_review(body)