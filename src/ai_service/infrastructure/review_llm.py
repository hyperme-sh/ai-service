"""Structured reviewer completion with refusal detection."""

from __future__ import annotations

import json
from typing import Any

import httpx

from ai_service.domain.review_dtos import ReviewFinding, ReviewResult
from ai_service.infrastructure.review_config import ReviewerEndpoint


class ProviderRefusalError(Exception):
    """The provider refused to moderate the supplied content."""


class ReviewOutputError(Exception):
    """Reviewer returned an unusable outcome."""


_REFUSAL_MARKERS = (
    "content_policy",
    "content filter",
    "content_filter",
    "moderation",
    "safety system",
    "refused",
)


def _looks_like_refusal(status_code: int, body: str) -> bool:
    if status_code in (400, 403, 422):
        lowered = body.lower()
        return any(marker in lowered for marker in _REFUSAL_MARKERS)
    return False


def _parse_findings(text: str) -> ReviewResult:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ReviewOutputError("invalid_json") from exc
    if not isinstance(payload, dict):
        raise ReviewOutputError("invalid_shape")
    raw = payload.get("findings")
    if not isinstance(raw, list):
        raise ReviewOutputError("missing_findings")
    findings: list[ReviewFinding] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ReviewOutputError("invalid_finding")
        findings.append(ReviewFinding.model_validate(item))
    return ReviewResult(findings=findings)


async def review_completion(
    *,
    reviewer: ReviewerEndpoint,
    system_prompt: str,
    review_input: dict[str, Any],
) -> tuple[ReviewResult, int, int]:
    url = reviewer.base_url.rstrip("/") + "/chat/completions"
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if reviewer.api_key:
        headers["Authorization"] = f"Bearer {reviewer.api_key}"
    body = {
        "model": reviewer.model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": json.dumps({"review_input": review_input}, separators=(",", ":")),
            },
        ],
        "max_tokens": reviewer.max_output_tokens,
        "response_format": {"type": "json_object"},
    }
    timeout = httpx.Timeout(reviewer.attempt_timeout_seconds)
    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
        try:
            response = await client.post(url, json=body, headers=headers)
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise ReviewOutputError("timeout") from exc
        text = response.text
        if response.is_error:
            if _looks_like_refusal(response.status_code, text):
                raise ProviderRefusalError(text[:500])
            raise ReviewOutputError(f"upstream_{response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise ReviewOutputError("invalid_upstream") from exc
    content = data["choices"][0]["message"]["content"]
    if not isinstance(content, str):
        raise ReviewOutputError("invalid_content")
    usage = data.get("usage") or {}
    inp = int(usage.get("prompt_tokens") or 0)
    out = int(usage.get("completion_tokens") or 0)
    return _parse_findings(content), inp, out