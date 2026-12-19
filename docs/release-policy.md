# Release compatibility

Owner CI checks the source version and qualifies the runtime image. The owner
publisher verifies the requested tag, the source version, and the successful
qualification run before publication. Spanopticon admits the published image
through its own [release workflow](https://github.com/hyperme-sh/spanopticon/blob/main/docs/releases.md).

Container tags and promotion rules follow
[FyberLabs/infra `AGENTS.md`](https://github.com/FyberLabs/infra/blob/main/AGENTS.md)
(R10–R12). This repository publishes `latest` and per-commit `sha-*` aliases on
qualified main merges; authorized `vX.Y.Z` tags are mirrored at release time.