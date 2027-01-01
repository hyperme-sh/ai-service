# Platform decisions

[HM-046 design](https://github.com/hyperme-sh/docs/blob/main/design/ai-service.md)

Conductor sends a service bearer matching `AI_CONDUCTOR_CLIENT_ID` and a matching
`X-Tenant-ID` to `POST /internal/v1/decisions`. Keep AIuditor's review client
separate. Conductor receives `decision.model_review`.

```json
{
  "request_id": "ec5103b4-138d-4d02-b591-d3a9e3fc5710",
  "decision_class": "decision.model_review",
  "subject": {"tenant_id": "56d70036-392e-4a51-933e-167cb59d4319", "local_only": false},
  "input": {
    "prompt_class": "chat",
    "current_model": "example",
    "candidates": [{"tier": "standard", "model_id": "example", "provider": "fixture", "locality": "remote"}]
  }
}
```

Use an optional timezone-aware `deadline_at`. Supply up to 64 unique models in
one tier. Conductor keeps the first `suggested` result (`result.model_id`) and
performs its final AIuditor check. Keep deterministic routing on any other
status, error or metadata-only replay. Never request advice while applying it.

Configure the class floor under `AI_REVIEW_POLICY_JSON.registry.decision_capability_floors`.
The service filters route and reviewer candidates through the deterministic
policy endpoint at `AIUDITOR_URL` with the dedicated
`AIUDITOR_AI_SERVICE_READER_TOKEN` in `X-Internal-Token`. The subject tenant
sets both `X-Tenant-ID` and `subject.tenant_id`.
Cheapest eligible reviewer wins, then self-hosting and latency. There is one
attempt and no external retry.

Plane stores only metadata, keyed by tenant, caller, class and request UUID.
Background calls omit the task. Customer calls require a linked `subject.task_id`
and an active [issuer binding](https://github.com/hyperme-sh/plane/blob/main/docs/features/ai-decision-journal.md#issuer-task-binding)
from Plane migration 0085. Unknown or expired tasks return unavailable
before any inference. Only the trusted issuer can create the binding.
Hourly and customer-key work is tracked separately from token charges. Failed
attempts are platform costs.

## Pricing advice

Only AI_PRICING_CLIENT_ID can call decision.pricing_advice. Supply a pool_id,
current_cents (0 through one billion) and utilization_bps (0 through 10000).
The service checks the service-purpose deterministic verdict and class floor.
A suggestion contains only a direction of increase, hold or decrease. The
caller retains it separately from deterministic quotes and published prices.
Deployment requires Plane support for the class and a separate Pricing identity.

## Model selection

Conductor can request decision.model_selection with the route input above.
The task context identifies capable execution models and an optional pinned
selector. A single permitted capable candidate requires zero model calls.
For multiple candidates the pinned selector may fall below the operator
capability floor but still needs permission, locality and a rate. Invalid
pinned output returns deterministic_fallback. Conductor owns the final
capability, budget and AIuditor checks. Activation depends on Plane support.
