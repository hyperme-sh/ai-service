"""HTTP DTOs for the internal platform review API."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field

from spanopticon_models._config import model_config_contracts

ReviewClass = Literal["aiuditor.review", "aiuditor.internal_evaluation"]
ReviewStatus = Literal["decided", "refused", "deterministic_only", "unavailable"]
FindingDecision = Literal["clear", "flag", "block"]
DeterministicReason = Literal[
    "no_qualifying_model",
    "review_funding_exhausted",
    "no_qualifying_reviewer",
]


class ReviewSubject(BaseModel):
    model_config = model_config_contracts

    tenant_id: uuid.UUID
    organization_id: uuid.UUID | None = None
    lease_id: uuid.UUID | None = None
    task_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    local_only: bool = False


class ReviewRequest(BaseModel):
    model_config = model_config_contracts

    request_id: uuid.UUID
    review_class: ReviewClass
    subject: ReviewSubject
    input: dict[str, Any] = Field(..., description="Structured review input from AIuditor.")
    deadline_at: datetime | None = Field(
        default=None,
        description="Caller deadline; ai-service retries only while time remains before this instant.",
    )


class ReviewFinding(BaseModel):
    model_config = model_config_contracts

    category: str = Field(..., min_length=1, max_length=128)
    decision: FindingDecision


class ReviewResult(BaseModel):
    model_config = model_config_contracts

    findings: list[ReviewFinding]


class ReviewUsage(BaseModel):
    model_config = model_config_contracts

    input_tokens: int = Field(..., ge=0)
    output_tokens: int = Field(..., ge=0)
    cost_usd: Decimal = Field(..., ge=0)


class ReviewResponse(BaseModel):
    model_config = model_config_contracts

    request_id: uuid.UUID
    status: ReviewStatus
    reason: str | None = None
    result: ReviewResult | None = None
    model_used: str | None = None
    attempts: int = Field(..., ge=0)
    usage: ReviewUsage