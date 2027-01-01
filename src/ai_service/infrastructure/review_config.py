"""Operator configuration for AIuditor platform reviews."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, ValidationError

from ai_service.domain.review_dtos import ReviewerRole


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
    self_hosted: bool = False
    latency_ms: int = 0
    capabilities: dict[str, int] = field(default_factory=dict)
    data_handling: dict[str, Any] = field(default_factory=dict)
    trust_labels: tuple[str, ...] = ()
    reviewer_role: ReviewerRole | None = None
    prompt_version: str | None = None


class ReviewRegistry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    aiuditor_capability_floor: dict[str, NonNegativeInt] = {}
    decision_capability_floors: dict[str, dict[str, NonNegativeInt]] = {}
    estimated_input_tokens: NonNegativeInt = 2200
    estimated_output_tokens: NonNegativeInt = 150


@dataclass(frozen=True)
class ReviewPolicy:
    version: str
    funding_enabled: bool
    reviewers: tuple[ReviewerEndpoint, ...]
    system_prompt: str
    prompts_by_version: dict[str, str]
    registry: ReviewRegistry | None = None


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


def _capability_map(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    parsed: dict[str, int] = {}
    for key, value in raw.items():
        try:
            parsed[str(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return parsed


def _data_handling_map(raw: Any) -> dict[str, Any]:
    return dict(raw) if isinstance(raw, dict) else {}


def _load_registry(data: dict[str, Any]) -> ReviewRegistry | None:
    if "registry" not in data:
        return None
    try:
        return ReviewRegistry.model_validate(data["registry"])
    except ValidationError as exc:
        error = exc.errors(include_input=False)[0]
        path = ".".join(["registry", *map(str, error["loc"])])
        raise HTTPException(503, f"Invalid AI_REVIEW_POLICY_JSON {path}: {error['msg']}") from exc


class _RoleSettings(BaseModel):
    """Explicit roles never inherit an unrelated provider URL or API key."""

    model_config = ConfigDict(strict=True, str_strip_whitespace=True, allow_inf_nan=False)

    reviewer_role: ReviewerRole
    model: str = Field(min_length=1)
    base_url: str = Field(min_length=1)
    prompt_version: str = Field(min_length=1)
    max_output_tokens: int = Field(default=256, gt=0)
    attempt_timeout_seconds: float = Field(default=30, gt=0)
    self_hosted: bool = False
    local_only: bool = False
    moderation_permitted: bool = True
    api_key_env: str | None = Field(default=None, min_length=1)


def _role_settings(entry: dict, index: int, prompts: dict) -> _RoleSettings:
    def invalid(field: str) -> HTTPException:
        return HTTPException(503, f"Invalid AI_REVIEW_POLICY_JSON reviewers.{index}.{field}")

    try:
        settings = _RoleSettings.model_validate(entry)
    except ValidationError as exc:
        raise invalid(str(exc.errors(include_input=False)[0]["loc"][0])) from exc
    prompt = prompts.get(settings.prompt_version)
    if settings.prompt_version == "default" or not isinstance(prompt, str) or not prompt.strip():
        raise invalid("prompt_version")
    if settings.self_hosted != (settings.reviewer_role == "lab"):
        raise invalid("self_hosted")
    if settings.reviewer_role == "consult" and settings.local_only:
        raise invalid("local_only")
    if settings.api_key_env and not os.getenv(settings.api_key_env, "").strip():
        raise invalid("api_key_env")
    return settings


def load_review_policy() -> ReviewPolicy:
    """Load versioned operator review policy from AI_REVIEW_POLICY_JSON."""
    data = _load_json_env("AI_REVIEW_POLICY_JSON")
    version = str(data.get("version") or "0")
    funding_enabled = data.get("funding", {}).get("enabled", True) is not False
    prompts = data.get("prompts") or {}
    if not isinstance(prompts, dict):
        raise HTTPException(503, "Invalid AI_REVIEW_POLICY_JSON prompts")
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
    for index, entry in enumerate(data.get("reviewers") or []):
        if not isinstance(entry, dict):
            continue
        role = None
        if "reviewer_role" in entry:
            settings = _role_settings(entry, index, prompts)
            role = settings.reviewer_role
            entry.update(settings.model_dump())
            entry["max_output_tokens"] = min(settings.max_output_tokens, 256)
        model = str(entry.get("model") or "").strip()
        if not model:
            continue
        base_url = str(entry.get("base_url") or os.getenv("AI_UPSTREAM_BASE_URL", "")).strip()
        if not base_url:
            continue
        trust_raw = entry.get("trust_labels") or []
        trust_labels = tuple(str(label) for label in trust_raw if str(label)) if isinstance(trust_raw, list) else ()
        reviewers.append(
            ReviewerEndpoint(
                model=model,
                provider=str(entry.get("provider") or "unknown"),
                base_url=base_url,
                reviewer_role=role,
                prompt_version=entry.get("prompt_version") if role else None,
                api_key=_api_key(entry) if not role or entry.get("api_key_env") else "",
                moderation_permitted=entry.get("moderation_permitted", True) is not False,
                local_only=entry.get("local_only", False) is True,
                max_output_tokens=int(entry.get("max_output_tokens") or 150),
                attempt_timeout_seconds=float(entry.get("attempt_timeout_seconds") or 30),
                self_hosted=entry.get("self_hosted", False) is True,
                latency_ms=max(0, int(entry.get("latency_ms") or 0)),
                capabilities=_capability_map(entry.get("capabilities")),
                data_handling=_data_handling_map(entry.get("data_handling")),
                trust_labels=trust_labels,
            )
        )
    return ReviewPolicy(
        version=version,
        funding_enabled=funding_enabled,
        reviewers=tuple(reviewers),
        system_prompt=default_prompt,
        prompts_by_version=prompts_by_version,
        registry=_load_registry(data),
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
        if reviewer.reviewer_role is not None or not reviewer.moderation_permitted:
            continue
        if local_only and not reviewer.local_only:
            continue
        return reviewer
    return None