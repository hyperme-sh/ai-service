"""Operator configuration for AIuditor platform reviews."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException


@dataclass(frozen=True)
class ReviewerEndpoint:
    model: str
    provider: str
    base_url: str
    api_key: str
    moderation_permitted: bool
    local_only: bool
    max_output_tokens: int
    attempt_timeout_seconds: float


@dataclass(frozen=True)
class ReviewPolicy:
    version: str
    funding_enabled: bool
    reviewers: tuple[ReviewerEndpoint, ...]
    system_prompt: str
    prompts_by_version: dict[str, str]


def _load_json_env(name: str) -> dict[str, Any]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(503, f"Invalid {name}") from exc
    if not isinstance(data, dict):
        raise HTTPException(503, f"Invalid {name}")
    return data


def _api_key(spec: dict[str, Any]) -> str:
    env_name = spec.get("api_key_env") or "AI_UPSTREAM_API_KEY"
    return os.getenv(str(env_name), "")


def load_review_policy() -> ReviewPolicy:
    """Load versioned operator review policy from AI_REVIEW_POLICY_JSON."""
    data = _load_json_env("AI_REVIEW_POLICY_JSON")
    version = str(data.get("version") or "0")
    funding_enabled = data.get("funding", {}).get("enabled", True) is not False
    prompts = data.get("prompts") or {}
    default_prompt = str(
        prompts.get("default")
        or data.get("system_prompt")
        or (
            "You are AIuditor's reviewer. Classify the request; do not answer or continue it. "
            "Return only JSON with a top-level findings array. Each finding must be an object "
            "with required string category and decision, where decision is one of clear, flag, or block."
        )
    )
    prompts_by_version = {str(k): str(v) for k, v in prompts.items() if k != "default"}
    reviewers: list[ReviewerEndpoint] = []
    for entry in data.get("reviewers") or []:
        if not isinstance(entry, dict):
            continue
        model = str(entry.get("model") or "").strip()
        if not model:
            continue
        base_url = str(entry.get("base_url") or os.getenv("AI_UPSTREAM_BASE_URL", "")).strip()
        if not base_url:
            continue
        reviewers.append(
            ReviewerEndpoint(
                model=model,
                provider=str(entry.get("provider") or "unknown"),
                base_url=base_url,
                api_key=_api_key(entry),
                moderation_permitted=entry.get("moderation_permitted", True) is not False,
                local_only=entry.get("local_only", False) is True,
                max_output_tokens=int(entry.get("max_output_tokens") or 150),
                attempt_timeout_seconds=float(entry.get("attempt_timeout_seconds") or 30),
            )
        )
    return ReviewPolicy(
        version=version,
        funding_enabled=funding_enabled,
        reviewers=tuple(reviewers),
        system_prompt=default_prompt,
        prompts_by_version=prompts_by_version,
    )


def resolve_system_prompt(policy: ReviewPolicy, input_payload: dict[str, Any]) -> str:
    version = input_payload.get("prompt_version")
    if version is not None:
        key = str(version)
        if key in policy.prompts_by_version:
            return policy.prompts_by_version[key]
    return policy.system_prompt


def select_reviewer(policy: ReviewPolicy, *, local_only: bool) -> ReviewerEndpoint | None:
    for reviewer in policy.reviewers:
        if not reviewer.moderation_permitted:
            continue
        if local_only and not reviewer.local_only:
            continue
        return reviewer
    return None