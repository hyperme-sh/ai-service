"""Forward verified Marketplace purchases to the Plane entitlement operation."""
import hashlib
import hmac
import os
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from controlplane_events.payloads.purchase_completed import PurchaseCompletedEvent

from ai_service import plane

router = APIRouter()


@router.post("/internal/events")
async def purchase_completed(request: Request):
    token = os.getenv("AI_MARKETPLACE_EVENTS_TOKEN")
    auth = request.headers.getlist("authorization")
    if not token or len(auth) != 1 or not hmac.compare_digest(auth[0].encode(), ("Bearer " + token).encode()):
        raise HTTPException(401, "Marketplace credential required")
    try:
        data = await request.json()
        event_id = str(UUID(data["event_id"]))
        envelope = data["envelope"]
        if (request.headers.getlist("idempotency-key") != [event_id]
                or envelope["service"] != "marketplace-service"
                or envelope["event_type"] != "purchase.completed.v1"):
            raise ValueError
        payload = PurchaseCompletedEvent.model_validate(envelope["payload"])
        if str(payload.tenant_id) != envelope["tenant_id"]:
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(400, "Invalid purchase delivery") from None
    duplicate = False
    if payload.license_key:
        reply = await plane.call(payload.tenant_id, f"entitlements/{payload.buyer_id}/{payload.purchase_id}",
            method="PUT", purchase=True, body={"listing_id": str(payload.listing_id),
            "license_hash": hashlib.sha256(payload.license_key.encode()).hexdigest()})
        if reply.get("accepted") is not True:
            raise HTTPException(503, "Entitlement unavailable")
        duplicate = reply.get("duplicate", False)
    return {"committed": True, "event_id": event_id, "duplicate": duplicate}
