"""Installed AI client contracts with a fake Plane and metered model."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException

from ai_service import accounting_runtime as runtime
from ai_service import organization_authority
from ai_service.domain.dtos import InferenceRequest
from ai_service.infrastructure import acl_client, metered_llm

pytestmark = pytest.mark.asyncio


@pytest.fixture
def owner(monkeypatch, respx_mock):
    tenant, actor, operation, organization = (uuid4() for _ in range(4))
    base = "https://plane.invalid"
    monkeypatch.setenv("HYPERMESH_PLANE_URL", base)
    monkeypatch.setenv("PLANE_AI_TOKEN", "fixture")
    monkeypatch.setenv("USER_SCOPED_AUTHORITY_REQUIRED", "1")
    monkeypatch.setattr(runtime.settings, "ai_upstream_base_url", "https://model.invalid")
    authority = AsyncMock(return_value=SimpleNamespace(organization_id=organization))
    monkeypatch.setattr(organization_authority, "billing_context", authority)
    acl = AsyncMock(return_value=True)
    monkeypatch.setattr(acl_client, "enforce_rbac_http", acl)
    state = SimpleNamespace(stage=None, actions=[], fail_finish=False, result=None)

    def plane(request):
        assert request.headers["X-Tenant-ID"] == str(tenant)
        assert request.headers["Authorization"] == "Bearer fixture"
        command = json.loads(request.content)
        action = command["action"]
        state.actions.append(action)
        if action == "read":
            if not state.stage:
                return httpx.Response(404, json={"detail": "not_found"})
            return httpx.Response(200, json={"mode": "org:internal", "organization_id": str(organization)})
        assert command["organization_id"] == str(organization)
        if action == "prepare":
            if state.stage == "running":
                return httpx.Response(409, json={"detail": "conflict"})
            state.stage = state.stage or "reserved"
        elif action == "claim":
            assert state.stage == "reserved"
            state.stage = "running"
        elif action == "measured":
            assert state.stage == "running"
            state.result = {key: command[key] for key in ("input_tokens", "output_tokens", "text")}
            state.result["outcome"] = command.get("outcome", "complete")
            state.stage = "measured"
        else:
            assert action == "finish" and state.stage in ("measured", "complete")
            if state.fail_finish:
                return httpx.Response(503, json={"detail": "unavailable"})
            state.stage = "complete"
            return httpx.Response(200, json={"result": state.result, "accounting_ref": "fixture"})
        return httpx.Response(200, json={"stage": state.stage})

    respx_mock.post(f"{base}/api/v1/hypermesh/internal/ai/{tenant}/accounting-requests/{actor}/{operation}").mock(
        side_effect=plane)

    async def complete(**kwargs):
        await kwargs["on_usage"]("result", 3, 2)

    model = AsyncMock(side_effect=complete)
    monkeypatch.setattr(metered_llm, "completion", model)
    body = InferenceRequest(request_id=operation, prompt="hello", model="fixture", max_tokens=8)

    async def invoke():
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(accounting=runtime.configured())),
                                  headers={"authorization": "Bearer user"})
        return await runtime.execute(request, body, tenant, actor)

    return SimpleNamespace(invoke=invoke, model=model, state=state, acl=acl, authority=authority)


@pytest.mark.parametrize("interrupt", [False, True])
async def test_inference_replay_commits_measured_tokens(owner, interrupt):
    if interrupt:
        owner.state.fail_finish = True
        with pytest.raises(HTTPException) as error:
            await owner.invoke()
        assert error.value.status_code == 503
        owner.state.fail_finish = False
    first = await owner.invoke()
    assert first == await owner.invoke()
    assert first.quantity == {"amount": 5, "unit": "tokens"}
    assert owner.state.actions.count("measured") == 1
    owner.model.assert_awaited_once()


async def test_unmeasured_stream_cannot_reexecute(owner):
    owner.model.side_effect = httpx.ReadTimeout("fixture")
    for expected in (502, 409):
        with pytest.raises(HTTPException) as error:
            await owner.invoke()
        assert error.value.status_code == expected
    assert owner.state.stage == "running"
    owner.model.assert_awaited_once()


async def test_model_authorization_and_organization_switch(owner):
    owner.acl.return_value = False
    with pytest.raises(HTTPException) as denied:
        await owner.invoke()
    assert denied.value.status_code == 403
    assert not owner.state.actions
    owner.acl.return_value = True
    await owner.invoke()
    owner.authority.return_value = SimpleNamespace(organization_id=uuid4())
    with pytest.raises(HTTPException) as switched:
        await owner.invoke()
    assert switched.value.status_code == 403
    owner.authority.side_effect = HTTPException(403, "Revoked")
    with pytest.raises(HTTPException) as revoked:
        await owner.invoke()
    assert revoked.value.status_code == 403
    owner.model.assert_awaited_once()
