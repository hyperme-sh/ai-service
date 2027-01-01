"""Registry-based reviewer qualification and cost-ranked selection."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from ai_service.domain.review_dtos import ReviewerRole
from ai_service.infrastructure.review_config import ReviewPolicy, ReviewerEndpoint

_MODEL_UNRATED = re.compile(r"model '([^']+)' has no rate in AI_REVIEW_MODEL_COSTS_JSON")


@dataclass(frozen=True)
class ModelRateQuote:
    input_per_million: Decimal
    output_per_million: Decimal
    complete_flat_usd: Decimal

    @classmethod
    def from_plane(cls, row: dict[str, Any]) -> ModelRateQuote:
        if not isinstance(row, dict):
            raise ValueError("expected a rate object")
        if not isinstance(row.get("via_default"), bool):
            raise ValueError("via_default must be a boolean")

        def price(field: str) -> Decimal:
            raw = row.get(field)
            if not isinstance(raw, str):
                raise ValueError(f"{field} must be a decimal string")
            try:
                value = Decimal(raw)
            except InvalidOperation as exc:
                raise ValueError(f"{field} is not a decimal") from exc
            if not value.is_finite() or value < 0:
                raise ValueError(f"{field} must be finite and nonnegative")
            return value

        return cls(price("input_per_million"), price("output_per_million"), price("complete_flat_usd"))


def capability_floor_for_class(policy: ReviewPolicy, review_class: str) -> dict[str, int]:
    registry = policy.registry
    if registry is None:
        return {}
    if review_class.startswith("decision."):
        return dict(registry.decision_capability_floors.get(review_class, {}))
    return dict(registry.aiuditor_capability_floor)


def meets_capability_floor(reviewer: ReviewerEndpoint, floor: dict[str, int]) -> bool:
    if not floor:
        return True
    caps = reviewer.capabilities
    return all(caps.get(name, 0) >= level for name, level in floor.items())


def meets_data_handling(reviewer: ReviewerEndpoint, *, local_only: bool) -> bool:
    handling = reviewer.data_handling
    if handling.get("forbids_remote_inference") is True and not reviewer.local_only:
        return False
    if not reviewer.local_only and handling.get("remote_inference_permitted") is False:
        return False
    if local_only and not reviewer.local_only:
        return False
    return True


def qualify_reviewers(
    policy: ReviewPolicy,
    *,
    local_only: bool,
    review_class: str,
    reviewer_role: ReviewerRole | None = None,
) -> list[ReviewerEndpoint]:
    floor = capability_floor_for_class(policy, review_class)
    qualified: list[ReviewerEndpoint] = []
    for reviewer in policy.reviewers:
        if reviewer.reviewer_role != reviewer_role or not reviewer.moderation_permitted:
            continue
        if not meets_data_handling(reviewer, local_only=local_only):
            continue
        if local_only and not reviewer.local_only:
            continue
        if not meets_capability_floor(reviewer, floor):
            continue
        qualified.append(reviewer)
    return qualified


def estimated_attempt_cost(
    rate: ModelRateQuote,
    *,
    input_tokens: int,
    output_tokens: int,
) -> Decimal:
    million = Decimal(1_000_000)
    if rate.complete_flat_usd > 0:
        return rate.complete_flat_usd
    return (
        Decimal(input_tokens) * rate.input_per_million / million
        + Decimal(output_tokens) * rate.output_per_million / million
    )


def select_cheapest_reviewer(
    candidates: list[ReviewerEndpoint],
    rates: dict[str, ModelRateQuote],
    policy: ReviewPolicy,
    *,
    prefer_self_hosted: bool = True,
) -> ReviewerEndpoint | None:
    registry = policy.registry
    if registry is None or not candidates:
        return None
    input_tokens = registry.estimated_input_tokens
    output_tokens = registry.estimated_output_tokens
    priced: list[tuple[ReviewerEndpoint, Decimal]] = []
    for reviewer in candidates:
        quote = rates.get(reviewer.model)
        if quote is None:
            continue
        priced.append((reviewer, estimated_attempt_cost(quote, input_tokens=input_tokens, output_tokens=output_tokens)))
    if not priced:
        return None

    self_hosted = [pair for pair in priced if pair[0].self_hosted]
    pool = self_hosted if prefer_self_hosted and self_hosted else priced

    def sort_key(item: tuple[ReviewerEndpoint, Decimal]) -> tuple[Decimal, int, int, str]:
        reviewer, cost = item
        latency = reviewer.latency_ms if reviewer.latency_ms > 0 else 2**31 - 1
        return (cost, 0 if reviewer.self_hosted else 1, latency, reviewer.model)

    pool.sort(key=sort_key)
    cheapest_cost = pool[0][1]
    tied = [item for item in pool if item[1] == cheapest_cost]
    tied.sort(
        key=lambda item: (
            0 if item[0].self_hosted else 1,
            item[0].latency_ms if item[0].latency_ms > 0 else 2**31 - 1,
            item[0].model,
        )
    )
    return tied[0][0]


def unrated_model_from_detail(detail: str) -> str | None:
    match = _MODEL_UNRATED.search(detail)
    if match:
        return match.group(1)
    return None
