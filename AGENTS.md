# Contributor guidance

Standing engineering, deployment, tagging, and AI workflow rules live in
[FyberLabs/infra `AGENTS.md`](https://github.com/FyberLabs/infra/blob/main/AGENTS.md).
Product design, architecture, and the feature roadmap live in
[hyperme-sh/docs](https://github.com/hyperme-sh/docs).

## This repository

The application lives in `src/ai_service`. Preserve tenant authorization, model
entitlements, integer usage accounting, and transactional event writes.

See [README.md](README.md) for development instructions. Run unit and contract
checks in CI.

A version tag identifies a release. Verify downloadable artifacts by their
complete digest. Keep per-file checksum manifests out of release contracts.
