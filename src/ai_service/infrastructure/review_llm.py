"""Structured reviewer completion with refusal detection."""

from __future__ import annotations

import json
from typing import Any

import httpx
from pydantic import ValidationError

from ai_service.domain.review_dtos import ReviewFinding, ReviewResult, ReviewerRole, StructuredReview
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
    usage = data.get("usage")
    if usage is None:
        return 0, 0
    if not isinstance(usage, dict):
        raise ReviewOutputError("invalid_usage")
    try:
        prompt = usage.get("prompt_tokens")
        completion = usage.get("completion_tokens")
        inp = int(prompt) if prompt is not None else 0
        out = int(completion) if completion is not None else 0
    except (TypeError, ValueError) as exc:
        raise ReviewOutputError("invalid_usage") from exc
    if inp < 0 or out < 0:
        raise ReviewOutputError("invalid_usage")
    return inp, out


def _required_triggered_categories(review_input: dict[str, Any]) -> set[str]:
    raw = review_input.get("triggered")
    if raw is None:
        return set()
    if not isinstance(raw, list):
        raise ReviewOutputError("invalid_triggered")
    categories: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            category = item.strip()
        elif isinstance(item, dict):
            value = item.get("category")
            category = value.strip() if isinstance(value, str) else ""
        else:
            raise ReviewOutputError("invalid_triggered")
        if not category:
            raise ReviewOutputError("invalid_triggered")
        categories.add(category)
    return categories


def _validate_findings_coverage(findings: list[ReviewFinding], review_input: dict[str, Any]) -> None:
    required = _required_triggered_categories(review_input)
    reported: set[str] = set()
    for finding in findings:
        if finding.category in reported:
            raise ReviewOutputError("duplicate_finding_category")
        reported.add(finding.category)
    if reported != required:
        raise ReviewOutputError("invalid_finding_coverage")


def _message_refused(message: dict) -> bool:
    refusal = message.get("refusal")
    if refusal is not None and str(refusal).strip():
        return True
    return False


def _parse_rulings(payload: dict, review_input: dict, role: ReviewerRole) -> StructuredReview:
    if any(value is None for value in payload.values()):
        raise ReviewOutputError("invalid_ruling_schema")
    if "unable_to_judge" in payload and role != "consult":
        raise ReviewOutputError("unexpected_consult_field")
    if payload.get("unable_to_judge") is True:
        payload.setdefault("rulings", [])
    try:
        result = StructuredReview.model_validate(payload)
    except ValidationError as exc:
        raise ReviewOutputError("invalid_ruling_schema") from exc
    if result.unable_to_judge:
        if result.rulings:
            raise ReviewOutputError("ambiguous_consult_result")
        return result
    categories = {item.category for item in result.rulings}
    if not categories or len(categories) != len(result.rulings):
        raise ReviewOutputError("invalid_ruling_categories")
    required = _required_triggered_categories(review_input)
    if not required.issubset(categories) or (role == "consult" and categories != required):
        raise ReviewOutputError("invalid_ruling_coverage")
    for item in result.rulings:
        if item.decision == "block" and item.category not in ("malware_intrusion", "self_harm"):
            raise ReviewOutputError("invalid_block_category")
    return result


def _parse_findings(
    text: str, review_input: dict[str, Any], role: ReviewerRole | None = None,
) -> ReviewResult | StructuredReview:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ReviewOutputError("invalid_json") from exc
    if not isinstance(payload, dict):
        raise ReviewOutputError("invalid_shape")
    if role and ("rulings" in payload or "unable_to_judge" in payload):
        return _parse_rulings(payload, review_input, role)
    if role and set(payload) != {"findings"}:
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
    _validate_findings_coverage(findings, review_input)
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


async def structured_completion(
    *,
    reviewer: ReviewerEndpoint,
    system_prompt: str,
    review_input: dict[str, Any],
) -> tuple[str, int, int]:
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
                "content": json.dumps({"review_input": review_input}, ensure_ascii=False, separators=(",", ":")),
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
            raise ReviewOutputError("lab_unavailable" if reviewer.reviewer_role == "lab" else "timeout") from exc
        except httpx.HTTPError as exc:
            raise ReviewOutputError("upstream_protocol") from exc
        text = response.text
        if response.is_error:
            if _looks_like_refusal(response.status_code, text):
                raise ProviderRefusalError(text[:500])
            if reviewer.reviewer_role == "lab" and response.status_code in (502, 503):
                raise ReviewOutputError("lab_unavailable")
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
        if reviewer.reviewer_role and choice.get("finish_reason") == "length":
            raise ReviewOutputError("incomplete", input_tokens=inp, output_tokens=out)
        content = message.get("content")
        if not isinstance(content, str):
            raise ReviewOutputError("invalid_content", input_tokens=inp, output_tokens=out)
        return content, inp, out


async def review_completion(
    *,
    reviewer: ReviewerEndpoint,
    system_prompt: str,
    review_input: dict[str, Any],
) -> tuple[ReviewResult | StructuredReview, int, int]:
    content, inp, out = await structured_completion(
        reviewer=reviewer, system_prompt=system_prompt, review_input=review_input,
    )
    try:
        if reviewer.reviewer_role and out > reviewer.max_output_tokens:
            raise ReviewOutputError("output_limit")
        result = _parse_findings(content, review_input, reviewer.reviewer_role)
    except ReviewOutputError as exc:
        exc.input_tokens = inp
        exc.output_tokens = out
        raise
    return result, inp, out
