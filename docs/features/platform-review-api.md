# Platform review API (`POST /internal/v1/reviews`)

Cross-service design: [hyperme-sh/docs `design/ai-service.md`](https://github.com/hyperme-sh/docs/blob/main/design/ai-service.md) and [AIuditor content review](https://github.com/hyperme-sh/docs/blob/main/design/aiuditor-content-review.md#ai-service-contract-summary).

## Purpose

AIuditor calls this synchronous internal route after deterministic checks and its tunable filter escalate a request. ai-service runs one operator-configured reviewer under a platform-funded execution grant, records attempt metadata in Plane (no prompts or findings stored in Plane), and returns a structured outcome. Customer-facing `/api/v1/ai/*` inference routes are unchanged.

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

Cross-service registry design: [hyperme-sh/docs `design/ai-service.md`](https://github.com/hyperme-sh/docs/blob/main/design/ai-service.md) (model registry, capability floors, and selection).

### Model registry (HM-046)

When the policy includes a top-level `registry` object, ai-service selects among qualifying reviewers by estimated cost instead of configuration order. Rates always come from Plane `AI_REVIEW_MODEL_COSTS_JSON` through `POST /api/v1/hypermesh/internal/ai/{tenant}/model-rates` ([Plane AI review journal](https://github.com/hyperme-sh/plane/blob/main/docs/features/ai-review-journal.md)). Entries do not embed prices.

| `registry` field | Meaning |
| --- | --- |
| `aiuditor_capability_floor` | Minimum capability levels for `aiuditor.review` and `aiuditor.internal_evaluation` |
| `decision_capability_floors` | Per `decision.*` class floors (used when those classes ship) |
| `estimated_input_tokens` / `estimated_output_tokens` | Token assumptions for ranking only (default 2200 / 150) |

Each reviewer may include registry metadata: `capabilities` (map of level per dimension), `self_hosted` (Hypermesh-operated hardware), `latency_ms` (tie-breaker), optional `data_handling` constraints, and `trust_labels` (listed only; not used in selection). Policies without `registry` keep first-match selection for backward compatibility.

Selection filters on moderation permission, `subject.local_only`, capability floors, and data handling; drops models Plane cannot rate; prefers qualifying self-hosted models; then picks the lowest estimated attempt cost (including `complete_flat_usd`); ties favor self-hosted, then lower `latency_ms`. If no reviewer qualifies, the service returns `deterministic_only`. If all qualifying models lack rates, HTTP 503 names the models and `AI_REVIEW_MODEL_COSTS_JSON`.

The registry must be an object containing only the fields above. Floors map capabilities to nonnegative integer levels and token estimates must be nonnegative integers. Invalid settings return HTTP 503 with the configuration path when the policy loads. Each successful Plane response must contain exactly the requested model IDs, three finite nonnegative decimal strings per model and a boolean `via_default`. An invalid response returns HTTP 503 identifying the affected IDs or field. These failures occur before any model call.

`begin_attempt` includes the selected `model` so Plane verifies that rate before any upstream call. Plane `503` responses name the model and `AI_REVIEW_MODEL_COSTS_JSON` when configuration or rates are missing.

Both funding controls apply: `funding.enabled` in `AI_REVIEW_POLICY_JSON` and Plane `AI_REVIEW_FUNDING_ENABLED`. When customer review funding is disabled, ai-service finishes a rules-only session without requiring rates.

## Retry and cost

- Provider **refusal** (HTTP error, `message.refusal`, or `finish_reason: content_filter`): `refused`, no retry.
- **Timeout / invalid JSON / schema / malformed upstream:** record measured tokens when the provider reported them; failed first attempts are **platform-only** for `aiuditor.review`; only requests without a role retry once when `deadline_at` allows; then `unavailable`.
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
| `begin_attempt` | `attempt` (1 or 2), `platform_only` (billing hint: true for `aiuditor.internal_evaluation`), optional `model` (selected reviewer; Plane verifies that model's rate) | `{accepted: true}`, `attempt_conflict`, or `503` when rates are missing |
| `model-rates` (separate route) | `models` (1–64 ids) | Per-model `input_per_million`, `output_per_million`, `complete_flat_usd`, `via_default` for registry selection |
| `measured` | `attempt`, `outcome`, `model`, `provider`, `input_tokens`, `output_tokens`, `platform_only` | `{cost_usd, platform_only}` — Plane computes `cost_usd` from tokens and class |
| `finish` | `status`, `reason`, `attempts`, `model_used`, `usage` | Complete session row (metadata only, never findings) |

Plane stores no review results. ai-service returns `result` only on the HTTP response for a call that just finished a successful model review.
## Role-specific reviews

Follow the [lab and consult design](https://github.com/hyperme-sh/docs/blob/main/design/ai-service.md#lab-first-checker-and-bounded-consult).
Set top-level `reviewer_role` to `lab` or `consult`. Omit it for the existing unassigned reviewer pool and retry policy.
AIuditor supplies distinct stable request IDs for the two sessions and a shared absolute `deadline_at`.
AIuditor owns prior-ruling checks, redaction, fallback and combining decisions. Shadow calls use separate internal evaluation sessions.

Each role entry requires its own model, base URL and named `prompt_version` in the policy's `prompts` map.
The operator prompt overrides caller preferences. Set `self_hosted` true for lab and false for consult.
Only a same-machine lab marked `local_only` can serve local-only traffic. Set `api_key_env` explicitly for authenticated endpoints.
Each session allows one attempt. Lab calls have at most three seconds and consult calls at most eight, bounded by the remaining deadline and operator timeout.
The API limits compact review input to 8,000 characters using AIuditor's four-character token estimate and caps provider output at 256 tokens.
A lab connection failure or 502/503 returns `deterministic_only` with `lab_unavailable`. Cancellation stops the provider request and records the failed attempt.

Role calls accept legacy findings or a strict result with `rulings` covering each trigger once.
Each ruling contains category, decision, severity (low/medium/high), a short reason_id and integer confidence from 0 to 100.
Optional conversation codes are steady, rising, falling and shifting. A consult may return `{"unable_to_judge":true}` without rulings.
Plane retains only metadata on replay.
