# AI persistence through Plane

Configure HYPERMESH_PLANE_URL (or PLANE_SERVICE_URL) and PLANE_AI_TOKEN.
Plane owns the accounting journal, funding settings and model limits. AI checks
tenant, ACL and organization authority before invoking the model. Reuse the
same request UUID after a delivery failure to retry the stored measurement.

EVENTS_URL and AI_EVENTS_TOKEN identify the ai-service producer. AI forwards
the immutable Plane envelope to POST /events before acknowledging its UUID.
For purchases, route authenticated Marketplace deliveries to /internal/events
using AI_MARKETPLACE_EVENTS_TOKEN. The separate PLANE_AI_PURCHASE_TOKEN
authorizes recording the license hash after Plane verifies the listing.
