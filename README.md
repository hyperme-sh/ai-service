# AI service

Tenant-authorized inference with integer token accounting, model entitlements,
and transactional usage events. Runtime is src/ai_service; factory is
ai_service.app.create_app. The embedded version remains 0.1.0.

## Development

Python 3.13 and uv 0.11.26 are required. Run
`bash scripts/check-package.sh --fixtures` for source, installed-wheel and
rebuilt-source unit/contracts. Verified dependency fixtures are temporary build
inputs, not service release distributions. Integration and e2e run only in the
central scheduled ai-service-installed lane, including the installed SDK contract.

## Inference and accounting

The AI client always uses Plane. In the Plane runtime, set `AI_ACCOUNTING_BACKEND` to `internal`, `none`, or `http`. Configure `AI_ACCOUNTING_MODEL_INPUT_LIMITS_JSON` for the supported models. Each inference supplies a model and prompt. Clients can supply a request UUID for idempotent retries. The service assigns a fresh UUID when an existing client omits it. The service verifies tenant and model access, reserves token capacity, and records measured input and output token counts. A request UUID identifies one operation across retries. The inference response includes its accounting reference, measured quantity and contract cost in USD. History and tenant totals retain their cost fields.

Plane stores inference history and the `tokens.used.v1` outbox record together. See [the Plane integration](docs/features/plane.md) for deployment settings.

## Marketplace event delivery

The application mounts `POST /internal/events` at startup. The Marketplace
HTTP relay sends `purchase.completed.v1` with the event UUID as the
`Idempotency-Key` and authenticates with `AI_MARKETPLACE_EVENTS_TOKEN`.
For licensed purchases, AI sends the license hash to Plane using the separate
`PLANE_AI_PURCHASE_TOKEN`. Retries use the same entitlement operation and
return Plane’s duplicate flag. No broker client or connection settings are
required.

## Automatic image publication

Each push to `main` builds the runtime and allocates the next Git patch tag
on the major.minor line declared in `pyproject.toml`. CI publishes that version
to `ghcr.io/hyperme-sh/ai-service/runtime` and `<ACR_NAME>.azurecr.io/ai-service`. Only the current main revision advances `latest`.
Retries keep existing versions. Missing versions and both current-main
`latest` aliases are written from this run's checked local build.
Registry write failures fail the run. Publication never depends on matching
image digests. Infra polls for TEST updates and manages production separately.

## Container image selection

Container builds and CI select images by explicit version tags. CI checks
Dockerfiles, Compose files, and workflow image declarations for digest selectors.
A resolved digest may be recorded as provenance.

Package versions use `MAJOR.MINOR.PATCH`. A PR may change the major or minor.
Main allocates the next patch automatically.
