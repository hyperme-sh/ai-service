import uuid
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from ai_service import outbox, plane


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", ["wrong", "pending", "success"])
async def test_acknowledgement_requires_a_committed_matching_event(monkeypatch, respx_mock, receipt):
    tenant, event = uuid.uuid4(), str(uuid.uuid4())
    item = {"event_id": event, "envelope": {
        "service": "ai-service", "tenant_id": str(tenant), "event_type": "tokens.used.v1"}}
    call = AsyncMock(return_value={"items": [item]})
    monkeypatch.setattr(plane, "call", call)
    monkeypatch.setenv("EVENTS_URL", "https://events.invalid")
    monkeypatch.setenv("AI_EVENTS_TOKEN", "fixture")
    route = respx_mock.post("https://events.invalid/events").respond(
        200, json={"event_id": "other" if receipt == "wrong" else event, "committed": receipt != "pending"})
    if receipt == "success":
        await outbox.deliver(tenant)
        call.assert_awaited_with(tenant, f"outbox/{event}/ack", body={})
    else:
        with pytest.raises(HTTPException):
            await outbox.deliver(tenant)
        assert call.await_count == 1
    assert route.calls.last.request.headers["Idempotency-Key"] == event


@pytest.mark.asyncio
async def test_plane_read_and_claim_are_subject_scoped(monkeypatch, respx_mock):
    from controlplane_accounting import AccountingError, Scope
    tenant, actor, operation = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    scope = Scope(str(tenant), str(actor))
    monkeypatch.setenv("PLANE_AI_TOKEN", "fixture")
    monkeypatch.setenv("HYPERMESH_PLANE_URL", "https://plane.invalid")
    route = respx_mock.post(f"https://plane.invalid/api/v1/hypermesh/internal/ai/{tenant}/accounting-requests/{actor}/{operation}")
    route.respond(404, json={"detail": "not_found"})
    with pytest.raises(AccountingError, match="not_found"):
        await plane.PlaneAccounting().read(scope, operation)
    route.respond(422, json={"detail": "quota_exceeded"})
    with pytest.raises(AccountingError, match="quota_exceeded"):
        await plane.PlaneAccounting().prepare(scope, operation)
    route.respond(200, json={"stage": "reserved"})
    with pytest.raises(AccountingError, match="conflict"):
        await plane.PlaneAccounting().claim(scope, operation)
    assert route.calls.last.request.headers["X-Tenant-ID"] == str(tenant)
