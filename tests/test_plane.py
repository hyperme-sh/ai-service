import uuid

import pytest
from ai_service import plane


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


@pytest.mark.asyncio
async def test_plane_model_rates_preserves_detail(monkeypatch, respx_mock):
    from fastapi import HTTPException

    tenant = uuid.uuid4()
    monkeypatch.setenv("PLANE_AI_TOKEN", "fixture")
    monkeypatch.setenv("HYPERMESH_PLANE_URL", "https://plane.invalid")
    route = respx_mock.post(f"https://plane.invalid/api/v1/hypermesh/internal/ai/{tenant}/model-rates")
    route.respond(
        503,
        json={"detail": "model 'missing' has no rate in AI_REVIEW_MODEL_COSTS_JSON and no default entry"},
    )
    with pytest.raises(HTTPException) as exc:
        await plane.call(tenant, "model-rates", body={"models": ["missing"]})
    assert exc.value.status_code == 503
    assert "missing" in str(exc.value.detail)
    assert "AI_REVIEW_MODEL_COSTS_JSON" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_pilot_uses_scoped_grant_and_keeps_purchase_separate(monkeypatch, respx_mock):
    from unittest.mock import Mock
    from fastapi import HTTPException

    tenant = uuid.uuid4()
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    monkeypatch.setenv("PLANE_AI_TOKEN", "retired")
    monkeypatch.setenv("PLANE_AI_PURCHASE_TOKEN", "purchase")
    monkeypatch.setenv("HYPERMESH_PLANE_URL", "https://plane.invalid")
    route = respx_mock.post(f"https://plane.invalid/api/v1/hypermesh/internal/ai/{tenant}/model-rates")
    route.respond(200, json={})

    async def request(*, audience, scopes, request_id, deadline, send):
        assert audience == "plane" and scopes == {"plane.ai"}
        assert uuid.UUID(request_id)
        return await send("scoped", request_id)

    factory = Mock(return_value=Mock(request=request))
    monkeypatch.setattr(plane, "configured_client", factory)
    await plane.call(tenant, "model-rates", body={})
    factory.assert_called_once_with("svc-ai-service", "AI_SERVICE_PRIVATE_KEY")
    headers = route.calls.last.request.headers
    assert headers["Authorization"] == "Bearer scoped"
    assert headers["X-Tenant-ID"] == str(tenant) and headers["X-Request-ID"]
    factory.side_effect = HTTPException(503, "Unavailable")
    with pytest.raises(HTTPException) as error:
        await plane.call(tenant, "model-rates", body={})
    assert error.value.status_code == 503 and len(route.calls) == 1
    await plane.call(tenant, "model-rates", body={}, purchase=True)
    assert route.calls.last.request.headers["Authorization"] == "Bearer purchase"
