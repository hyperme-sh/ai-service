# Platform review API (`POST /internal/v1/reviews`)

Cross-service design: [hyperme-sh/docs `design/ai-service.md`](https://github.com/hyperme-sh/docs/blob/main/design/ai-service.md) and [AIuditor content review](https://github.com/hyperme-sh/docs/blob/main/design/aiuditor-content-review.md#ai-service-contract-summary).

## Purpose

AIuditor calls this synchronous internal route after deterministic checks and its tunable filter escalate a request. ai-service runs one operator-configured full third-party reviewer under a platform-funded execution grant, records attempt metadata in Plane (no prompts or findings stored in Plane), and returns a structured outcome. Customer-facing `/api/v1/ai/*` inference routes are unchanged.

## Callers and auth

- **Caller:** AIuditor service identity only (`AI_INTERNAL_REVIEW_CLIENT_ID`, default `aiuditor-service` in the JWT `azp` / `client_id` claim).
- **Headers:** `Authorization: Bearer <token>`, `X-Tenant-ID` matching `subject.tenant_id`.

## Request

| Field | Meaning |
| --- | --- |
| `request_id` | UUID for idempotency across retries |
| `review_class` | `aiuditor.review` (priced customer review) or `aiuditor.internal_evaluation` (platform-paid) |
| `subject` | Tenant and optional organization, lease, task, user identifiers; `local_only` when review must stay on-machine |
| `input` | Structured payload; must include `review_input` (untrusted). Optional `prompt_version` selects a configured prompt |
| `deadline_at` | Optional caller deadline; ai-service retries at most once only while time remains |

## Response

`request_id`, `status` (`decided`, `refused`, `deterministic_only`, `unavailable`), optional `reason`, structured `result` (`findings` with `category` and `decision`), `model_used`, `attempts`, and `usage` (`input_tokens`, `output_tokens`, `cost_usd`).

HTTP `409` when the same `request_id` is reused with different `input`. HTTP `422` when `input.review_input` is missing or invalid.

## Operator configuration

Set `AI_REVIEW_POLICY_JSON` with versioned reviewer entries (`model`, `provider`, `base_url`, `moderation_permitted`, `local_only`, timeouts) and optional prompt map. Third-party reviewers must have terms that permit content moderation.

## Retry and cost

- Provider **refusal:** `refused`, no retry and no alternate provider.
- **Timeout / invalid output:** record the first attempt as **platform-only** for `aiuditor.review`, retry once when `deadline_at` allows, then `unavailable` if needed.
- **`aiuditor.internal_evaluation`:** attempts count only toward platform totals; response `cost_usd` is zero.
- **Customer review (`aiuditor.review`):** `usage.cost_usd` is the non-platform attempt cost Plane returns (for pricing calibration).

## Rules-only paths

`deterministic_only` with reason `no_qualifying_model`, `review_funding_exhausted`, or `no_qualifying_reviewer` when configuration or funding leaves no qualifying reviewer. AIuditor continues on rules and heuristics and emits its rules-only event.

## Storage split

| System | Holds |
| --- | --- |
| Plane | Per-attempt accounting metadata (class, model, provider, tokens, cost, platform-only flag). No prompts or findings |
| ai-service | No review database; in-process serialization only |
| AIuditor | Verdicts, flags, replay of outcomes |

## Plane contract (`hyperme-sh/plane#218`)

ai-service calls `POST /api/v1/hypermesh/internal/ai/{tenant}/review-requests/{request_id}` with actions:

| Action | Role |
| --- | --- |
| `read` | Load session; `404` / `not_found` when absent |
| `prepare` | Register `input_fingerprint`, class, subject; `input_conflict` → HTTP 409 |
| `begin_attempt` | Reserve attempt index before model I/O (blocks replay from opening extra attempts) |
| `measured` | Record outcome, tokens, provider, `cost_usd`, `platform_only` |
| `finish` | Persist final status and response fields for idempotent replay |

Plane computes `cost_usd` from authoritative pricing data and returns it on `measured` / `finish`. Until Plane ships this journal, deploy ai-service and Plane together in environments that enable model-assisted review.