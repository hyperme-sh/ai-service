"""Unit tests for registry-based reviewer selection."""

from __future__ import annotations

import json

from decimal import Decimal

import pytest

from ai_service.infrastructure import review_config
from ai_service.infrastructure.review_config import select_reviewer
from ai_service.infrastructure.review_selection import (
    ModelRateQuote,
    estimated_attempt_cost,
    qualify_reviewers,
    select_cheapest_reviewer,
    unrated_model_from_detail,
)
from ai_service import review_plane


def _endpoint(**overrides):
    base = dict(
        model="model-a",
        provider="fixture",
        base_url="http://example.invalid",
        api_key="",
        moderation_permitted=True,
        local_only=False,
        max_output_tokens=150,
        attempt_timeout_seconds=30.0,
    )
    base.update(overrides)
    return review_config.ReviewerEndpoint(**base)


def _policy(*reviewers, registry=None):
    registry_obj = registry
    if isinstance(registry, dict):
        registry_obj = review_config.ReviewRegistry(
            aiuditor_capability_floor=registry.get("aiuditor_capability_floor", {}),
            decision_capability_floors=registry.get("decision_capability_floors", {}),
            estimated_input_tokens=registry.get("estimated_input_tokens", 2200),
            estimated_output_tokens=registry.get("estimated_output_tokens", 150),
        )
    return review_config.ReviewPolicy(
        version="v1",
        funding_enabled=True,
        reviewers=tuple(reviewers),
        system_prompt="s",
        prompts_by_version={},
        registry=registry_obj,
    )


def test_legacy_policy_loads_without_registry(monkeypatch):
    monkeypatch.setenv(
        "AI_REVIEW_POLICY_JSON",
        json.dumps({"version": "legacy", "reviewers": [{"model": "m", "base_url": "http://x"}]}),
    )
    policy = review_config.load_review_policy()
    assert policy.registry is None
    assert policy.reviewers[0].model == "m"


def test_registry_policy_loads_capability_floors(monkeypatch):
    monkeypatch.setenv(
        "AI_REVIEW_POLICY_JSON",
        json.dumps(
            {
                "version": "reg",
                "registry": {
                    "aiuditor_capability_floor": {"reasoning": 2},
                    "decision_capability_floors": {"decision.model_review": {"reasoning": 1}},
                    "estimated_input_tokens": 1000,
                    "estimated_output_tokens": 50,
                },
                "reviewers": [
                    {
                        "model": "m",
                        "base_url": "http://x",
                        "capabilities": {"reasoning": 3},
                        "self_hosted": True,
                        "latency_ms": 120,
                        "trust_labels": ["beta"],
                    }
                ],
            }
        ),
    )
    policy = review_config.load_review_policy()
    assert policy.registry is not None
    assert policy.registry.aiuditor_capability_floor["reasoning"] == 2
    assert policy.registry.decision_capability_floors["decision.model_review"]["reasoning"] == 1
    reviewer = policy.reviewers[0]
    assert reviewer.self_hosted is True
    assert reviewer.latency_ms == 120
    assert reviewer.trust_labels == ("beta",)


def test_local_only_allows_local_reviewer_when_remote_inference_forbidden():
    local = _endpoint(
        model="local",
        local_only=True,
        capabilities={"reasoning": 3},
        data_handling={"remote_inference_permitted": False},
    )
    remote = _endpoint(
        model="remote",
        capabilities={"reasoning": 3},
        data_handling={"remote_inference_permitted": False},
    )
    policy = _policy(local, remote, registry={"aiuditor_capability_floor": {"reasoning": 2}})
    qualified = qualify_reviewers(policy, local_only=True, review_class="aiuditor.review")
    assert [r.model for r in qualified] == ["local"]
    remote_qualified = qualify_reviewers(policy, local_only=False, review_class="aiuditor.review")
    assert [r.model for r in remote_qualified] == ["local"]


def test_qualify_respects_capability_floor_and_data_handling():
    low = _endpoint(model="low", capabilities={"reasoning": 1})
    high = _endpoint(model="high", capabilities={"reasoning": 3})
    invalid_remote = _endpoint(
        model="invalid-remote",
        capabilities={"reasoning": 3},
        data_handling={"forbids_remote_inference": True},
        local_only=False,
    )
    local = _endpoint(model="local", local_only=True, capabilities={"reasoning": 3})
    policy = _policy(
        low,
        high,
        invalid_remote,
        local,
        registry={"aiuditor_capability_floor": {"reasoning": 2}},
    )
    qualified = qualify_reviewers(policy, local_only=False, review_class="aiuditor.review")
    assert [r.model for r in qualified] == ["high", "local"]
    local_only = qualify_reviewers(policy, local_only=True, review_class="aiuditor.review")
    assert [r.model for r in local_only] == ["local"]


def test_non_local_request_may_use_local_reviewer():
    remote = _endpoint(model="remote", local_only=False)
    local = _endpoint(model="local", local_only=True)
    policy = _policy(remote, local)
    assert select_reviewer(policy, local_only=False) is remote
    policy_local_first = _policy(local, remote)
    assert select_reviewer(policy_local_first, local_only=False) is local


def test_select_cheapest_prefers_self_hosted_pool():
    third = _endpoint(model="third", self_hosted=False, latency_ms=100)
    owned = _endpoint(model="owned", self_hosted=True, latency_ms=800)
    policy = _policy(third, owned, registry={})
    rates = {
        "third": ModelRateQuote(Decimal("1"), Decimal("1"), Decimal("0")),
        "owned": ModelRateQuote(Decimal("2"), Decimal("2"), Decimal("0")),
    }
    pick = select_cheapest_reviewer([third, owned], rates, policy)
    assert pick is not None
    assert pick.model == "owned"


def test_select_cheapest_tie_breaks_on_latency():
    slow = _endpoint(model="slow", self_hosted=True, latency_ms=500)
    fast = _endpoint(model="fast", self_hosted=True, latency_ms=200)
    policy = _policy(slow, fast, registry={})
    rate = ModelRateQuote(Decimal("1"), Decimal("1"), Decimal("0"))
    rates = {"slow": rate, "fast": rate}
    pick = select_cheapest_reviewer([slow, fast], rates, policy)
    assert pick is not None
    assert pick.model == "fast"


def test_complete_flat_usd_wins_over_token_rates():
    quote = ModelRateQuote(Decimal("10"), Decimal("10"), Decimal("0.05"))
    assert estimated_attempt_cost(quote, input_tokens=2200, output_tokens=150) == Decimal("0.05")


def test_unrated_model_detail_parser():
    detail = "model 'alpha' has no rate in AI_REVIEW_MODEL_COSTS_JSON and no default entry"
    assert unrated_model_from_detail(detail) == "alpha"


@pytest.mark.asyncio
async def test_lookup_model_rates_drops_unrated_models(monkeypatch, respx_mock):
    import uuid

    tenant = uuid.uuid4()
    monkeypatch.setenv("PLANE_AI_TOKEN", "fixture")
    monkeypatch.setenv("HYPERMESH_PLANE_URL", "http://plane.invalid")

    def handler(request):
        import httpx

        body = request.read().decode()
        if '"unrated"' in body:
            return httpx.Response(
                503,
                json={
                    "detail": "model 'unrated' has no rate in AI_REVIEW_MODEL_COSTS_JSON and no default entry",
                },
            )
        return httpx.Response(
            200,
            json={
                "models": {
                    "priced": {
                        "input_per_million": "1",
                        "output_per_million": "2",
                        "complete_flat_usd": "0",
                        "via_default": False,
                    }
                }
            },
        )

    respx_mock.post(url__regex=r"http://plane\.invalid/.*/model-rates").mock(side_effect=handler)
    resolved = await review_plane.lookup_model_rates(tenant, ["priced", "unrated"])
    assert set(resolved) == {"priced"}
    assert resolved["priced"].input_per_million == Decimal("1")


@pytest.mark.asyncio
async def test_lookup_model_rates_batches_sixty_four_ids(monkeypatch, respx_mock):
    import uuid

    tenant = uuid.uuid4()
    monkeypatch.setenv("PLANE_AI_TOKEN", "fixture")
    monkeypatch.setenv("HYPERMESH_PLANE_URL", "http://plane.invalid")
    batch_sizes: list[int] = []

    def handler(request):
        import httpx

        body = __import__("json").loads(request.content)
        models = body.get("models") or []
        batch_sizes.append(len(models))
        payload = {
            model: {
                "input_per_million": "1",
                "output_per_million": "1",
                "complete_flat_usd": "0",
                "via_default": False,
            }
            for model in models
        }
        return httpx.Response(200, json={"models": payload})

    respx_mock.post(url__regex=r"http://plane\.invalid/.*/model-rates").mock(side_effect=handler)
    model_ids = [f"m{i}" for i in range(70)]
    resolved = await review_plane.lookup_model_rates(tenant, model_ids)
    assert len(resolved) == 70
    assert batch_sizes == [64, 6]


@pytest.mark.asyncio
async def test_lookup_model_rates_surfaces_config_errors(monkeypatch, respx_mock):
    import uuid

    tenant = uuid.uuid4()
    monkeypatch.setenv("PLANE_AI_TOKEN", "fixture")
    monkeypatch.setenv("HYPERMESH_PLANE_URL", "http://plane.invalid")
    respx_mock.post(url__regex=r"http://plane\.invalid/.*/model-rates").respond(
        503,
        json={"detail": "AI_REVIEW_MODEL_COSTS_JSON is not configured"},
    )
    with pytest.raises(review_plane.ReviewPlaneError) as exc:
        await review_plane.lookup_model_rates(tenant, ["any"])
    assert exc.value.status_code == 503