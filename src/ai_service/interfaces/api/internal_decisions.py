"""Authenticated synchronous decisions for internal callers."""
import os

from auth_service.deps import get_access_token_claims
from controlplane_api.exceptions import ForbiddenException
from fastapi import APIRouter, Depends, HTTPException, Request

from ai_service import decision_runtime, plane
from ai_service.deps import require_review_tenant_header
from ai_service.domain.decision_dtos import Decision, Response

router = APIRouter(tags=["Internal decisions"])


def require_dependencies():
    required = ["AIUDITOR_AI_SERVICE_READER_TOKEN", "AIUDITOR_URL"]
    if os.getenv("HYPERMESH_DEPLOYMENT_TIER") == "test":
        plane.configured_client("svc-ai-service", "AI_SERVICE_PRIVATE_KEY")
    else:
        required.append("PLANE_AI_TOKEN")
    for name in required:
        if not os.getenv(name, "").strip():
            raise HTTPException(503, f"Missing setting {name}")
    if not (os.getenv("HYPERMESH_PLANE_URL") or os.getenv("PLANE_SERVICE_URL", "")).strip():
        raise HTTPException(503, "Missing HYPERMESH_PLANE_URL or PLANE_SERVICE_URL")


@router.post("/decisions", response_model=Response, response_model_exclude_none=True,
             openapi_extra={"security": [{"BearerAuth": []}]})
async def decide(request: Request, body: Decision, claims: dict = Depends(get_access_token_claims)):
    await require_review_tenant_header(request, body.subject.tenant_id)
    client = os.getenv("AI_CONDUCTOR_CLIENT_ID", "").strip()
    auditor = os.getenv("AI_INTERNAL_REVIEW_CLIENT_ID", "aiuditor-service").strip()
    identities = {claims[key] for key in ("azp", "client_id") if claims.get(key)}
    if not client:
        raise HTTPException(503, "Missing setting AI_CONDUCTOR_CLIENT_ID")
    if client == auditor or identities != {client} or body.decision_class != "decision.model_review":
        raise ForbiddenException("Decision class unavailable for this caller")
    require_dependencies()
    return await decision_runtime.execute(body, caller="conductor")
