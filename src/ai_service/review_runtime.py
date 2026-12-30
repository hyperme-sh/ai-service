"""Platform-funded AIuditor review execution."""

from __future__ import annotations

import asyncio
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
    ReviewerEndpoint,
    load_review_policy,
    resolve_system_prompt,
    select_reviewer,
)
from ai_service.infrastructure.review_llm import (
    ProviderRefusalError,
    ReviewOutputError,
    review_completion,
)
from ai_service import review_plane

_SESSION_LOCKS: dict[str, asyncio.Lock] = {}


def _session_lock(key: str) -> asyncio.Lock:
    lock = _SESSION_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _SESSION_LOCKS[key] = lock
    return lock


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


def _response_from_finish(row: dict, request_id: uuid.UUID) -> ReviewResponse:
    usage_row = row.get("usage") or {}
    result_payload = row.get("result")
    result = ReviewResult.model_validate(result_payload) if result_payload else None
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
    lock_key = f"{tenant_id}:{body.request_id}"
    async with _session_lock(lock_key):
        return await _execute_review_locked(body, tenant_id, fingerprint)


async def _execute_review_locked(
    body: ReviewRequest,
    tenant_id: uuid.UUID,
    fingerprint: str,
) -> ReviewResponse:
    existing = await review_plane.read(tenant_id, body.request_id)
    if existing and existing.get("stage") == "complete":
        return _response_from_finish(existing, body.request_id)
    if existing and existing.get("input_fingerprint") not in (None, fingerprint):
        raise HTTPException(409, "Request ID reused with different input")

    policy = load_review_policy()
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
        return await _finish_deterministic(tenant_id, body, reason="review_funding_exhausted")

    if session.get("stage") == "complete":
        return _response_from_finish(session, body.request_id)

    reviewer = select_reviewer(policy, local_only=body.subject.local_only)
    if reviewer is None:
        reason = "no_qualifying_model" if body.subject.local_only else "no_qualifying_reviewer"
        return await _finish_deterministic(tenant_id, body, reason=reason)

    if not policy.funding_enabled and body.review_class == "aiuditor.review":
        return await _finish_deterministic(tenant_id, body, reason="review_funding_exhausted")

    return await _run_attempts(tenant_id, body, reviewer)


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
        result=None,
        attempts=0,
        model_used=None,
        input_tokens=0,
        output_tokens=0,
        cost_usd=Decimal(0),
    )
    return _response_from_finish(row, body.request_id)


def _metered_cost_for_attempt(
    review_class: str,
    *,
    attempt: int,
    measured: dict,
) -> Decimal:
    if review_class != "aiuditor.review":
        return Decimal(0)
    if measured.get("platform_only"):
        return Decimal(0)
    return _cost_from_row(measured)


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
            result=None,
            attempts=2,
            model_used=reviewer.model,
            input_tokens=0,
            output_tokens=0,
            cost_usd=Decimal(0),
        )
        return _response_from_finish(row, body.request_id)

    total_input = 0
    total_output = 0
    metered_cost = Decimal(0)
    last_error: str | None = None

    while attempt <= 2:
        if attempt == 2 and not _deadline_allows_retry(
            body.deadline_at,
            reserve_seconds=reviewer.attempt_timeout_seconds,
        ):
            break

        await review_plane.begin_attempt(
            tenant_id=tenant_id,
            request_id=body.request_id,
            attempt=attempt,
            platform_only=False,
        )

        try:
            result, inp, out = await review_completion(
                reviewer=reviewer,
                system_prompt=system_prompt,
                review_input=review_input,
            )
        except ProviderRefusalError:
            await review_plane.measured_attempt(
                tenant_id=tenant_id,
                request_id=body.request_id,
                attempt=attempt,
                outcome="refused",
                model=reviewer.model,
                provider=reviewer.provider,
                input_tokens=0,
                output_tokens=0,
                cost_usd=Decimal(0),
                platform_only=False,
            )
            row = await review_plane.finish(
                tenant_id=tenant_id,
                request_id=body.request_id,
                status="refused",
                reason="provider_refused",
                result=None,
                attempts=attempt,
                model_used=reviewer.model,
                input_tokens=0,
                output_tokens=0,
                cost_usd=Decimal(0),
            )
            return _response_from_finish(row, body.request_id)
        except ReviewOutputError as exc:
            last_error = str(exc)
            platform_only = body.review_class == "aiuditor.internal_evaluation" or (
                body.review_class == "aiuditor.review" and attempt == 1
            )
            await review_plane.measured_attempt(
                tenant_id=tenant_id,
                request_id=body.request_id,
                attempt=attempt,
                outcome=last_error,
                model=reviewer.model,
                provider=reviewer.provider,
                input_tokens=0,
                output_tokens=0,
                cost_usd=Decimal(0),
                platform_only=platform_only,
            )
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
                result=None,
                attempts=attempt,
                model_used=reviewer.model,
                input_tokens=total_input,
                output_tokens=total_output,
                cost_usd=metered_cost,
            )
            return _response_from_finish(row, body.request_id)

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
            platform_only=body.review_class == "aiuditor.internal_evaluation",
        )
        metered_cost += _metered_cost_for_attempt(body.review_class, attempt=attempt, measured=measured)
        total_input += inp
        total_output += out
        row = await review_plane.finish(
            tenant_id=tenant_id,
            request_id=body.request_id,
            status="decided",
            reason=None,
            result=result,
            attempts=attempt,
            model_used=reviewer.model,
            input_tokens=total_input,
            output_tokens=total_output,
            cost_usd=metered_cost,
        )
        return _response_from_finish(row, body.request_id)

    row = await review_plane.finish(
        tenant_id=tenant_id,
        request_id=body.request_id,
        status="unavailable",
        reason=last_error or "deadline_exceeded",
        result=None,
        attempts=min(attempt, 2),
        model_used=reviewer.model,
        input_tokens=total_input,
        output_tokens=total_output,
        cost_usd=metered_cost,
    )
    return _response_from_finish(row, body.request_id)