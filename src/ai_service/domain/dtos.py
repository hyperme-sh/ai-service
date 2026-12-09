"""HTTP DTOs for AI inference."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal
from decimal import Decimal

from pydantic import BaseModel, Field, model_validator

from spanopticon_models._config import model_config_contracts
from spanopticon_models.http_common import Page


class InferenceRequest(BaseModel):
    model_config = model_config_contracts

    request_id: uuid.UUID = Field(default_factory=uuid.uuid4)
    billing_mode: Literal["none", "crypto"] = "none"
    budget_id: uuid.UUID | None = Field(default=None, description="Opaque budget reference.")
    prompt: str = Field(..., min_length=1, max_length=100_000)
    model: str = Field(..., min_length=1, max_length=256)
    max_tokens: int | None = Field(default=None, ge=1, le=128_000)
    purchase_id: uuid.UUID | None = Field(
        default=None,
        description="Marketplace purchase for agent listing; pair with license_key.",
    )
    license_key: str | None = Field(
        default=None,
        max_length=512,
        description="License from purchase.completed; required with purchase_id.",
    )

    @model_validator(mode="after")
    def _crypto_and_entitlement(self) -> InferenceRequest:
        if self.billing_mode == "crypto" and self.budget_id is None:
            raise ValueError("budget_id is required when billing_mode is crypto")
        has_p = self.purchase_id is not None
        has_l = bool(self.license_key and self.license_key.strip())
        if has_p != has_l:
            raise ValueError("purchase_id and license_key must be provided together")
        return self


class InferenceResponse(BaseModel):
    model_config = model_config_contracts

    text: str
    model: str
    input_tokens: int = Field(..., ge=0)
    output_tokens: int = Field(..., ge=0)
    cost_usd: Decimal = Field(..., ge=0)
    inference_id: uuid.UUID
    accounting_ref: str | None = None
    quantity: dict | None = None


class InferenceRecordResponse(BaseModel):
    """One row from ai_inference_records (usage history)."""

    model_config = model_config_contracts

    id: uuid.UUID
    created_at: datetime
    user_id: uuid.UUID
    model: str
    input_tokens: int = Field(..., ge=0)
    output_tokens: int = Field(..., ge=0)
    cost_usd: Decimal = Field(..., ge=0)
    billing_mode: str
    budget_id: uuid.UUID | None = None


class InferenceHistoryPage(Page[InferenceRecordResponse]):
    """Paginated inference usage for tenant."""


class TenantUsageSummaryResponse(BaseModel):
    model_config = model_config_contracts

    total_cost_usd: Decimal = Field(..., ge=0)
    total_input_tokens: int = Field(..., ge=0)
    total_output_tokens: int = Field(..., ge=0)
