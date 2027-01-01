"""HTTP DTOs for the internal platform review API."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from spanopticon_models._config import model_config_contracts

ReviewerRole = Literal["lab", "consult"]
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
    reviewer_role: ReviewerRole | None = None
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


class ReviewRuling(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    category: str = Field(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9_]*$")
    decision: FindingDecision
    severity: Literal["low", "medium", "high"]
    reason_id: str = Field(max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    confidence: int = Field(ge=0, le=100)


class StructuredReview(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    rulings: list[ReviewRuling]
    conversation: Literal["steady", "rising", "falling", "shifting"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    unable_to_judge: StrictBool | None = Field(default=None, exclude_if=lambda value: value is None)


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
    result: ReviewResult | StructuredReview | None = None
    model_used: str | None = None
    attempts: int = Field(..., ge=0)
    usage: ReviewUsage