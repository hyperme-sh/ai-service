# AI persistence through Plane

Configure HYPERMESH_PLANE_URL (or PLANE_SERVICE_URL) and PLANE_AI_TOKEN.
Plane owns the accounting journal, funding settings and model limits. AI checks
tenant, ACL and organization authority before invoking the model. Reuse the
same request UUID to recover a stored measurement after a connection failure.

Plane's HTTP relay sends tokens.used.v1 to Events from the transactional
outbox. Delivery retries use the same UUID and require no client replay.
For purchases, route authenticated Marketplace deliveries to /internal/events
using AI_MARKETPLACE_EVENTS_TOKEN. The separate PLANE_AI_PURCHASE_TOKEN
authorizes recording the license hash after Plane verifies the listing.
