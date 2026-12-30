"""Plane-backed review attempt journal for idempotency and metering."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from fastapi import HTTPException

from ai_service import plane
from ai_service.domain.review_dtos import ReviewResult


class ReviewPlaneError(Exception):
    def __init__(self, code: str, *, status_code: int = 409) -> None:
        super().__init__(code)
        self.code = code
        self.status_code = status_code


async def command(tenant_id: uuid.UUID, request_id: uuid.UUID, **body: Any) -> dict[str, Any]:
    return await plane.call(tenant_id, f"review-requests/{request_id}", body=body)


async def read(tenant_id: uuid.UUID, request_id: uuid.UUID) -> dict[str, Any] | None:
    try:
        return await command(tenant_id, request_id, action="read")
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else ""
        if exc.status_code == 404 or detail == "not_found":
            return None
        raise


async def prepare(
    *,
    tenant_id: uuid.UUID,
    request_id: uuid.UUID,
    input_fingerprint: str,
    review_class: str,
    subject: dict[str, Any],
) -> dict[str, Any]:
    try:
        return await command(
            tenant_id,
            request_id,
            action="prepare",
            input_fingerprint=input_fingerprint,
            review_class=review_class,
            subject=subject,
        )
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else ""
        if detail == "input_conflict":
            raise ReviewPlaneError("input_conflict", status_code=409) from exc
        if detail in ("review_funding_exhausted", "quota_exceeded"):
            raise ReviewPlaneError("review_funding_exhausted") from exc
        raise


async def begin_attempt(
    *,
    tenant_id: uuid.UUID,
    request_id: uuid.UUID,
    attempt: int,
    platform_only: bool,
) -> None:
    row = await command(
        tenant_id,
        request_id,
        action="begin_attempt",
        attempt=attempt,
        platform_only=platform_only,
    )
    if row.get("accepted") is not True:
        raise ReviewPlaneError("attempt_conflict")


async def measured_attempt(
    *,
    tenant_id: uuid.UUID,
    request_id: uuid.UUID,
    attempt: int,
    outcome: str,
    model: str,
    provider: str,
    input_tokens: int,
    output_tokens: int,
    cost_usd: Decimal,
    platform_only: bool,
) -> dict[str, Any]:
    return await command(
        tenant_id,
        request_id,
        action="measured",
        attempt=attempt,
        outcome=outcome,
        model=model,
        provider=provider,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=str(cost_usd),
        platform_only=platform_only,
    )


async def finish(
    *,
    tenant_id: uuid.UUID,
    request_id: uuid.UUID,
    status: str,
    reason: str | None,
    result: ReviewResult | None,
    attempts: int,
    model_used: str | None,
    input_tokens: int,
    output_tokens: int,
    cost_usd: Decimal,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": "finish",
        "status": status,
        "reason": reason,
        "attempts": attempts,
        "model_used": model_used,
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": str(cost_usd),
        },
    }
    if result is not None:
        payload["result"] = result.model_dump()
    return await command(tenant_id, request_id, **payload)