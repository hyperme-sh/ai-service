"""Single-attempt route advice. Plane owns admission, replay and accounting."""
import asyncio
import hashlib
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

import httpx
from fastapi import HTTPException
from pydantic import BaseModel

from ai_service import plane, review_plane
from ai_service.domain.decision_dtos import Candidate, Decision, PricingAdvice, PricingInput, Response, Suggestion
from ai_service.infrastructure import decision_policy, review_llm
from ai_service.infrastructure.review_config import ReviewerEndpoint, load_review_policy
from ai_service.infrastructure.review_selection import qualify_reviewers, select_cheapest_reviewer


class TaskContext(BaseModel):
    billing: Literal["platform", "token", "hourly", "customer_key"]
    allowed_models: set[str] | None

    performance_pin: str | None = None
    capable_models: set[str] | None = None
    user_id: UUID | None = None
    organization_id: UUID | None = None

    def metering(self):
        return {
            "platform_only": self.billing == "platform",
            "hourly_internal": self.billing == "hourly",
            "customer_key": self.billing == "customer_key",
        }


async def task_context(body: Decision, caller: str) -> TaskContext:
    if body.subject.task_id is None:
        return TaskContext(billing="platform", allowed_models=None)
    data = await plane.call(body.subject.tenant_id, f"decision-tasks/{body.subject.task_id}",
                            body={"caller": caller})
    return TaskContext.model_validate(data)


async def eligible(body: Decision, context: TaskContext):
    policy = load_review_policy()
    if not policy.registry or body.decision_class not in policy.registry.decision_capability_floors:
        return None, [], "no_model"
    local = body.subject.local_only
    selection = body.decision_class == "decision.model_selection"
    pin = context.performance_pin if selection else None
    # A pin overrides the selector capability floor alone. All other filters still apply.
    pool = qualify_reviewers(policy, local_only=local, review_class="decision.pinned" if pin else body.decision_class)
    if pin:
        pool = [item for item in pool if item.model == pin]
    allowed = context.allowed_models
    pool = [r for r in pool if allowed is None or r.model in allowed]
    routes = []
    tier = "pricing"
    if not isinstance(body.input, PricingInput):
        routes = [c for c in body.input.candidates if allowed is None or c.model_id in allowed]
        route_policy = await decision_policy.read(body, routes)
        if route_policy.action in ("deny", "hold"):
            return None, [], route_policy.action
        local = local or route_policy.locality.require_local
        routes = [item for item in routes if route_policy.permits(item, local)]
        if selection and context.capable_models is not None:
            routes = [item for item in routes if item.model_id in context.capable_models]
        if selection and len(routes) == 1:
            return None, routes, "suggested"
        if not routes:
            return None, [], "no_model"
        tier = routes[0].tier
    if not pool or len(pool) > 128:
        return None, [], "no_model"
    reviewers = [
        Candidate(model_id=r.model, provider=r.provider, tier=tier,
                  locality="local" if r.local_only else "remote") for r in pool
    ]
    verdict = await decision_policy.read(body, reviewers)
    if verdict.action in ("deny", "hold"):
        return None, [], verdict.action
    pool = [r for r, item in zip(pool, reviewers, strict=True)
            if verdict.permits(item, local)]
    rates = await review_plane.lookup_model_rates(body.subject.tenant_id, [r.model for r in pool])
    selected = select_cheapest_reviewer(pool, rates, policy, prefer_self_hosted=False)
    return selected, routes, "no_model"


def remaining(body: Decision) -> float:
    if body.deadline_at is None:
        return 30
    return max(0, (body.deadline_at - datetime.now(UTC)).total_seconds())


async def suggest(body: Decision, model: ReviewerEndpoint, routes: list[Candidate]):
    inp = out = 0
    pricing = isinstance(body.input, PricingInput)
    if pricing:
        prompt = 'Suggest a price direction. Return only JSON with direction equal to increase, hold or decrease.'
        payload = body.input.model_dump()
    else:
        prompt = 'Suggest a route for the job class. Return only {"model_id":"..."} from candidates.'
        payload = {"prompt_class": body.input.prompt_class, "candidates": [item.model_dump() for item in routes]}
    try:
        async with asyncio.timeout(remaining(body)):
            content, inp, out = await review_llm.structured_completion(
                reviewer=model,
                system_prompt=prompt, review_input=payload,
            )
        if len(content) <= 1024:
            if pricing:
                return "suggested", PricingAdvice.model_validate_json(content), inp, out
            result = Suggestion.model_validate_json(content)
            if result.model_id in {item.model_id for item in routes}:
                return "suggested", result, inp, out
    except review_llm.ProviderRefusalError as exc:
        return "refused", None, exc.input_tokens, exc.output_tokens
    except review_llm.ReviewOutputError as exc:
        status = "timeout" if str(exc) == "timeout" else "invalid_output"
        return status, None, exc.input_tokens, exc.output_tokens
    except TimeoutError:
        return "timeout", None, inp, out
    except ValueError:
        pass
    return "invalid_output", None, inp, out


async def execute(body: Decision, *, caller: str) -> Response:
    async def journal(action, **values):
        return await plane.call(
            body.subject.tenant_id, f"decision-requests/{body.request_id}",
            body=dict(action=action, caller=caller, decision_class=body.decision_class, **values),
        )

    fingerprint = hashlib.sha256(body.model_dump_json(exclude={"deadline_at"}).encode()).hexdigest()
    subject = body.subject.model_dump(mode="json")
    try:
        async with asyncio.timeout(remaining(body)):
            context = await task_context(body, caller)
    except (HTTPException, ValueError, TimeoutError):
        return Response(request_id=body.request_id, status="unavailable")
    if context.billing == "token" and not context.user_id:
        return Response(request_id=body.request_id, status="unavailable")
    subject.update(context.model_dump(mode="json", include={"user_id", "organization_id"}, exclude_none=True))
    row = await journal("prepare", input_fingerprint=fingerprint, subject=subject)
    if row["stage"] != "prepared":
        return Response(request_id=body.request_id, status=row.get("status", "running"), replayed=True)

    model = result = None
    inp = out = 0
    try:
        async with asyncio.timeout(remaining(body)):
            model, routes, status = await eligible(body, context)
            if model is None and status == "suggested":
                result = Suggestion(model_id=routes[0].model_id)
    except (TimeoutError, httpx.TimeoutException):
        status = "timeout"
    except (KeyError, ValueError, httpx.HTTPError, review_plane.ReviewPlaneError):
        status = "unavailable"

    if model is not None and remaining(body) <= 0:
        model, status = None, "timeout"
    if model is not None:
        admission = await journal("begin_attempt", attempt=1, model=model.model, **context.metering())
        if admission.get("accepted") is not True:
            return Response(request_id=body.request_id, status="unavailable")
        status, result, inp, out = await suggest(body, model, routes)
        if status == "invalid_output" and context.performance_pin and body.decision_class == "decision.model_selection":
            status = "deterministic_fallback"
        flags = context.metering() if result else {"platform_only": True}
        await journal("measured", attempt=1, model=model.model, provider=model.provider,
                      outcome="complete" if result else status, input_tokens=inp, output_tokens=out, **flags)
    await journal("finish", status=status, attempts=int(model is not None),
                  model_used=model.model if model else None, usage={"input_tokens": inp, "output_tokens": out})
    return Response(request_id=body.request_id, status=status, result=result)
