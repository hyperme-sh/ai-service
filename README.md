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

Set `ACCOUNTING_BACKEND` to `internal`, `none`, or `http`. Configure `AI_ACCOUNTING_MODEL_INPUT_LIMITS_JSON` for the supported models. Each inference supplies a model and prompt. Clients can supply a request UUID for idempotent retries. The service assigns a fresh UUID when an existing client omits it. The service verifies tenant and model access, reserves token capacity, and records measured input and output token counts. A request UUID identifies one operation across retries. The inference response includes its accounting reference, measured quantity and contract cost in USD. History and tenant totals retain their cost fields.

The service writes inference history and the `tokens.used.v1` outbox event in the same database transaction. Apply the SQL files in `src/ai_service/migrations` in order before starting the service.

## Verify an Azure runtime release

The main-only **Publish the qualified runtime version to Azure** workflow
publishes the qualified image under the authorized `vX.Y.Z` in the release
registry. Supply the successful main `package.yml` run that qualified the version.
The publisher records the signed manifest and portable Sigstore bundle in its
successful run summary.

Decode the value labeled `ACR manifest base64` with the command below. Save the
**Verified Sigstore bundle** JSON block from the same run as
`runtime-release-bundle.json`. Set `WORKFLOW_SHA` to the full commit SHA of that
publishing workflow run. The manifest's `source_sha` identifies the image source.

```sh
printf '%s' "$MANIFEST_BASE64" | base64 -d > runtime-release-manifest.json
gh attestation trusted-root --hostname github.com > trusted-root.jsonl
repository_id=$(gh api repos/hyperme-sh/ai-service --jq '.id | tostring')
gh attestation verify runtime-release-manifest.json --repo hyperme-sh/ai-service \
  --bundle runtime-release-bundle.json --custom-trusted-root trusted-root.jsonl \
  --signer-workflow hyperme-sh/ai-service/.github/workflows/publish-azure-runtime.yml \
  --source-ref refs/heads/main --source-digest "$WORKFLOW_SHA" \
  --signer-digest "$WORKFLOW_SHA" --format json |
  jq -e --arg id "$repository_id" \
    '[.[].verificationResult.signature.certificate.sourceRepositoryIdentifier] == [$id]'
```

Confirm that the manifest's `test_run_id` names a successful `package.yml`
run for `source_sha`. For an authorized promotion, use
`docker buildx imagetools inspect IMAGE:prod --format '{{printf "%s" .Manifest.Digest}}'`
or the selected minor tag and repeat for `latest` in both registries. Each
result must equal the signed manifest's `digest` for the promoted version.
Deploy and pull using the selected tag.

## Container image selection

Container builds and CI select images by version or channel tag. CI checks
Dockerfiles, Compose files, and workflow image declarations for digest selectors.
A resolved digest may be recorded as provenance.
