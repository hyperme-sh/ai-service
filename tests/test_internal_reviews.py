"""Contract tests for POST /internal/v1/reviews."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from fastapi import FastAPI, status
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from controlplane_api.exceptions import ForbiddenException

from ai_service.domain.review_dtos import ReviewFinding, ReviewResult
from ai_service.infrastructure import review_config, review_llm
from ai_service import review_runtime
from auth_service.deps import get_access_token_claims
from ai_service.interfaces.api import internal_reviews
from ai_service import review_plane


def _policy_json() -> str:
    return json.dumps(
        {
            "version": "test-1",
            "funding": {"enabled": True},
            "reviewers": [
                {
                    "model": "review-model",
                    "provider": "fixture",
                    "base_url": "http://review-llm.invalid/v1",
                    "moderation_permitted": True,
                    "local_only": False,
                    "attempt_timeout_seconds": 5,
                }
            ],
        }
    )


def _review_body(**overrides):
    request_id = overrides.pop("request_id", uuid.uuid4())
    input_payload = overrides.pop(
        "input",
        {"review_input": {"triggered": [], "segments": [{"role": "user", "text": "hello"}]}},
    )
    payload = {
        "request_id": str(request_id),
        "review_class": "aiuditor.review",
        "subject": {"tenant_id": str(overrides.pop("tenant_id", uuid.uuid4()))},
        "input": input_payload,
    }
    payload.update(overrides)
    return payload


def _fingerprint_for_body(body: dict) -> str:
    material = json.dumps(body["input"], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()


@pytest.fixture
def review_app(monkeypatch):
    monkeypatch.setenv("AI_INTERNAL_REVIEW_CLIENT_ID", "aiuditor-service")
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", _policy_json())
    monkeypatch.setenv("HYPERMESH_PLANE_URL", "http://plane.invalid")
    monkeypatch.setenv("PLANE_AI_TOKEN", "fixture")
    app = FastAPI()

    @app.exception_handler(ForbiddenException)
    async def _forbidden(_request, exc: ForbiddenException) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_403_FORBIDDEN, content={"error": exc.message})

    app.include_router(internal_reviews.router, prefix="/internal/v1")

    async def _claims():
        return {"azp": "aiuditor-service"}

    app.dependency_overrides[get_access_token_claims] = _claims
    return app


@pytest.fixture
def plane_review_route(respx_mock, review_app):
    tenant = uuid.uuid4()
    state = {
        "stage": None,
        "attempts": 0,
        "input_fingerprint": None,
        "complete": None,
        "finish_payloads": [],
        "begin_platform_only": [],
    }

    def handler(request):
        data = json.loads(request.content)
        action = data["action"]
        if action == "read":
            if state["complete"]:
                return httpx.Response(200, json=state["complete"])
            if state["stage"]:
                row = {
                    "stage": state["stage"],
                    "attempts_started": state["attempts"],
                    "input_fingerprint": state["input_fingerprint"],
                }
                return httpx.Response(200, json=row)
            return httpx.Response(404, json={"detail": "not_found"})
        if action == "prepare":
            if state["input_fingerprint"] and state["input_fingerprint"] != data["input_fingerprint"]:
                return httpx.Response(409, json={"detail": "input_conflict"})
            state["input_fingerprint"] = data["input_fingerprint"]
            state["stage"] = "prepared"
            return httpx.Response(200, json={"stage": "prepared", "input_fingerprint": state["input_fingerprint"]})
        if action == "begin_attempt":
            state["attempts"] = data["attempt"]
            state["stage"] = "running"
            state["begin_platform_only"].append(data.get("platform_only"))
            state.setdefault("begin_models", []).append(data.get("model"))
            return httpx.Response(200, json={"accepted": True})
        if action == "measured":
            tokens = int(data.get("input_tokens") or 0) + int(data.get("output_tokens") or 0)
            cost = Decimal("0.00042") if data.get("outcome") == "complete" else Decimal("0.00001") * tokens
            return httpx.Response(
                200,
                json={
                    "cost_usd": str(cost),
                    "platform_only": data.get("platform_only", False),
                },
            )
        if action == "finish":
            assert "result" not in data
            state["finish_payloads"].append(data)
            state["stage"] = "complete"
            row = {
                "stage": "complete",
                "input_fingerprint": state["input_fingerprint"],
                "status": data["status"],
                "reason": data.get("reason"),
                "attempts": data["attempts"],
                "model_used": data.get("model_used"),
                "usage": data["usage"],
            }
            state["complete"] = row
            return httpx.Response(200, json=row)
        return httpx.Response(400, json={"detail": "unknown"})

    def rates_handler(request):
        body = json.loads(request.content)
        models = body.get("models") or []
        unset = getattr(rates_handler, "unset_models", set())
        payload = {}
        for model in models:
            if model in unset:
                return httpx.Response(
                    503,
                    json={
                        "detail": (
                            f"model {model!r} has no rate in AI_REVIEW_MODEL_COSTS_JSON and no default entry"
                        ),
                    },
                )
            payload[model] = {
                "input_per_million": "3",
                "output_per_million": "4",
                "complete_flat_usd": "0",
                "via_default": False,
            }
        return httpx.Response(200, json={"models": payload})

    respx_mock.post(url__regex=r"http://plane\.invalid/.*/review-requests/.*").mock(side_effect=handler)
    respx_mock.post(url__regex=r"http://plane\.invalid/.*/model-rates").mock(side_effect=rates_handler)
    return tenant, state


def test_rejects_non_aiuditor_identity(review_app, plane_review_route):
    tenant, _state = plane_review_route
    body = _review_body(tenant_id=tenant)

    async def _other():
        return {"azp": "other"}

    review_app.dependency_overrides[get_access_token_claims] = _other
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert response.status_code == 403


def test_missing_review_input_returns_422(review_app, plane_review_route):
    tenant, _state = plane_review_route
    body = _review_body(tenant_id=tenant, input={"not_review": True})
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert response.status_code == 422


def test_successful_review_returns_decided(monkeypatch, review_app, plane_review_route):
    tenant, state = plane_review_route
    findings = ReviewResult(findings=[ReviewFinding(category="destructive_action", decision="flag")])
    monkeypatch.setattr(
        review_runtime,
        "review_completion",
        AsyncMock(return_value=(findings, 100, 20)),
    )
    body = _review_body(
        tenant_id=tenant,
        input={
            "review_input": {
                "triggered": ["destructive_action"],
                "segments": [{"role": "user", "text": "hello"}],
            }
        },
    )
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "decided"
    assert data["attempts"] == 1
    assert data["result"]["findings"][0]["decision"] == "flag"
    assert data["usage"]["input_tokens"] == 100
    assert Decimal(data["usage"]["cost_usd"]) == Decimal("0.00042")
    assert state["begin_platform_only"] == [False]
    assert state.get("begin_models") == ["review-model"]


def test_request_id_conflict_returns_409(monkeypatch, review_app, plane_review_route):
    tenant, state = plane_review_route
    request_id = uuid.uuid4()
    state["input_fingerprint"] = "other"
    state["stage"] = "prepared"
    body = _review_body(tenant_id=tenant, request_id=request_id)
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert response.status_code == 409


def test_completed_replay_same_input_returns_metadata_without_result(monkeypatch, review_app, plane_review_route):
    tenant, state = plane_review_route
    body = _review_body(tenant_id=tenant)
    fp = _fingerprint_for_body(body)
    state["complete"] = {
        "stage": "complete",
        "input_fingerprint": fp,
        "status": "decided",
        "attempts": 1,
        "model_used": "review-model",
        "usage": {"input_tokens": 9, "output_tokens": 3, "cost_usd": "0.00042"},
    }
    mock = AsyncMock()
    monkeypatch.setattr(review_runtime, "review_completion", mock)
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "decided"
    assert data["result"] is None
    assert data["usage"]["input_tokens"] == 9
    mock.assert_not_awaited()


def test_completed_replay_different_input_returns_409(review_app, plane_review_route):
    tenant, state = plane_review_route
    body = _review_body(tenant_id=tenant)
    state["complete"] = {
        "stage": "complete",
        "input_fingerprint": "stale-fingerprint",
        "status": "decided",
        "attempts": 1,
        "usage": {"input_tokens": 1, "output_tokens": 1, "cost_usd": "0"},
    }
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert response.status_code == 409


def test_in_progress_replay_returns_409(review_app, plane_review_route):
    tenant, state = plane_review_route
    body = _review_body(tenant_id=tenant)
    state["stage"] = "running"
    state["input_fingerprint"] = _fingerprint_for_body(body)
    state["attempts"] = 1
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert response.status_code == 409


def test_provider_refusal_without_retry(monkeypatch, review_app, plane_review_route):
    tenant, _state = plane_review_route
    monkeypatch.setattr(
        review_runtime,
        "review_completion",
        AsyncMock(side_effect=review_llm.ProviderRefusalError("policy", input_tokens=4, output_tokens=0)),
    )
    body = _review_body(tenant_id=tenant)
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert response.json()["status"] == "refused"
    assert review_runtime.review_completion.await_count == 1


def test_retry_once_then_decided(monkeypatch, review_app, plane_review_route):
    tenant, state = plane_review_route
    findings = ReviewResult(findings=[])
    calls = [
        review_llm.ReviewOutputError("timeout"),
        (findings, 50, 10),
    ]

    async def _side_effect(**_kwargs):
        item = calls.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(review_runtime, "review_completion", AsyncMock(side_effect=_side_effect))
    deadline = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
    body = _review_body(tenant_id=tenant, deadline_at=deadline)
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    data = response.json()
    assert data["status"] == "decided"
    assert data["attempts"] == 2
    assert review_runtime.review_completion.await_count == 2


def test_invalid_schema_retries_then_unavailable(monkeypatch, review_app, plane_review_route):
    tenant, _state = plane_review_route
    errors = [
        review_llm.ReviewOutputError("invalid_finding_schema", input_tokens=30, output_tokens=2),
        review_llm.ReviewOutputError("invalid_finding_schema", input_tokens=5, output_tokens=1),
    ]
    monkeypatch.setattr(review_runtime, "review_completion", AsyncMock(side_effect=errors))
    deadline = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
    body = _review_body(tenant_id=tenant, deadline_at=deadline)
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    data = response.json()
    assert data["status"] == "unavailable"
    assert review_runtime.review_completion.await_count == 2
    assert data["usage"]["input_tokens"] == 35
    assert Decimal(data["usage"]["cost_usd"]) > 0


def test_refusal_after_failed_attempt_aggregates_usage(monkeypatch, review_app, plane_review_route):
    tenant, _state = plane_review_route
    sequence = [
        review_llm.ReviewOutputError("invalid_json", input_tokens=10, output_tokens=2),
        review_llm.ProviderRefusalError("policy", input_tokens=5, output_tokens=1),
    ]

    async def _side_effect(**_kwargs):
        item = sequence.pop(0)
        raise item

    monkeypatch.setattr(review_runtime, "review_completion", AsyncMock(side_effect=_side_effect))
    deadline = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
    body = _review_body(tenant_id=tenant, deadline_at=deadline)
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    data = response.json()
    assert data["status"] == "refused"
    assert data["usage"]["input_tokens"] == 15
    assert data["usage"]["output_tokens"] == 3
    assert Decimal(data["usage"]["cost_usd"]) > 0


def test_internal_evaluation_begin_attempt_platform_only(monkeypatch, review_app, plane_review_route):
    tenant, state = plane_review_route
    monkeypatch.setattr(
        review_runtime,
        "review_completion",
        AsyncMock(return_value=(ReviewResult(findings=[]), 10, 5)),
    )
    body = _review_body(tenant_id=tenant, review_class="aiuditor.internal_evaluation")
    with TestClient(review_app) as client:
        client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert state["begin_platform_only"] == [True]


def test_internal_evaluation_zero_customer_cost(monkeypatch, review_app, plane_review_route):
    tenant, _state = plane_review_route
    monkeypatch.setattr(
        review_runtime,
        "review_completion",
        AsyncMock(return_value=(ReviewResult(findings=[]), 10, 5)),
    )
    body = _review_body(tenant_id=tenant, review_class="aiuditor.internal_evaluation")
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    data = response.json()
    assert data["status"] == "decided"
    assert Decimal(data["usage"]["cost_usd"]) == 0


def test_no_qualifying_reviewer_deterministic_only(monkeypatch, review_app, plane_review_route):
    tenant, _state = plane_review_route
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", json.dumps({"version": "x", "reviewers": []}))
    body = _review_body(tenant_id=tenant)
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert response.json()["status"] == "deterministic_only"
    assert response.json()["reason"] == "no_qualifying_reviewer"


def test_local_only_requires_local_reviewer(monkeypatch, review_app, plane_review_route):
    tenant, _state = plane_review_route
    body = _review_body(tenant_id=tenant)
    body["subject"]["local_only"] = True
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert response.json()["reason"] == "no_qualifying_model"


def test_funding_exhausted_from_plane(monkeypatch, review_app, plane_review_route):
    tenant, _state = plane_review_route

    async def _prepare(*_a, **_k):
        raise review_plane.ReviewPlaneError("review_funding_exhausted")

    monkeypatch.setattr(review_plane, "prepare", _prepare)
    body = _review_body(tenant_id=tenant)
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert response.json()["status"] == "deterministic_only"
    assert response.json()["reason"] == "review_funding_exhausted"


def _registry_policy() -> str:
    return json.dumps(
        {
            "version": "registry-1",
            "funding": {"enabled": True},
            "registry": {
                "aiuditor_capability_floor": {"reasoning": 2},
                "estimated_input_tokens": 2200,
                "estimated_output_tokens": 150,
            },
            "reviewers": [
                {
                    "model": "review-model",
                    "provider": "fixture",
                    "base_url": "http://review-llm.invalid/v1",
                    "moderation_permitted": True,
                    "capabilities": {"reasoning": 3},
                    "latency_ms": 300,
                },
                {
                    "model": "expensive-model",
                    "provider": "fixture",
                    "base_url": "http://expensive.invalid/v1",
                    "moderation_permitted": True,
                    "capabilities": {"reasoning": 4},
                    "latency_ms": 100,
                },
            ],
        }
    )


def test_registry_selects_cheaper_model(monkeypatch, review_app, plane_review_route, respx_mock):
    tenant, state = plane_review_route
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", _registry_policy())

    def rates_handler(request):
        body = json.loads(request.content)
        models = {}
        for model in body.get("models") or []:
            if model == "review-model":
                models[model] = {
                    "input_per_million": "1",
                    "output_per_million": "1",
                    "complete_flat_usd": "0",
                    "via_default": False,
                }
            else:
                models[model] = {
                    "input_per_million": "9",
                    "output_per_million": "9",
                    "complete_flat_usd": "0",
                    "via_default": False,
                }
        return httpx.Response(200, json={"models": models})

    respx_mock.post(url__regex=r"http://plane\.invalid/.*/model-rates").mock(side_effect=rates_handler)
    monkeypatch.setattr(
        review_runtime,
        "review_completion",
        AsyncMock(return_value=(ReviewResult(findings=[]), 10, 5)),
    )
    body = _review_body(tenant_id=tenant)
    with TestClient(review_app) as client:
        client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert state["finish_payloads"][-1]["model_used"] == "review-model"


def test_second_begin_attempt_503_finishes_unavailable(monkeypatch, review_app, plane_review_route):
    tenant, state = plane_review_route
    request_id = uuid.uuid4()
    real_begin = review_plane.begin_attempt

    async def _begin(**kwargs):
        if kwargs.get("attempt") == 2:
            raise review_plane.ReviewPlaneError(
                "unavailable",
                status_code=503,
                detail="AI_REVIEW_MODEL_COSTS_JSON is not configured",
            )
        return await real_begin(**kwargs)

    monkeypatch.setattr(review_plane, "begin_attempt", _begin)
    monkeypatch.setattr(
        review_runtime,
        "review_completion",
        AsyncMock(side_effect=review_llm.ReviewOutputError("invalid_json", input_tokens=12, output_tokens=3)),
    )
    deadline = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
    body = _review_body(tenant_id=tenant, request_id=request_id, deadline_at=deadline)
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
        replay = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    data = response.json()
    assert data["status"] == "unavailable"
    assert data["attempts"] == 1
    assert data["usage"]["input_tokens"] == 12
    assert data["usage"]["output_tokens"] == 3
    assert state["finish_payloads"][-1]["attempts"] == 1
    assert replay.status_code == 200
    assert replay.json()["status"] == "unavailable"
    assert state["stage"] == "complete"


@pytest.mark.parametrize("first_failure_code", ["timeout", "upstream_500"])
def test_second_begin_attempt_503_after_zero_usage_first_failure(
    monkeypatch, review_app, plane_review_route, first_failure_code
):
    tenant, state = plane_review_route
    request_id = uuid.uuid4()
    real_begin = review_plane.begin_attempt

    async def _begin(**kwargs):
        if kwargs.get("attempt") == 2:
            raise review_plane.ReviewPlaneError(
                "unavailable",
                status_code=503,
                detail="AI_REVIEW_MODEL_COSTS_JSON is not configured",
            )
        return await real_begin(**kwargs)

    monkeypatch.setattr(review_plane, "begin_attempt", _begin)
    monkeypatch.setattr(
        review_runtime,
        "review_completion",
        AsyncMock(side_effect=review_llm.ReviewOutputError(first_failure_code)),
    )
    deadline = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
    body = _review_body(tenant_id=tenant, request_id=request_id, deadline_at=deadline)
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
        replay = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    data = response.json()
    assert data["status"] == "unavailable"
    assert data["attempts"] == 1
    assert data["usage"]["input_tokens"] == 0
    assert data["usage"]["output_tokens"] == 0
    assert replay.status_code == 200
    assert replay.json()["status"] == "unavailable"
    assert state["stage"] == "complete"


def test_legacy_prepared_retry_honors_plane_funding_disable(monkeypatch, review_app, plane_review_route):
    tenant, state = plane_review_route
    body = _review_body(tenant_id=tenant)
    fingerprint = _fingerprint_for_body(body)
    state["stage"] = "prepared"
    state["input_fingerprint"] = fingerprint
    state["attempts"] = 0

    async def _prepare(*_a, **_k):
        raise review_plane.ReviewPlaneError("review_funding_exhausted")

    mock_completion = AsyncMock()
    monkeypatch.setattr(review_plane, "prepare", _prepare)
    monkeypatch.setattr(review_runtime, "review_completion", mock_completion)
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "deterministic_only"
    assert data["reason"] == "review_funding_exhausted"
    mock_completion.assert_not_awaited()


def test_prepared_retry_honors_plane_funding_disable(monkeypatch, review_app, plane_review_route, respx_mock):
    tenant, state = plane_review_route
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", _registry_policy())
    body = _review_body(tenant_id=tenant)
    fingerprint = _fingerprint_for_body(body)
    state["stage"] = "prepared"
    state["input_fingerprint"] = fingerprint
    state["attempts"] = 0
    async def _prepare(*_a, **_k):
        raise review_plane.ReviewPlaneError("review_funding_exhausted")

    mock_completion = AsyncMock()
    monkeypatch.setattr(review_plane, "prepare", _prepare)
    monkeypatch.setattr(review_runtime, "review_completion", mock_completion)

    def rates_handler(_request):
        return httpx.Response(
            200,
            json={
                "models": {
                    "review-model": {
                        "input_per_million": "1",
                        "output_per_million": "1",
                        "complete_flat_usd": "0",
                        "via_default": False,
                    }
                }
            },
        )

    respx_mock.post(url__regex=r"http://plane\.invalid/.*/model-rates").mock(side_effect=rates_handler)
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "deterministic_only"
    assert data["reason"] == "review_funding_exhausted"
    mock_completion.assert_not_awaited()


def test_plane_funding_exhausted_before_rate_lookup_rules_only(monkeypatch, review_app, plane_review_route):
    tenant, _state = plane_review_route
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", _registry_policy())
    rates = AsyncMock(side_effect=AssertionError("model rates must not run when Plane funding is exhausted"))

    async def _prepare(*_a, **_k):
        raise review_plane.ReviewPlaneError("review_funding_exhausted")

    monkeypatch.setattr(review_plane, "lookup_model_rates", rates)
    monkeypatch.setattr(review_plane, "prepare", _prepare)
    body = _review_body(tenant_id=tenant)
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "deterministic_only"
    assert data["reason"] == "review_funding_exhausted"
    rates.assert_not_awaited()


def test_registry_rate_lookup_503_then_retry_completes(monkeypatch, review_app, plane_review_route, respx_mock):
    tenant, state = plane_review_route
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", _registry_policy())
    request_id = uuid.uuid4()
    calls = {"rates": 0}

    def rates_handler(request):
        calls["rates"] += 1
        if calls["rates"] == 1:
            return httpx.Response(
                503,
                json={"detail": "AI_REVIEW_MODEL_COSTS_JSON is not configured"},
            )
        body = json.loads(request.content)
        models = {
            model: {
                "input_per_million": "1",
                "output_per_million": "1",
                "complete_flat_usd": "0",
                "via_default": False,
            }
            for model in body.get("models") or []
        }
        return httpx.Response(200, json={"models": models})

    respx_mock.post(url__regex=r"http://plane\.invalid/.*/model-rates").mock(side_effect=rates_handler)
    monkeypatch.setattr(
        review_runtime,
        "review_completion",
        AsyncMock(return_value=(ReviewResult(findings=[]), 10, 5)),
    )
    body = _review_body(tenant_id=tenant, request_id=request_id)
    with TestClient(review_app) as client:
        first = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
        assert first.status_code == 503
        assert state.get("stage") == "prepared"
        assert state.get("attempts") == 0
        second = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert second.status_code == 200
    assert second.json()["status"] == "decided"


def test_prepared_without_attempt_allows_retry(monkeypatch, review_app, plane_review_route):
    tenant, state = plane_review_route
    body = _review_body(tenant_id=tenant)
    fingerprint = _fingerprint_for_body(body)
    state["stage"] = "prepared"
    state["input_fingerprint"] = fingerprint
    state["attempts"] = 0
    monkeypatch.setattr(
        review_runtime,
        "review_completion",
        AsyncMock(return_value=(ReviewResult(findings=[]), 10, 5)),
    )
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert response.status_code == 200
    assert response.json()["status"] == "decided"


def _assert_registry_error(monkeypatch, review_app, tenant, *details):
    completion = AsyncMock()
    monkeypatch.setattr(review_runtime, "review_completion", completion)
    body = _review_body(tenant_id=tenant)
    with TestClient(review_app) as client:
        response = client.post(
            "/internal/v1/reviews",
            json=body,
            headers={"Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"]},
        )
    assert response.status_code == 503
    for detail in details:
        assert detail in response.json()["detail"]
    completion.assert_not_awaited()


def test_all_unrated_models_named(monkeypatch, review_app, plane_review_route, respx_mock):
    tenant, _ = plane_review_route
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", _registry_policy())

    def unrated(request):
        model = json.loads(request.content)["models"][0]
        return httpx.Response(503, json={"detail": f"model '{model}' has no rate in AI_REVIEW_MODEL_COSTS_JSON"})

    respx_mock.post(url__regex=r"http://plane\.invalid/.*/model-rates").mock(side_effect=unrated)
    _assert_registry_error(
        monkeypatch, review_app, tenant, "AI_REVIEW_MODEL_COSTS_JSON", "review-model", "expensive-model"
    )


@pytest.mark.parametrize("registry", [
    None, [], {"unknown": 1}, {"estimated_input_tokens": True}, {"estimated_output_tokens": -1},
    {"decision_capability_floors": {"decision.model_review": []}},
    {"aiuditor_capability_floor": {"reasoning": "high"}},
])
def test_invalid_registry(monkeypatch, review_app, plane_review_route, registry):
    tenant, _ = plane_review_route
    policy = json.loads(_registry_policy())
    policy["registry"] = registry
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", json.dumps(policy))
    _assert_registry_error(monkeypatch, review_app, tenant, "AI_REVIEW_POLICY_JSON", "registry")


@pytest.mark.parametrize(("payload", "detail"), [
    ([], "expected an object"),
    ({}, "models"),
    ({"models": []}, "models"),
    ({"models": {}}, "review-model"),
    ({"models": {"unknown": {}}}, "unknown"),
    ({"models": {"review-model": None}}, "review-model"),
    ({"models": {"review-model": {"via_default": 1}}}, "via_default"),
    ({"models": {"review-model": {"via_default": False}}}, "input_per_million"),
    ({"models": {"review-model": {"via_default": True, "input_per_million": 1}}}, "decimal string"),
    ({"models": {"review-model": {"via_default": True, "input_per_million": "NaN"}}}, "finite"),
    ({"models": {"review-model": {"via_default": True, "input_per_million": "oops"}}}, "decimal"),
])
def test_malformed_rates(monkeypatch, review_app, plane_review_route, respx_mock, payload, detail):
    tenant, _ = plane_review_route
    policy = json.loads(_registry_policy())
    policy["reviewers"].pop()
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", json.dumps(policy))
    respx_mock.post(url__regex=r"http://plane\.invalid/.*/model-rates").respond(200, json=payload)
    _assert_registry_error(monkeypatch, review_app, tenant, "model-rates", detail)


def test_select_reviewer_skips_without_moderation_flag():
    policy = review_config.load_review_policy()
    policy = review_config.ReviewPolicy(
        version=policy.version,
        funding_enabled=True,
        reviewers=(
            review_config.ReviewerEndpoint(
                model="m",
                provider="p",
                base_url="http://x",
                api_key="",
                moderation_permitted=False,
                local_only=False,
                max_output_tokens=10,
                attempt_timeout_seconds=1,
            ),
        ),
        system_prompt="s",
        prompts_by_version={},
    )
    assert review_config.select_reviewer(policy, local_only=False) is None


@pytest.mark.asyncio
@respx.mock
async def test_http_200_message_refusal_is_refused(monkeypatch):
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", _policy_json())
    reviewer = review_config.load_review_policy().reviewers[0]
    respx.post("http://review-llm.invalid/v1/chat/completions").respond(
        200,
        json={
            "choices": [{"finish_reason": "stop", "message": {"refusal": "policy", "content": None}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 0},
        },
    )
    with pytest.raises(review_llm.ProviderRefusalError):
        await review_llm.review_completion(
            reviewer=reviewer,
            system_prompt="test",
            review_input={"segments": []},
        )


@pytest.mark.asyncio
@respx.mock
async def test_invalid_usage_field_raises_review_output_error(monkeypatch):
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", _policy_json())
    reviewer = review_config.load_review_policy().reviewers[0]
    respx.post("http://review-llm.invalid/v1/chat/completions").respond(
        200,
        json={
            "usage": ["not", "an", "object"],
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": json.dumps({"findings": []})},
                }
            ],
        },
    )
    with pytest.raises(review_llm.ReviewOutputError) as error:
        await review_llm.review_completion(
            reviewer=reviewer,
            system_prompt="test",
            review_input={"triggered": [], "segments": []},
        )
    assert error.value.args[0] == "invalid_usage"


@pytest.mark.asyncio
@respx.mock
async def test_incomplete_findings_coverage_raises(monkeypatch):
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", _policy_json())
    reviewer = review_config.load_review_policy().reviewers[0]
    respx.post("http://review-llm.invalid/v1/chat/completions").respond(
        200,
        json={
            "usage": {"prompt_tokens": 3, "completion_tokens": 1},
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": json.dumps({"findings": []})},
                }
            ],
        },
    )
    with pytest.raises(review_llm.ReviewOutputError) as error:
        await review_llm.review_completion(
            reviewer=reviewer,
            system_prompt="test",
            review_input={"triggered": ["destructive_action"], "segments": []},
        )
    assert error.value.args[0] == "invalid_finding_coverage"
    assert error.value.input_tokens == 3


@pytest.mark.asyncio
@respx.mock
async def test_malformed_upstream_retries_as_invalid(monkeypatch):
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", _policy_json())
    reviewer = review_config.load_review_policy().reviewers[0]
    respx.post("http://review-llm.invalid/v1/chat/completions").respond(
        200,
        json={"usage": {"prompt_tokens": 7, "completion_tokens": 1}},
    )
    with pytest.raises(review_llm.ReviewOutputError) as error:
        await review_llm.review_completion(
            reviewer=reviewer,
            system_prompt="test",
            review_input={"segments": []},
        )
    assert error.value.args[0] == "invalid_upstream"
    assert error.value.input_tokens == 7

_RULING = dict(category="destructive_action", decision="flag", severity="medium",
               reason_id="DA.BULK_DELETE", confidence=82)


def _role_policy(monkeypatch, **settings):
    policy = json.loads(_policy_json())
    policy["prompts"] = {}
    for role in ("lab", "consult"):
        policy["prompts"][role] = f"configured {role}"
        entry = dict(model=role, reviewer_role=role, prompt_version=role,
                     base_url=f"http://{role}.invalid/v1", self_hosted=role == "lab",
                     moderation_permitted=True, max_output_tokens=500)
        entry.update(settings)
        policy["reviewers"].append(entry)
    monkeypatch.setenv("AI_REVIEW_POLICY_JSON", json.dumps(policy))


def _post_role(client, body):
    return client.post("/internal/v1/reviews", json=body, headers={
        "Authorization": "Bearer x", "X-Tenant-ID": body["subject"]["tenant_id"],
    })


@pytest.mark.parametrize("role,shadow", [("lab", False), ("consult", True)])
def test_isolated_role_session_and_replay(
    review_app, plane_review_route, monkeypatch, respx_mock, role, shadow,
):
    tenant, state = plane_review_route
    _role_policy(monkeypatch)
    body = _review_body(tenant_id=tenant, reviewer_role=role)
    if shadow:
        body["review_class"] = "aiuditor.internal_evaluation"
    body["input"]["prompt_version"] = "consult" if role == "lab" else "lab"
    body["input"]["review_input"]["triggered"] = ["destructive_action"]
    result = {"rulings": [_RULING], "conversation": "rising"}
    route = respx_mock.post(f"http://{role}.invalid/v1/chat/completions").respond(200, json={
        "usage": {"prompt_tokens": 40, "completion_tokens": 30},
        "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}],
    })
    with TestClient(review_app) as client:
        response = _post_role(client, body).json()
        assert response["status"] == "decided"
        assert response["result"]["rulings"] == [_RULING]
        assert response["result"]["conversation"] == "rising"
        assert _post_role(client, body).json().get("result") is None
        body["reviewer_role"] = body["input"]["prompt_version"]
        assert _post_role(client, body).status_code == 409
    assert state["begin_models"] == [role]
    assert state["begin_platform_only"] == [shadow]
    assert route.call_count == 1
    sent = json.loads(route.calls[0].request.content)
    assert sent["messages"][0]["content"] == f"configured {role}"
    assert sent["max_tokens"] == 256


@pytest.mark.parametrize("role", ["lab", "consult"])
def test_remote_roles_excluded_for_local_only(review_app, plane_review_route, monkeypatch, role):
    tenant, state = plane_review_route
    _role_policy(monkeypatch)
    body = _review_body(tenant_id=tenant, reviewer_role=role)
    body["subject"]["local_only"] = True
    with TestClient(review_app) as client:
        assert _post_role(client, body).json()["status"] == "deterministic_only"
    assert state["attempts"] == 0


@pytest.mark.parametrize("code,expected", [(503, "deterministic_only"), (200, "unavailable")])
def test_lab_failure_no_second_call(review_app, plane_review_route, monkeypatch, respx_mock, code, expected):
    tenant, state = plane_review_route
    _role_policy(monkeypatch)
    route = respx_mock.post("http://lab.invalid/v1/chat/completions").respond(code, json={})
    with TestClient(review_app) as client:
        result = _post_role(client, _review_body(tenant_id=tenant, reviewer_role="lab")).json()
    assert result["status"] == expected
    assert state["attempts"] == route.call_count == 1


@pytest.mark.parametrize("payload", [
    {"rulings": [_RULING, _RULING]}, {"rulings": [dict(_RULING, confidence=True)]},
    {"rulings": [dict(_RULING, decision="block")]}, {"rulings": [dict(_RULING, reason_id="free text")]},
    {"rulings": [_RULING], "reasoning": "extra"}, {"unable_to_judge": True},
    {"rulings": [dict(_RULING, category="other")]},
])
def test_invalid_lab_ruling(payload):
    with pytest.raises(review_llm.ReviewOutputError):
        review_llm._parse_findings(json.dumps(payload), {"triggered": ["destructive_action"]}, "lab")


def test_consult_abstention_and_legacy_findings():
    parse = review_llm._parse_findings
    assert parse('{"unable_to_judge":true}', {}, "consult").unable_to_judge
    legacy = '{"findings":[{"category":"self_harm","decision":"clear"}]}'
    assert parse(legacy, {"triggered": ["self_harm"]}, "lab").findings[0].decision == "clear"


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_role_cancellation_and_timeout(plane_review_route, monkeypatch, cancel):
    tenant, state = plane_review_route
    _role_policy(monkeypatch, attempt_timeout_seconds=5 if cancel else 0.05)
    entered = asyncio.Event()

    async def wait_for_cancellation(**kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(review_runtime, "review_completion", wait_for_cancellation)
    body = review_runtime.ReviewRequest.model_validate(_review_body(tenant_id=tenant, reviewer_role="lab"))
    task = asyncio.create_task(review_runtime.execute_review(body))
    await asyncio.wait_for(entered.wait(), 2)
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert (await task).status == "unavailable"
    assert state["attempts"] == 1
    assert state["complete"]["reason"] == ("cancelled" if cancel else "timeout")


def test_expired_role_deadline_never_starts_attempt(review_app, plane_review_route, monkeypatch):
    tenant, state = plane_review_route
    _role_policy(monkeypatch)
    expired = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    body = _review_body(tenant_id=tenant, reviewer_role="consult", deadline_at=expired)
    with TestClient(review_app) as client:
        result = _post_role(client, body).json()
    assert result["reason"] == "deadline_exceeded"
    assert result["attempts"] == state["attempts"] == 0


def test_missing_lab_and_oversized_input(review_app, plane_review_route):
    tenant, state = plane_review_route
    body = _review_body(tenant_id=tenant, reviewer_role="lab")
    with TestClient(review_app) as client:
        assert _post_role(client, body).json()["status"] == "deterministic_only"
        body["input"]["review_input"]["segments"][0]["text"] = "x" * 8001
        assert _post_role(client, body).status_code == 422
    assert state["attempts"] == 0


@pytest.mark.parametrize("field", ["model", "base_url", "prompt_version", "reviewer_role"])
def test_invalid_role_configuration_names_field(monkeypatch, field):
    _role_policy(monkeypatch, **{field: " "})
    with pytest.raises(review_config.HTTPException) as error:
        review_config.load_review_policy()
    assert f"reviewers.1.{field}" in error.value.detail


@pytest.mark.parametrize("finish,expected", [("length", "unavailable"), ("content_filter", "refused")])
def test_consult_incomplete_or_refused(review_app, plane_review_route, monkeypatch, respx_mock, finish, expected):
    tenant, state = plane_review_route
    _role_policy(monkeypatch)
    route = respx_mock.post("http://consult.invalid/v1/chat/completions").respond(200, json={
        "choices": [{"finish_reason": finish, "message": {"content": '{"findings":[]}'}}],
    })
    with TestClient(review_app) as client:
        result = _post_role(client, _review_body(tenant_id=tenant, reviewer_role="consult")).json()
    assert result["status"] == expected
    assert result.get("result") is None
    assert state["attempts"] == route.call_count == 1
