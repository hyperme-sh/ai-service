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
