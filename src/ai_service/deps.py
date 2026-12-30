"""Auth dependencies (JWT + X-Tenant-ID alignment)."""

from __future__ import annotations

import os
import uuid

from fastapi import Depends, HTTPException, Request, status

from auth_service.deps import get_access_token_claims, get_current_tenant as get_current_tenant_from_token
from auth_service.deps import get_current_user  # noqa: F401
from controlplane_api.exceptions import ForbiddenException

MatchedTenantId = uuid.UUID


async def require_matched_tenant(
    request: Request,
    tenant: uuid.UUID = Depends(get_current_tenant_from_token),
) -> MatchedTenantId:
    raw = request.headers.get("X-Tenant-ID")
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="X-Tenant-ID header is required",
        )
    try:
        hdr = uuid.UUID(str(raw))
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid X-Tenant-ID",
        ) from e
    if hdr != tenant:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="X-Tenant-ID must match tenant in access token",
        )
    return tenant


async def require_aiuditor_service(
    claims: dict = Depends(get_access_token_claims),
) -> dict:
    """Only AIuditor's service identity may call internal review APIs."""
    allowed = os.getenv("AI_INTERNAL_REVIEW_CLIENT_ID", "aiuditor-service").strip()
    client = claims.get("azp") or claims.get("client_id")
    if not allowed or str(client or "") != allowed:
        raise ForbiddenException("AIuditor service identity required")
    return claims


async def require_review_tenant_header(
    request: Request,
    body_tenant_id: uuid.UUID,
) -> uuid.UUID:
    raw = request.headers.get("X-Tenant-ID")
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="X-Tenant-ID header is required",
        )
    try:
        hdr = uuid.UUID(str(raw))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid X-Tenant-ID",
        ) from exc
    if hdr != body_tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="X-Tenant-ID must match subject.tenant_id",
        )
    return hdr
