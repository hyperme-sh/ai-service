"""The caller describes a route. Policy and billing come from service lookups."""
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

ModelId = Annotated[str, Field(min_length=1, max_length=256)]


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Subject(StrictBody):
    tenant_id: UUID
    task_id: UUID | None = None
    local_only: bool = Field(default=False, strict=True)


class Candidate(StrictBody):
    model_id: ModelId
    provider: str = Field(min_length=1, max_length=128)
    locality: Literal["local", "remote"]
    tier: str = Field(min_length=1, max_length=128)


class RouteInput(StrictBody):
    prompt_class: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    purpose: Literal["renter", "ir", "service"] = "renter"
    connection_id: UUID | None = None
    current_model: ModelId
    candidates: list[Candidate] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def same_tier(self):
        ids = {item.model_id for item in self.candidates}
        if len(ids) != len(self.candidates) or self.current_model not in ids:
            raise ValueError("Expected distinct candidates including the current model")
        if len({item.tier for item in self.candidates}) != 1:
            raise ValueError("A review covers a single tier")
        return self


class PricingInput(StrictBody):
    pool_id: str = Field(min_length=1, max_length=128)
    current_cents: int = Field(strict=True, ge=0, le=10**9)
    utilization_bps: int = Field(strict=True, ge=0, le=10000)


class PricingAdvice(StrictBody):
    direction: Literal["increase", "hold", "decrease"]


class Decision(StrictBody):
    request_id: UUID
    decision_class: str = Field(min_length=1, max_length=64)
    subject: Subject
    input: RouteInput | PricingInput
    deadline_at: AwareDatetime | None = None


class Suggestion(StrictBody):
    model_id: ModelId


class Response(StrictBody):
    request_id: UUID
    status: str = Field(max_length=64)
    replayed: bool = False
    result: Suggestion | PricingAdvice | None = None
