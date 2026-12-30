# Platform review API (`POST /internal/v1/reviews`)

Cross-service design: [hyperme-sh/docs `design/ai-service.md`](https://github.com/hyperme-sh/docs/blob/main/design/ai-service.md) and [AIuditor content review](https://github.com/hyperme-sh/docs/blob/main/design/aiuditor-content-review.md#ai-service-contract-summary).

## Purpose

AIuditor calls this synchronous internal route after deterministic checks and its tunable filter escalate a request. ai-service runs one operator-configured full third-party reviewer under a platform-funded execution grant, records attempt metadata in Plane (no prompts or findings stored in Plane), and returns a structured outcome. Customer-facing `/api/v1/ai/*` inference routes are unchanged.

**Deploy order ([infra R57](https://github.com/FyberLabs/infra/blob/main/AGENTS.md#r57-cross-repo-pr-ordering-and-feature-to-pr-shapes)):** merge and deploy [hyperme-sh/plane#218](https://github.com/hyperme-sh/plane/issues/218) (review journal) **before** this API is enabled. AIuditor keeps verdicts and replay state in its own database.

## Callers and auth

- **Caller:** AIuditor service identity only (`AI_INTERNAL_REVIEW_CLIENT_ID`, default `aiuditor-service` in the JWT `azp` / `client_id` claim).
- **Headers:** `Authorization: Bearer <token>`, `X-Tenant-ID` matching `subject.tenant_id`.

## Request

| Field | Meaning |
| --- | --- |
| `request_id` | UUID for idempotency across transport retries |
| `review_class` | `aiuditor.review` (priced customer review) or `aiuditor.internal_evaluation` (platform-paid) |
| `subject` | Tenant and optional organization, lease, task, user identifiers; `local_only` when review must stay on-machine |
| `input` | Structured payload; must include `review_input` (untrusted). Optional `prompt_version` selects a configured prompt |
| `deadline_at` | Optional caller deadline; ai-service retries at most once only while time remains |

## Response

`request_id`, `status` (`decided`, `refused`, `deterministic_only`, `unavailable`), optional `reason`, structured `result` (`findings` with `category` and `decision` when this call performed the model review), `model_used`, `attempts`, and `usage` (`input_tokens`, `output_tokens`, `cost_usd`).

HTTP `409` when the same `request_id` is reused with different `input`, or when a duplicate delivery arrives while a review is already in progress. HTTP `422` when `input.review_input` is missing or invalid.

### Idempotent replay

- **Same `request_id` and same input:** ai-service does not call the model again. It returns status, reason, usage, and attempts from Plane. `result` is omitted (`null`); AIuditor already persisted findings on the first successful response.
- **Same `request_id`, different input:** HTTP `409`.
- **In progress:** HTTP `409` so callers cannot open a second attempt; Plane `begin_attempt` enforces the same.

## Operator configuration

Set `AI_REVIEW_POLICY_JSON` with versioned reviewer entries (`model`, `provider`, `base_url`, `moderation_permitted`, `local_only`, timeouts) and optional prompt map. Third-party reviewers must have terms that permit content moderation.

## Retry and cost

- Provider **refusal** (HTTP error, `message.refusal`, or `finish_reason: content_filter`): `refused`, no retry.
- **Timeout / invalid JSON / schema / malformed upstream:** record measured tokens when the provider reported them; failed first attempts are **platform-only** for `aiuditor.review`; retry once when `deadline_at` allows; then `unavailable`.
- **`aiuditor.internal_evaluation`:** `begin_attempt` and successful `measured` use `platform_only: true`; response `cost_usd` is zero.
- **Customer review (`aiuditor.review`):** `usage.cost_usd` is the non-platform attempt cost Plane returns (for pricing calibration).

## Rules-only paths

`deterministic_only` with reason `no_qualifying_model`, `review_funding_exhausted`, or `no_qualifying_reviewer` when configuration or funding leaves no qualifying reviewer. AIuditor continues on rules and heuristics and emits its rules-only event.

## Storage split

| System | Holds |
| --- | --- |
| Plane | Per-attempt accounting metadata (class, model, provider, tokens, cost, `platform_only`). Session status for idempotency. **No prompts or findings** |
| ai-service | No review database |
| AIuditor | Verdicts, flags, replay of outcomes and findings |

## Plane contract (`hyperme-sh/plane#218`)

`POST /api/v1/hypermesh/internal/ai/{tenant}/review-requests/{request_id}` with `PLANE_AI_TOKEN` and matching `X-Tenant-ID`.

| Action | Body fields | Response / errors |
| --- | --- | --- |
| `read` | — | Session row: `stage`, `input_fingerprint`, `attempts_started`, and when `stage=complete` the final `status`, `reason`, `attempts`, `model_used`, `usage` (no `result`). `404` / `not_found` if absent |
| `prepare` | `input_fingerprint`, `review_class`, `subject` | `stage: prepared`, or `input_conflict` if fingerprint differs |
| `begin_attempt` | `attempt` (1 or 2), `platform_only` (billing hint: true for `aiuditor.internal_evaluation`) | `{accepted: true}` or `attempt_conflict` |
| `measured` | `attempt`, `outcome`, `model`, `provider`, `input_tokens`, `output_tokens`, `platform_only` | `{cost_usd, platform_only}` — Plane computes `cost_usd` from tokens and class |
| `finish` | `status`, `reason`, `attempts`, `model_used`, `usage` | Complete session row (metadata only, never findings) |

Plane stores no review results. ai-service returns `result` only on the HTTP response for a call that just finished a successful model review.