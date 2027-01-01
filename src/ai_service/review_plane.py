"""Plane-backed review attempt journal for idempotency and metering."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from fastapi import HTTPException

from ai_service import plane
from ai_service.infrastructure.review_selection import (
    ModelRateQuote,
    unrated_model_from_detail,
)


_MODEL_RATES_BATCH_SIZE = 64


class ReviewPlaneError(Exception):
    def __init__(self, code: str, *, status_code: int = 409, detail: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status_code = status_code
        self.detail = detail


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
    model: str | None = None,
) -> None:
    body: dict[str, Any] = {
        "action": "begin_attempt",
        "attempt": attempt,
        "platform_only": platform_only,
    }
    if model is not None:
        body["model"] = model
    try:
        row = await plane.call(tenant_id, f"review-requests/{request_id}", body=body)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else ""
        if exc.status_code == 503:
            raise ReviewPlaneError("unavailable", status_code=503, detail=detail or None) from exc
        if detail == "attempt_conflict":
            raise ReviewPlaneError("attempt_conflict") from exc
        raise
    if row.get("accepted") is not True:
        raise ReviewPlaneError("attempt_conflict")


async def _lookup_model_rates_batch(
    tenant_id: uuid.UUID,
    model_ids: list[str],
) -> dict[str, ModelRateQuote]:
    pending = list(model_ids)
    tagged_rates: dict[str, ModelRateQuote] = {}
    while pending:
        try:
            reply = await plane.call(tenant_id, "model-rates", body={"models": pending})
        except HTTPException as exc:
            if exc.status_code != 503:
                raise
            detail = exc.detail if isinstance(exc.detail, str) else ""
            unrated = unrated_model_from_detail(detail)
            if unrated is not None and unrated in pending:
                pending.remove(unrated)
                if not pending:
                    return tagged_rates
                continue
            raise ReviewPlaneError("unavailable", status_code=503, detail=detail or None) from exc
        models = reply.get("models") if isinstance(reply, dict) else None
        try:
            if not isinstance(models, dict):
                raise ValueError("expected a models object")
            missing = sorted(set(pending) - models.keys())
            unknown = sorted(models.keys() - set(pending))
            if missing or unknown:
                raise ValueError(f"missing ids {missing}, unknown ids {unknown}")
            for model_id in pending:
                try:
                    tagged_rates[model_id] = ModelRateQuote.from_plane(models[model_id])
                except ValueError as exc:
                    raise ValueError(f"{model_id}: {exc}") from exc
        except ValueError as exc:
            raise ReviewPlaneError(
                "unavailable", status_code=503, detail=f"Invalid Plane model-rates response: {exc}"
            ) from exc
        break
    return tagged_rates


async def lookup_model_rates(
    tenant_id: uuid.UUID,
    model_ids: list[str],
) -> dict[str, ModelRateQuote]:
    if not model_ids:
        return {}
    unique = list(dict.fromkeys(model_ids))
    merged: dict[str, ModelRateQuote] = {}
    for offset in range(0, len(unique), _MODEL_RATES_BATCH_SIZE):
        chunk = unique[offset : offset + _MODEL_RATES_BATCH_SIZE]
        merged.update(await _lookup_model_rates_batch(tenant_id, chunk))
    if not merged:
        raise ReviewPlaneError(
            "unavailable",
            status_code=503,
            detail=f"No rate in AI_REVIEW_MODEL_COSTS_JSON for qualifying models: {', '.join(unique)}",
        )
    return merged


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
    attempts: int,
    model_used: str | None,
    input_tokens: int,
    output_tokens: int,
    cost_usd: Decimal,
) -> dict[str, Any]:
    return await command(
        tenant_id,
        request_id,
        action="finish",
        status=status,
        reason=reason,
        attempts=attempts,
        model_used=model_used,
        usage={
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": str(cost_usd),
        },
    )