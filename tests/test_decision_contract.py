"""Contract with AIuditor #187 and Plane #259."""
import uuid
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from fastapi import HTTPException

from ai_service import decision_runtime
from ai_service.domain.decision_dtos import Decision
from ai_service.infrastructure import decision_policy


@pytest.fixture
def linked():
    return Decision.model_validate({
        "request_id": uuid.uuid4(), "decision_class": "decision.model_review",
        "subject": {"tenant_id": uuid.uuid4(), "task_id": uuid.uuid4()},
        "input": {"prompt_class": "chat", "current_model": "m", "candidates": [
            {"tier": "cheap", "model_id": "m", "provider": "fixture", "locality": "local"},
        ]},
    })


@pytest.mark.asyncio
async def test_reader_uses_subject_tenant(monkeypatch, linked):
    import json

    monkeypatch.setenv("AIUDITOR_URL", "https://auditor.invalid")
    monkeypatch.setenv("AIUDITOR_AI_SERVICE_READER_TOKEN", "fixture-" * 5)
    monkeypatch.delenv("AIUDITOR_AI_SERVICE_READER_TENANT_ID", raising=False)
    with respx.mock as mock:
        route = mock.post("https://auditor.invalid/api/v1/aiuditor/deterministic-policy").mock(
            return_value=httpx.Response(200, json={
                "action": "allow", "permitted_models": ["m"], "avoid_providers": [],
                "locality": {"require_local": False},
            }))
        verdict = await decision_policy.read(linked, linked.input.candidates)
        request = route.calls.last.request
    assert verdict.permitted_models == {"m"}
    assert request.headers["X-Internal-Token"] == "fixture-" * 5
    assert "X-Caller-Tenant-ID" not in request.headers
    assert request.headers["X-Tenant-ID"] == str(linked.subject.tenant_id)
    assert json.loads(request.content)["subject"] == {
        "tenant_id": str(linked.subject.tenant_id), "local_only": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [404, 503])
async def test_missing_binding_never_becomes_background(monkeypatch, linked, code):
    lookup = AsyncMock(side_effect=HTTPException(code))
    monkeypatch.setattr(decision_runtime.plane, "call", lookup)
    policy = AsyncMock()
    monkeypatch.setattr(decision_policy, "read", policy)
    reply = await decision_runtime.execute(linked, caller="conductor")
    assert reply.status == "unavailable" and reply.result is None
    lookup.assert_awaited_once_with(linked.subject.tenant_id, f"decision-tasks/{linked.subject.task_id}",
                                    body={"caller": "conductor"})
    policy.assert_not_awaited()
