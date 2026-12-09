"""Apply agent entitlements from completed purchases."""

from __future__ import annotations

import hashlib
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from controlplane_api.event_types import PURCHASE_COMPLETED_V1
from controlplane_events.routing_consumer import RoutingControlPlaneConsumer
from controlplane_events.topics import CONTROLPLANE_EVENTS_V1
from api.infrastructure.persistence.db_session import get_session_maker
from controlplane_db.models import AiAgentEntitlement, MarketplaceListing
from controlplane_events.payloads.purchase_completed import PurchaseCompletedEvent

AI_SERVICE_EVENTS_GROUP = "ai-service-controlplane-events"


async def _set_tenant_guc(session: AsyncSession, tenant_id: uuid.UUID) -> None:
    from sqlalchemy import text

    await session.execute(
        text("SELECT set_config('app.current_tenant_id', :tid, true)"),
        {"tid": str(tenant_id)},
    )


def build_ai_event_consumers(database_url: str):
    async def on_purchase_completed(_envelope, payload: PurchaseCompletedEvent) -> None:
        tid = payload.tenant_id
        if not payload.license_key:
            return
        maker = get_session_maker()
        async with maker() as session:
            await _set_tenant_guc(session, tid)
            res = await session.execute(
                select(MarketplaceListing).where(
                    MarketplaceListing.id == payload.listing_id,
                    MarketplaceListing.tenant_id == tid,
                )
            )
            listing = res.scalar_one_or_none()
            if listing is None or listing.listing_type != "agent":
                return
            digest = hashlib.sha256(payload.license_key.encode("utf-8")).hexdigest()
            ent = AiAgentEntitlement(
                id=uuid.uuid4(),
                tenant_id=tid,
                buyer_id=payload.buyer_id,
                purchase_id=payload.purchase_id,
                listing_id=payload.listing_id,
                license_key_sha256=digest,
            )
            session.add(ent)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()

    routes = {
        PURCHASE_COMPLETED_V1: (PurchaseCompletedEvent, on_purchase_completed),
    }
    return RoutingControlPlaneConsumer(
        database_url,
        [CONTROLPLANE_EVENTS_V1],
        AI_SERVICE_EVENTS_GROUP,
        routes,
        client_id="ai-service-events",
    )
