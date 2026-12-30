"""Structured reviewer completion with refusal detection."""

from __future__ import annotations

import json
from typing import Any

import httpx
from pydantic import ValidationError

from ai_service.domain.review_dtos import ReviewFinding, ReviewResult
from ai_service.infrastructure.review_config import ReviewerEndpoint


class ProviderRefusalError(Exception):
    """The provider refused to moderate the supplied content."""

    def __init__(self, message: str, *, input_tokens: int = 0, output_tokens: int = 0) -> None:
        super().__init__(message)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


class ReviewOutputError(Exception):
    """Reviewer returned an unusable outcome."""

    def __init__(self, code: str, *, input_tokens: int = 0, output_tokens: int = 0) -> None:
        super().__init__(code)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


_REFUSAL_MARKERS = (
    "content_policy",
    "content filter",
    "content_filter",
    "moderation",
    "safety system",
    "refused",
)

_REFUSAL_FINISH_REASONS = frozenset({"content_filter"})


def _looks_like_refusal(status_code: int, body: str) -> bool:
    if status_code in (400, 403, 422):
        lowered = body.lower()
        return any(marker in lowered for marker in _REFUSAL_MARKERS)
    return False


def _usage_tokens(data: dict) -> tuple[int, int]:
    usage = data.get("usage") or {}
    return int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)


def _message_refused(message: dict) -> bool:
    refusal = message.get("refusal")
    if refusal is not None and str(refusal).strip():
        return True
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
        try:
            findings.append(ReviewFinding.model_validate(item))
        except ValidationError as exc:
            raise ReviewOutputError("invalid_finding_schema") from exc
    return ReviewResult(findings=findings)


def _extract_choice(data: dict) -> tuple[dict, dict]:
    try:
        choice = data["choices"][0]
    except (KeyError, IndexError, TypeError) as exc:
        raise ReviewOutputError("invalid_upstream") from exc
    if not isinstance(choice, dict):
        raise ReviewOutputError("invalid_upstream")
    message = choice.get("message")
    if not isinstance(message, dict):
        raise ReviewOutputError("invalid_upstream")
    return choice, message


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
        except httpx.TimeoutException as exc:
            raise ReviewOutputError("timeout") from exc
        except httpx.NetworkError as exc:
            raise ReviewOutputError("timeout") from exc
        except httpx.HTTPError as exc:
            raise ReviewOutputError("upstream_protocol") from exc
        text = response.text
        if response.is_error:
            if _looks_like_refusal(response.status_code, text):
                raise ProviderRefusalError(text[:500])
            raise ReviewOutputError(f"upstream_{response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise ReviewOutputError("invalid_upstream") from exc
        if not isinstance(data, dict):
            raise ReviewOutputError("invalid_upstream")
        inp, out = _usage_tokens(data)
        try:
            choice, message = _extract_choice(data)
        except ReviewOutputError as exc:
            exc.input_tokens = inp
            exc.output_tokens = out
            raise
        if choice.get("finish_reason") in _REFUSAL_FINISH_REASONS or _message_refused(message):
            raise ProviderRefusalError("provider_refused", input_tokens=inp, output_tokens=out)
        content = message.get("content")
        if not isinstance(content, str):
            raise ReviewOutputError("invalid_content", input_tokens=inp, output_tokens=out)
        try:
            result = _parse_findings(content)
        except ReviewOutputError as exc:
            exc.input_tokens = inp
            exc.output_tokens = out
            raise
        return result, inp, out