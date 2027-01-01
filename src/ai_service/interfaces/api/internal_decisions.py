"""Authenticated synchronous decisions for internal callers."""
import os

from auth_service.deps import get_access_token_claims
from controlplane_api.exceptions import ForbiddenException
from fastapi import APIRouter, Depends, HTTPException, Request

from ai_service import decision_runtime
from ai_service.deps import require_review_tenant_header
from ai_service.domain.decision_dtos import Decision, PricingInput, Response, RouteInput

router = APIRouter(tags=["Internal decisions"])


def require_dependencies():
    for name in ("AIUDITOR_AI_SERVICE_READER_TOKEN", "AIUDITOR_URL", "PLANE_AI_TOKEN"):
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
    pricing = os.getenv("AI_PRICING_CLIENT_ID", "").strip()
    mapping = {
        "decision.model_review": (client, "conductor", RouteInput),
        "decision.model_selection": (client, "conductor", RouteInput),
        "decision.pricing_advice": (pricing, "pricing", PricingInput),
    }
    target = mapping.get(body.decision_class)
    if target and isinstance(body.input, target[2]) and not target[0]:
        name = "AI_PRICING_CLIENT_ID" if target[1] == "pricing" else "AI_CONDUCTOR_CLIENT_ID"
        raise HTTPException(503, f"Missing setting {name}")
    if not target or target[0] == auditor or client == pricing or identities != {target[0]}:
        raise ForbiddenException("Decision class unavailable for this caller")
    if not isinstance(body.input, target[2]):
        raise ForbiddenException("Decision class unavailable for this caller")
    require_dependencies()
    return await decision_runtime.execute(body, caller=target[1])
