"""Metered LLM inference API."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from controlplane_api.event_types import TOKENS_USED_V1
from controlplane_api.config import settings
from api.infrastructure.persistence.db_session import get_db_session
from auth_service.schemas import AuthMeResponse

from ai_service.deps import get_current_user, require_matched_tenant
from ai_service.domain.dtos import (
    InferenceHistoryPage,
    InferenceRecordResponse,
    InferenceRequest,
    InferenceResponse,
    TenantUsageSummaryResponse,
)
from ai_service.infrastructure.acl_client import enforce_acl_http, enforce_rbac_http
from ai_service.infrastructure.persistence.entitlement_repo import verify_agent_entitlement
from ai_service.infrastructure.persistence.repos import SqlAiInferenceRepository
from controlplane_db.models import AiInferenceRecord
from ai_service.infrastructure.rate_limit import TenantUserRateLimiter

router = APIRouter(prefix="/ai", tags=["AI"])

OBJ_INFERENCE = "/ai/inference"


def _sub(me: AuthMeResponse) -> str:
    return f"user:{me.sub}"


def _actor_uuid(me: AuthMeResponse) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(me.sub))
    except (ValueError, TypeError):
        return None


# Existing callers may still import this compatibility helper.


def _get_limiter(request: Request) -> TenantUserRateLimiter:
    lim = getattr(request.app.state, "rate_limiter", None)
    if lim is None:
        raise RuntimeError("rate_limiter not configured on app.state")
    return lim


async def _execute_inference(
    request: Request,
    body: InferenceRequest,
    tenant_id: uuid.UUID,
    me: AuthMeResponse,
    session: AsyncSession,
) -> InferenceResponse:
    actor = _actor_uuid(me)
    if actor is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid subject in token")

    limiter = _get_limiter(request)
    if not limiter.allow(tenant_id, str(me.sub)):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded for this tenant and user",
        )

    if not await enforce_rbac_http(
        request,
        sub=_sub(me),
        obj=OBJ_INFERENCE,
        act="invoke",
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="ACL denied")

    if body.purchase_id is not None and body.license_key is not None:
        if not await verify_agent_entitlement(
            session,
            tenant_id=tenant_id,
            buyer_id=actor,
            purchase_id=body.purchase_id,
            license_key=body.license_key,
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid or missing agent entitlement for this purchase",
            )

    from ai_service.accounting_runtime import execute
    return await execute(request, body, tenant_id, actor, session)


def _record_to_response(row: AiInferenceRecord) -> InferenceRecordResponse:
    return InferenceRecordResponse(
        id=row.id,
        created_at=row.created_at,
        user_id=row.user_id,
        model=row.model,
        input_tokens=row.input_tokens,
        output_tokens=row.output_tokens,
        cost_usd=row.cost_usd,
        billing_mode=row.billing_mode if row.billing_mode in {"none", "crypto"} else "external",
        budget_id=row.budget_id,
    )


@router.get(
    "/usage/history",
    response_model=InferenceHistoryPage,
    openapi_extra={"security": [{"BearerAuth": []}]},
)
async def usage_history(
    request: Request,
    tenant_id: uuid.UUID = Depends(require_matched_tenant),
    me: AuthMeResponse = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    limit: int = Query(50, ge=1, le=500, description="Page size"),
    offset: int = Query(0, ge=0, description="Offset"),
    user_id: uuid.UUID | None = Query(
        None,
        description="Filter to one user; omit for all usage in this tenant",
    ),
):
    if not await enforce_rbac_http(
        request,
        sub=_sub(me),
        obj=OBJ_INFERENCE,
        act="invoke",
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="ACL denied")
    repo = SqlAiInferenceRepository(session)
    rows, total = await repo.list_for_tenant(
        tenant_id, limit=limit, offset=offset, user_id=user_id
    )
    return InferenceHistoryPage(
        items=[_record_to_response(r) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/usage/summary",
    response_model=TenantUsageSummaryResponse,
    openapi_extra={"security": [{"BearerAuth": []}]},
)
async def usage_summary(
    request: Request,
    tenant_id: uuid.UUID = Depends(require_matched_tenant),
    me: AuthMeResponse = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    if not await enforce_rbac_http(
        request,
        sub=_sub(me),
        obj=OBJ_INFERENCE,
        act="invoke",
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="ACL denied")
    repo = SqlAiInferenceRepository(session)
    cost, tin, tout = await repo.tenant_usage_summary(tenant_id)
    return TenantUsageSummaryResponse(
        total_cost_usd=cost,
        total_input_tokens=tin,
        total_output_tokens=tout,
    )


@router.post(
    "/inference",
    response_model=InferenceResponse,
    openapi_extra={"security": [{"BearerAuth": []}]},
)
async def inference(
    request: Request,
    body: InferenceRequest,
    tenant_id: uuid.UUID = Depends(require_matched_tenant),
    me: AuthMeResponse = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    return await _execute_inference(request, body, tenant_id, me, session)


@router.post(
    "/complete",
    response_model=InferenceResponse,
    openapi_extra={"security": [{"BearerAuth": []}]},
)
async def complete(
    request: Request,
    body: InferenceRequest,
    tenant_id: uuid.UUID = Depends(require_matched_tenant),
    me: AuthMeResponse = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    return await _execute_inference(request, body, tenant_id, me, session)
