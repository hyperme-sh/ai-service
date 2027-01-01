import json
import uuid
from unittest.mock import AsyncMock

import pytest
from auth_service.deps import get_access_token_claims
from controlplane_api.exceptions import ForbiddenException
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from ai_service import decision_runtime as runtime
from ai_service.infrastructure import decision_policy, review_llm
from ai_service.interfaces.api import internal_decisions, internal_reviews

PATH = "/internal/v1/decisions"
REVIEW = "decision.model_review"


@pytest.fixture
def operation(monkeypatch):
    app = FastAPI()
    app.include_router(internal_decisions.router, prefix="/internal/v1")
    app.include_router(internal_reviews.router, prefix="/internal/v1")
    app.add_exception_handler(ForbiddenException, lambda *_: JSONResponse({}, status_code=403))
    claims = {"azp": "conductor-test"}
    app.dependency_overrides[get_access_token_claims] = lambda: claims
    monkeypatch.setenv("AI_CONDUCTOR_CLIENT_ID", claims["azp"])
    monkeypatch.setenv("AI_INTERNAL_REVIEW_CLIENT_ID", "auditor")
    monkeypatch.delenv("PLANE_SERVICE_URL", raising=False)
    monkeypatch.setenv("HYPERMESH_PLANE_URL", "https://plane.invalid")
    monkeypatch.setenv("PLANE_AI_TOKEN", "fixture")
    monkeypatch.setenv("AIUDITOR_URL", "https://audit.invalid")
    monkeypatch.setenv("AIUDITOR_AI_SERVICE_READER_TOKEN", "fixture")
    tenant = str(uuid.uuid4())
    body = {
        "request_id": str(uuid.uuid4()), "decision_class": REVIEW,
        "subject": {"tenant_id": tenant},
        "input": {"prompt_class": "chat", "current_model": "route", "candidates": [
            {"tier": "standard", "model_id": "route", "provider": "fixture", "locality": "remote"},
        ]},
    }
    return TestClient(app, headers={"X-Tenant-ID": tenant}), claims, body


@pytest.mark.parametrize("identity", ["auditor", "unknown", "pricing", ""])
def test_caller(operation, identity):
    client, claims, body = operation
    claims["azp"] = identity
    assert client.post(PATH, json=body).status_code == 403


def test_scope(operation):
    client, _, body = operation
    for name in ("pricing_advice", "placement_advice"):
        assert client.post(PATH, json=dict(body, decision_class="decision." + name)).status_code == 403
    for key in ("payer", "verdict", "allowed_models"):
        assert client.post(PATH, json={**body, key: "untrusted"}).status_code == 422
    assert client.post(PATH, json=body, headers={"X-Tenant-ID": str(uuid.uuid4())}).status_code == 403


@pytest.fixture
def services(monkeypatch):
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", json.dumps({
        "version": "1",
        "registry": {"decision_capability_floors": {REVIEW: {"routing": 2}}},
        "reviewers": [
            {"model": model, "provider": "fixture", "base_url": "https://fixture.invalid",
             "self_hosted": model == "expensive", "capabilities": {"routing": level}}
            for model, level in [("weak", 1), ("cheap", 2), ("expensive", 3)]
        ],
    }))
    journal = []
    task = {"billing": "hourly", "allowed_models": ["expensive", "route"]}

    async def call(_, path, *, body):
        if path == "model-rates":
            assert "weak" not in body["models"]
            return {"models": {name: {"input_per_million": price, "output_per_million": price}
                               for name, price in [("cheap", 1), ("expensive", 2)]}}
        if path.startswith("decision-tasks/"):
            return task
        journal.append(body)
        if body["action"] == "prepare":
            if any(item["action"] == "finish" for item in journal):
                return {"stage": "complete", "status": "suggested"}
            return {"stage": "prepared"}
        return {"accepted": True}

    verdict = decision_policy.Verdict(action="allow", permitted_models={"route", "cheap", "expensive"},
                                      avoid_providers=set(), locality={"require_local": False})
    completion = AsyncMock(return_value=('{"model_id":"route"}', 12, 4))
    monkeypatch.setattr(runtime.plane, "call", call)
    monkeypatch.setattr(decision_policy, "read", AsyncMock(return_value=verdict))
    monkeypatch.setattr(review_llm, "structured_completion", completion)
    completion.task = task
    return journal, verdict, completion


@pytest.mark.parametrize("linked", [True, False])
def test_suggest_once(operation, services, linked):
    client, _, body = operation
    journal, _, completion = services
    if linked:
        body["subject"]["task_id"] = str(uuid.uuid4())
    assert client.post(PATH, json=body).json()["result"] == {"model_id": "route"}
    replay = client.post(PATH, json=body).json()
    assert replay["replayed"] and "result" not in replay
    completion.assert_awaited_once()
    assert journal[1]["model"] == ("expensive" if linked else "cheap")
    assert journal[2]["hourly_internal"] is linked
    assert journal[2]["outcome"] == "complete"
    assert journal[3]["usage"] == {"input_tokens": 12, "output_tokens": 4}
    assert all("result" not in item and "input" not in item for item in journal)


@pytest.mark.parametrize("status", ["deny", "hold", "no_model"])
def test_no_call(operation, services, status):
    client, _, body = operation
    _, verdict, completion = services
    if status == "no_model":
        verdict.permitted_models = {"route"}
    else:
        verdict.action = status
    assert client.post(PATH, json=body).json()["status"] == status
    completion.assert_not_awaited()


@pytest.mark.parametrize("status", ["timeout", "invalid_output", "refused"])
def test_failed_attempt(operation, services, status):
    client, _, body = operation
    body["subject"]["task_id"] = str(uuid.uuid4())
    journal, _, completion = services
    if status == "invalid_output":
        completion.return_value = ('{"model_id":"outside"}', 5, 2)
    else:
        completion.side_effect = TimeoutError() if status == "timeout" else review_llm.ProviderRefusalError("no")
    assert client.post(PATH, json=body).json()["status"] == status
    assert journal[2]["platform_only"]
    completion.assert_awaited_once()

@pytest.mark.parametrize("billing", ["token", "customer_key"])
def test_task_billing(operation, services, billing):
    client, _, body = operation
    journal, _, completion = services
    body["subject"]["task_id"] = str(uuid.uuid4())
    user = str(uuid.uuid4())
    completion.task.update(billing=billing, user_id=user)
    assert client.post(PATH, json=body).json()["status"] == "suggested"
    assert journal[0]["subject"]["user_id"] == user
    assert not journal[2]["platform_only"] and not journal[2]["hourly_internal"]
    assert journal[2]["customer_key"] == (billing == "customer_key")


@pytest.mark.parametrize("output,expected", [('{"direction":"hold"}', "suggested"),
                                              ('{"current_cents":1}', "invalid_output")])
def test_pricing_advice(operation, services, monkeypatch, output, expected):
    import os

    client, claims, body = operation
    journal, _, completion = services
    name = "decision.pricing_advice"
    policy = json.loads(os.environ["AI_REVIEW_POLICY_JSON"])
    policy["registry"]["decision_capability_floors"][name] = {"routing": 2}
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", json.dumps(policy))
    monkeypatch.setenv("AI_PRICING_CLIENT_ID", "pricing")
    body.update(decision_class=name, input={"pool_id": "a@default", "current_cents": 42, "utilization_bps": 5000})
    assert client.post(PATH, json=body).status_code == 403
    claims["azp"] = "pricing"
    completion.return_value = (output, 7, 3)
    response = client.post(PATH, json=body).json()
    assert response["status"] == expected
    assert ("result" in response) == (expected == "suggested")
    assert journal[2]["caller"] == "pricing" and journal[2]["platform_only"]
    assert "result" not in client.post(PATH, json=body).json()
    completion.assert_awaited_once()


@pytest.mark.parametrize("case", ["single", "pin", "denied", "ineligible", "selection"])
def test_model_selection(operation, services, monkeypatch, case):
    import os

    client, _, body = operation
    journal, verdict, completion = services
    name = "decision.model_selection"
    policy = json.loads(os.environ["AI_REVIEW_POLICY_JSON"])
    policy["registry"]["decision_capability_floors"][name] = {"routing": 4 if case == "pin" else 2}
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", json.dumps(policy))
    body["decision_class"] = name
    body["subject"]["task_id"] = str(uuid.uuid4())
    body["input"]["candidates"].append(dict(body["input"]["candidates"][0], model_id="other"))
    verdict.permitted_models.add("other")
    completion.task["allowed_models"].append("other")
    if case == "single":
        completion.task["capable_models"] = ["route"]
    if case == "denied":
        verdict.action = "deny"
    if case == "ineligible":
        completion.task["capable_models"] = []
    if case == "pin":
        completion.task["performance_pin"] = "expensive"
        completion.return_value = ("{}", 10, 1)
    response = client.post(PATH, json=body).json()
    expected = {"denied": "deny", "pin": "deterministic_fallback", "ineligible": "no_model"}
    assert response["status"] == expected.get(case, "suggested")
    if case in ("single", "selection"):
        assert response["result"] == {"model_id": "route"}
    assert journal[-1]["attempts"] == int(case in ("selection", "pin"))
    assert "result" not in client.post(PATH, json=body).json()
    assert completion.await_count == int(case in ("selection", "pin"))


@pytest.mark.parametrize("ack", [{"accepted": False}, {}, {"accepted": 1}])
def test_admission_required(operation, services, monkeypatch, ack):
    client, _, body = operation
    journal, _, completion = services
    original = runtime.plane.call

    async def decline(tenant, path, *, body):
        reply = await original(tenant, path, body=body)
        return ack if body.get("action") == "begin_attempt" else reply

    monkeypatch.setattr(runtime.plane, "call", decline)
    assert client.post(PATH, json=body).json()["status"] == "unavailable"
    assert [item["action"] for item in journal] == ["prepare", "begin_attempt"]
    completion.assert_not_awaited()


@pytest.mark.parametrize("setting", [
    "AI_CONDUCTOR_CLIENT_ID", "AIUDITOR_AI_SERVICE_READER_TOKEN",
    "AIUDITOR_URL", "HYPERMESH_PLANE_URL", "PLANE_AI_TOKEN",
])
def test_missing_decision_setting(operation, monkeypatch, setting):
    client, _, body = operation
    monkeypatch.delenv(setting)
    execute = AsyncMock()
    monkeypatch.setattr(runtime, "execute", execute)
    response = client.post(PATH, json=body)
    assert response.status_code == 503
    assert setting in response.json()["detail"]
    execute.assert_not_awaited()


def test_missing_pricing_client(operation, monkeypatch):
    client, _, body = operation
    monkeypatch.delenv("AI_PRICING_CLIENT_ID", raising=False)
    body.update(decision_class="decision.pricing_advice",
                input={"pool_id": "a@default", "current_cents": 42, "utilization_bps": 5000})
    response = client.post(PATH, json=body)
    assert response.status_code == 503
    assert "AI_PRICING_CLIENT_ID" in response.json()["detail"]
