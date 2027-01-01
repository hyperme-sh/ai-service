import hashlib
import sys
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from ai_service import plane


@pytest.mark.parametrize("stale_environment", [False, True])
def test_purchase_binding_and_license_hash(monkeypatch, stale_environment):
    for name in ("AZURE_SERVICE_BUS_CONNECTION_STRING", "AZURE_SERVICE_BUS_SUBSCRIPTION"):
        if stale_environment:
            monkeypatch.setenv(name, "unused")
        else:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setitem(sys.modules, "azure.servicebus", None)
    monkeypatch.setenv("AI_MARKETPLACE_EVENTS_TOKEN", "fixture")
    from ai_service.app import create_app

    tenant, buyer, purchase, listing, event = (str(uuid4()) for _ in range(5))
    payload = dict(tenant_id=tenant, buyer_id=buyer, purchase_id=purchase,
                   listing_id=listing, license_key="fixture")
    envelope = dict(service="marketplace-service", event_type="purchase.completed.v1",
                    tenant_id=tenant, payload=payload)
    body = dict(event_id=event, envelope=envelope)
    send = AsyncMock(return_value={"accepted": True})
    monkeypatch.setattr(plane, "call", send)
    with TestClient(create_app()) as client:
        assert client.post("/internal/events", json=body).status_code == 401
        client.headers.update({"authorization": "Bearer fixture", "idempotency-key": event})
        envelope["tenant_id"] = str(uuid4())
        assert client.post("/internal/events", json=body).status_code == 400
        send.assert_not_awaited()
        envelope["tenant_id"] = tenant
        response = client.post("/internal/events", json=body)
        assert response.json() == {"committed": True, "event_id": event, "duplicate": False}
        assert send.await_args.kwargs["purchase"] is True
        assert send.await_args.kwargs["method"] == "PUT"
        assert send.await_args.args[1] == f"entitlements/{buyer}/{purchase}"
        assert send.await_args.kwargs["body"]["license_hash"] == hashlib.sha256(b"fixture").hexdigest()
        send.assert_awaited_once()
        first_call = send.await_args
        send.reset_mock()
        send.return_value = {"accepted": True, "duplicate": True}
        replay = client.post("/internal/events", json=body)
        assert replay.json() == {"committed": True, "event_id": event, "duplicate": True}
        assert send.await_args == first_call

        # A separate purchase without a license needs no entitlement write.
        body["event_id"] = client.headers["idempotency-key"] = str(uuid4())
        payload["purchase_id"] = str(uuid4())
        payload["license_key"] = None
        assert client.post("/internal/events", json=body).status_code == 200
        send.assert_awaited_once()
