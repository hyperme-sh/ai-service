# AI persistence through Plane

Configure HYPERMESH_PLANE_URL (or PLANE_SERVICE_URL) and, outside TEST, PLANE_AI_TOKEN.
In TEST set HYPERMESH_DEPLOYMENT_TIER=test. The worker uses the reconciled
AI_SERVICE_PRIVATE_KEY, KEYCLOAK_CLIENT_KEY_ID, KEYCLOAK_ISSUER and
KEYCLOAK_JWKS_URL for svc-ai-service. The plane.ai grant targets Plane only.
A 401 refresh preserves the request ID. Missing credentials fail with 503
even when the old bearer remains present. Restart workers on key rotation.
Plane owns the accounting journal, funding settings and model limits. AI checks
tenant, ACL and organization authority before invoking the model. Reuse the
same request UUID to recover a stored measurement after a connection failure.

Plane's HTTP relay sends tokens.used.v1 to Events from the transactional
outbox. Delivery retries use the same UUID and require no client replay.
For purchases, route authenticated Marketplace deliveries to /internal/events
using AI_MARKETPLACE_EVENTS_TOKEN. The separate PLANE_AI_PURCHASE_TOKEN
authorizes recording the license hash after Plane verifies the listing.

The standalone controlplane-service-tokens package supplies service authentication without changing the interactive Identity version.
