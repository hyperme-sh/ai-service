"""Platform-funded AIuditor review execution."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal

from fastapi import HTTPException

from ai_service.domain.review_dtos import (
    ReviewRequest,
    ReviewResponse,
    ReviewResult,
    ReviewUsage,
)
from ai_service.infrastructure.review_config import (
    ReviewPolicy,
    ReviewerEndpoint,
    load_review_policy,
    resolve_system_prompt,
    select_reviewer,
)
from ai_service.infrastructure.review_selection import qualify_reviewers, select_cheapest_reviewer
from ai_service.infrastructure.review_llm import (
    ProviderRefusalError,
    ReviewOutputError,
    review_completion,
)
from ai_service import review_plane


def _fingerprint_input(body: ReviewRequest) -> str:
    material = json.dumps(body.input, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()


def _validate_review_input(body: ReviewRequest) -> None:
    if "review_input" not in body.input:
        raise HTTPException(422, "input.review_input is required")
    if not isinstance(body.input["review_input"], dict):
        raise HTTPException(422, "input.review_input must be an object")


def _deadline_allows_retry(deadline_at: datetime | None, *, reserve_seconds: float) -> bool:
    if deadline_at is None:
        return True
    now = datetime.now(UTC)
    deadline = deadline_at if deadline_at.tzinfo else deadline_at.replace(tzinfo=UTC)
    return (deadline - now).total_seconds() > reserve_seconds


def _cost_from_row(row: dict) -> Decimal:
    if row.get("cost_usd") is not None:
        return Decimal(str(row["cost_usd"]))
    usage = row.get("usage") or {}
    if usage.get("cost_usd") is not None:
        return Decimal(str(usage["cost_usd"]))
    return Decimal(0)


def _assert_fingerprint(session: dict, fingerprint: str) -> None:
    stored = session.get("input_fingerprint")
    if stored is not None and stored != fingerprint:
        raise HTTPException(409, "Request ID reused with different input")


def _response_from_plane_metadata(row: dict, request_id: uuid.UUID, *, result: ReviewResult | None) -> ReviewResponse:
    usage_row = row.get("usage") or {}
    return ReviewResponse(
        request_id=request_id,
        status=row["status"],
        reason=row.get("reason"),
        result=result,
        model_used=row.get("model_used"),
        attempts=int(row.get("attempts") or 0),
        usage=ReviewUsage(
            input_tokens=int(usage_row.get("input_tokens") or 0),
            output_tokens=int(usage_row.get("output_tokens") or 0),
            cost_usd=_cost_from_row({"usage": usage_row}),
        ),
    )


async def execute_review(body: ReviewRequest) -> ReviewResponse:
    _validate_review_input(body)
    tenant_id = body.subject.tenant_id
    fingerprint = _fingerprint_input(body)
    return await _execute_review_locked(body, tenant_id, fingerprint)


async def _execute_review_locked(
    body: ReviewRequest,
    tenant_id: uuid.UUID,
    fingerprint: str,
) -> ReviewResponse:
    existing = await review_plane.read(tenant_id, body.request_id)
    prepared_session: dict | None = None
    if existing is not None:
        _assert_fingerprint(existing, fingerprint)
        if existing.get("stage") == "complete":
            # Plane holds status and metering only; AIuditor stores findings (#18, plane#218).
            return _response_from_plane_metadata(existing, body.request_id, result=None)
        if existing.get("stage") == "running":
            raise HTTPException(409, "Review request is already in progress")
        if existing.get("stage") == "prepared":
            if int(existing.get("attempts_started") or 0) > 0:
                raise HTTPException(409, "Review request is already in progress")
            prepared_session = existing

    policy = load_review_policy()

    if not policy.funding_enabled and body.review_class == "aiuditor.review":
        if await _prepare_session(
            tenant_id,
            body,
            fingerprint,
            existing_prepared=prepared_session,
        ) is None:
            return await _finish_deterministic(tenant_id, body, reason="review_funding_exhausted")
        return await _finish_deterministic(tenant_id, body, reason="review_funding_exhausted")

    customer_review = body.review_class == "aiuditor.review"
    registry_customer_review = policy.registry is not None and customer_review
    if customer_review and prepared_session is not None and not registry_customer_review:
        plane_prepared = await _prepare_session(
            tenant_id,
            body,
            fingerprint,
            existing_prepared=prepared_session,
            require_plane_call=True,
        )
        if plane_prepared is None:
            return await _finish_deterministic(tenant_id, body, reason="review_funding_exhausted")
        if plane_prepared.get("stage") == "complete":
            return _response_from_plane_metadata(plane_prepared, body.request_id, result=None)
        prepared_session = plane_prepared
    if registry_customer_review:
        plane_prepared = await _prepare_session(
            tenant_id,
            body,
            fingerprint,
            existing_prepared=prepared_session,
            require_plane_call=True,
        )
        if plane_prepared is None:
            return await _finish_deterministic(tenant_id, body, reason="review_funding_exhausted")
        if plane_prepared.get("stage") == "complete":
            return _response_from_plane_metadata(plane_prepared, body.request_id, result=None)
        prepared_session = plane_prepared

    try:
        reviewer = await _select_reviewer(
            policy,
            tenant_id=tenant_id,
            review_class=body.review_class,
            local_only=body.subject.local_only,
        )
    except review_plane.ReviewPlaneError as exc:
        if exc.status_code == 503:
            raise HTTPException(503, exc.detail or "Plane model rates unavailable") from exc
        raise

    if reviewer is None:
        if not registry_customer_review:
            prepared = await _prepare_session(
                tenant_id,
                body,
                fingerprint,
                existing_prepared=prepared_session,
            )
            if prepared is None:
                return await _finish_deterministic(tenant_id, body, reason="review_funding_exhausted")
        reason = "no_qualifying_model" if body.subject.local_only else "no_qualifying_reviewer"
        return await _finish_deterministic(tenant_id, body, reason=reason)

    if registry_customer_review and prepared_session is not None:
        session = prepared_session
    else:
        prepared = await _prepare_session(
            tenant_id,
            body,
            fingerprint,
            existing_prepared=prepared_session,
        )
        if prepared is None:
            return await _finish_deterministic(tenant_id, body, reason="review_funding_exhausted")
        session = prepared
    if session.get("stage") == "complete":
        return _response_from_plane_metadata(session, body.request_id, result=None)

    return await _run_attempts(tenant_id, body, reviewer)


async def _prepare_session(
    tenant_id: uuid.UUID,
    body: ReviewRequest,
    fingerprint: str,
    *,
    existing_prepared: dict | None,
    require_plane_call: bool = False,
) -> dict | None:
    try:
        return await _ensure_prepared(
            tenant_id,
            body,
            fingerprint,
            existing_prepared=existing_prepared,
            require_plane_call=require_plane_call,
        )
    except review_plane.ReviewPlaneError as exc:
        if exc.code == "review_funding_exhausted":
            return None
        raise


async def _ensure_prepared(
    tenant_id: uuid.UUID,
    body: ReviewRequest,
    fingerprint: str,
    *,
    existing_prepared: dict | None,
    require_plane_call: bool = False,
) -> dict:
    if existing_prepared is not None and not require_plane_call:
        _assert_fingerprint(existing_prepared, fingerprint)
        return existing_prepared
    try:
        session = await review_plane.prepare(
            tenant_id=tenant_id,
            request_id=body.request_id,
            input_fingerprint=fingerprint,
            review_class=body.review_class,
            subject=body.subject.model_dump(mode="json"),
        )
    except review_plane.ReviewPlaneError as exc:
        if exc.code == "input_conflict":
            raise HTTPException(409, "Request ID reused with different input") from exc
        if exc.code == "attempt_conflict":
            raise HTTPException(409, "Review request is already in progress") from exc
        if exc.code == "review_funding_exhausted":
            raise
        raise
    _assert_fingerprint(session, fingerprint)
    return session


async def _select_reviewer(
    policy: ReviewPolicy,
    *,
    tenant_id: uuid.UUID,
    review_class: str,
    local_only: bool,
) -> ReviewerEndpoint | None:
    if policy.registry is None:
        return select_reviewer(policy, local_only=local_only)

    qualified = qualify_reviewers(policy, local_only=local_only, review_class=review_class)
    if not qualified:
        return None

    rates = await review_plane.lookup_model_rates(tenant_id, [reviewer.model for reviewer in qualified])
    rated = [reviewer for reviewer in qualified if reviewer.model in rates]
    if not rated:
        models = ", ".join(dict.fromkeys(reviewer.model for reviewer in qualified))
        raise review_plane.ReviewPlaneError(
            "unavailable", status_code=503,
            detail=f"No rate in AI_REVIEW_MODEL_COSTS_JSON for qualifying models: {models}",
        )
    return select_cheapest_reviewer(rated, rates, policy)


async def _finish_deterministic(
    tenant_id: uuid.UUID,
    body: ReviewRequest,
    *,
    reason: str,
) -> ReviewResponse:
    row = await review_plane.finish(
        tenant_id=tenant_id,
        request_id=body.request_id,
        status="deterministic_only",
        reason=reason,
        attempts=0,
        model_used=None,
        input_tokens=0,
        output_tokens=0,
        cost_usd=Decimal(0),
    )
    return _response_from_plane_metadata(row, body.request_id, result=None)


def _metered_cost_for_attempt(review_class: str, measured: dict) -> Decimal:
    if review_class != "aiuditor.review":
        return Decimal(0)
    if measured.get("platform_only"):
        return Decimal(0)
    return _cost_from_row(measured)


def _begin_platform_only(review_class: str) -> bool:
    return review_class == "aiuditor.internal_evaluation"


def _measured_platform_only(review_class: str, *, attempt: int, failed: bool) -> bool:
    if review_class == "aiuditor.internal_evaluation":
        return True
    if review_class == "aiuditor.review" and failed and attempt == 1:
        return True
    return False


async def _record_failure(
    *,
    tenant_id: uuid.UUID,
    body: ReviewRequest,
    reviewer: ReviewerEndpoint,
    attempt: int,
    outcome: str,
    input_tokens: int,
    output_tokens: int,
) -> dict:
    return await review_plane.measured_attempt(
        tenant_id=tenant_id,
        request_id=body.request_id,
        attempt=attempt,
        outcome=outcome,
        model=reviewer.model,
        provider=reviewer.provider,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=Decimal(0),
        platform_only=_measured_platform_only(body.review_class, attempt=attempt, failed=True),
    )


async def _run_attempts(
    tenant_id: uuid.UUID,
    body: ReviewRequest,
    reviewer: ReviewerEndpoint,
) -> ReviewResponse:
    policy = load_review_policy()
    system_prompt = resolve_system_prompt(policy, body.input)
    review_input = body.input["review_input"]
    session = await review_plane.read(tenant_id, body.request_id) or {}
    attempt = int(session.get("attempts_started") or 0) + 1
    if attempt > 2:
        row = await review_plane.finish(
            tenant_id=tenant_id,
            request_id=body.request_id,
            status="unavailable",
            reason="attempts_exhausted",
            attempts=2,
            model_used=reviewer.model,
            input_tokens=0,
            output_tokens=0,
            cost_usd=Decimal(0),
        )
        return _response_from_plane_metadata(row, body.request_id, result=None)

    total_input = 0
    total_output = 0
    metered_cost = Decimal(0)
    last_error: str | None = None
    last_result: ReviewResult | None = None

    while attempt <= 2:
        if attempt == 2 and not _deadline_allows_retry(
            body.deadline_at,
            reserve_seconds=reviewer.attempt_timeout_seconds,
        ):
            break

        try:
            await review_plane.begin_attempt(
                tenant_id=tenant_id,
                request_id=body.request_id,
                attempt=attempt,
                platform_only=_begin_platform_only(body.review_class),
                model=reviewer.model,
            )
        except review_plane.ReviewPlaneError as exc:
            if exc.code == "attempt_conflict":
                raise HTTPException(409, "Review request is already in progress") from exc
            if exc.status_code == 503:
                if attempt > 1:
                    reason = exc.detail or "unavailable"
                    row = await review_plane.finish(
                        tenant_id=tenant_id,
                        request_id=body.request_id,
                        status="unavailable",
                        reason=reason,
                        attempts=attempt - 1,
                        model_used=reviewer.model,
                        input_tokens=total_input,
                        output_tokens=total_output,
                        cost_usd=metered_cost if body.review_class == "aiuditor.review" else Decimal(0),
                    )
                    return _response_from_plane_metadata(row, body.request_id, result=None)
                raise HTTPException(503, exc.detail or "Plane model rates unavailable") from exc
            raise

        try:
            result, inp, out = await review_completion(
                reviewer=reviewer,
                system_prompt=system_prompt,
                review_input=review_input,
            )
            last_result = result
        except ProviderRefusalError as exc:
            measured = await _record_failure(
                tenant_id=tenant_id,
                body=body,
                reviewer=reviewer,
                attempt=attempt,
                outcome="refused",
                input_tokens=exc.input_tokens,
                output_tokens=exc.output_tokens,
            )
            metered_cost += _metered_cost_for_attempt(body.review_class, measured)
            total_input += exc.input_tokens
            total_output += exc.output_tokens
            row = await review_plane.finish(
                tenant_id=tenant_id,
                request_id=body.request_id,
                status="refused",
                reason="provider_refused",
                attempts=attempt,
                model_used=reviewer.model,
                input_tokens=total_input,
                output_tokens=total_output,
                cost_usd=metered_cost if body.review_class == "aiuditor.review" else Decimal(0),
            )
            return _response_from_plane_metadata(row, body.request_id, result=None)
        except ReviewOutputError as exc:
            last_error = str(exc)
            measured = await _record_failure(
                tenant_id=tenant_id,
                body=body,
                reviewer=reviewer,
                attempt=attempt,
                outcome=last_error,
                input_tokens=exc.input_tokens,
                output_tokens=exc.output_tokens,
            )
            metered_cost += _metered_cost_for_attempt(body.review_class, measured)
            total_input += exc.input_tokens
            total_output += exc.output_tokens
            if attempt == 1 and _deadline_allows_retry(
                body.deadline_at,
                reserve_seconds=reviewer.attempt_timeout_seconds,
            ):
                attempt = 2
                continue
            row = await review_plane.finish(
                tenant_id=tenant_id,
                request_id=body.request_id,
                status="unavailable",
                reason=last_error,
                attempts=attempt,
                model_used=reviewer.model,
                input_tokens=total_input,
                output_tokens=total_output,
                cost_usd=metered_cost,
            )
            return _response_from_plane_metadata(row, body.request_id, result=None)

        measured = await review_plane.measured_attempt(
            tenant_id=tenant_id,
            request_id=body.request_id,
            attempt=attempt,
            outcome="complete",
            model=reviewer.model,
            provider=reviewer.provider,
            input_tokens=inp,
            output_tokens=out,
            cost_usd=Decimal(0),
            platform_only=_measured_platform_only(body.review_class, attempt=attempt, failed=False),
        )
        metered_cost += _metered_cost_for_attempt(body.review_class, measured)
        total_input += inp
        total_output += out
        row = await review_plane.finish(
            tenant_id=tenant_id,
            request_id=body.request_id,
            status="decided",
            reason=None,
            attempts=attempt,
            model_used=reviewer.model,
            input_tokens=total_input,
            output_tokens=total_output,
            cost_usd=metered_cost if body.review_class == "aiuditor.review" else Decimal(0),
        )
        return _response_from_plane_metadata(row, body.request_id, result=last_result)

    row = await review_plane.finish(
        tenant_id=tenant_id,
        request_id=body.request_id,
        status="unavailable",
        reason=last_error or "deadline_exceeded",
        attempts=min(attempt, 2),
        model_used=reviewer.model,
        input_tokens=total_input,
        output_tokens=total_output,
        cost_usd=metered_cost,
    )
    return _response_from_plane_metadata(row, body.request_id, result=None)