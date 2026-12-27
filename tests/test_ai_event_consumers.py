import hashlib
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ai_service import plane
from ai_service.infrastructure.event_consumers import router


def test_purchase_binding_and_license_hash(monkeypatch):
    tenant, buyer, purchase, listing, event = (str(uuid4()) for _ in range(5))
    payload = dict(tenant_id=tenant, buyer_id=buyer, purchase_id=purchase,
                   listing_id=listing, license_key="fixture")
    envelope = dict(service="marketplace-service", event_type="purchase.completed.v1",
                    tenant_id=tenant, payload=payload)
    body = dict(event_id=event, envelope=envelope)
    app = FastAPI()
    app.include_router(router)
    monkeypatch.setenv("AI_MARKETPLACE_EVENTS_TOKEN", "fixture")
    send = AsyncMock(return_value={"accepted": True})
    monkeypatch.setattr(plane, "call", send)
    with TestClient(app) as client:
        assert client.post("/internal/events", json=body).status_code == 401
        client.headers.update({"authorization": "Bearer fixture", "idempotency-key": event})
        envelope["tenant_id"] = str(uuid4())
        assert client.post("/internal/events", json=body).status_code == 400
        send.assert_not_awaited()
        envelope["tenant_id"] = tenant
        assert client.post("/internal/events", json=body).json()["committed"]
        assert send.await_args.args[1] == f"entitlements/{buyer}/{purchase}"
        assert send.await_args.kwargs["body"]["license_hash"] == hashlib.sha256(b"fixture").hexdigest()
        payload["license_key"] = None
        assert client.post("/internal/events", json=body).status_code == 200
        send.assert_awaited_once()
