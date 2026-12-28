"""Metered LLM inference API."""

from __future__ import annotations

import uuid
from decimal import Decimal
from ai_service.plane import call, verify_agent_entitlement

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from controlplane_api.config import settings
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
    return await execute(request, body, tenant_id, actor)


@router.get(
    "/usage/history",
    response_model=InferenceHistoryPage,
    openapi_extra={"security": [{"BearerAuth": []}]},
)
async def usage_history(
    request: Request,
    tenant_id: uuid.UUID = Depends(require_matched_tenant),
    me: AuthMeResponse = Depends(get_current_user),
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
    params = {"limit": limit, "offset": offset}
    if user_id is not None:
        params["user_id"] = str(user_id)
    page = await call(tenant_id, "usage/history", params=params)
    return InferenceHistoryPage(
        items=[InferenceRecordResponse(**row, cost_usd=Decimal(0), billing_mode="none", budget_id=None)
               for row in page["items"]],
        total=page["total"],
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
):
    if not await enforce_rbac_http(
        request,
        sub=_sub(me),
        obj=OBJ_INFERENCE,
        act="invoke",
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="ACL denied")
    usage = await call(tenant_id, "usage/summary")
    cost, tin, tout = Decimal(0), usage["input_tokens"], usage["output_tokens"]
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
):
    return await _execute_inference(request, body, tenant_id, me)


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
):
    return await _execute_inference(request, body, tenant_id, me)
