"""Lookup ai_agent_entitlements (RLS session must have tenant GUC set)."""

from __future__ import annotations

import hashlib
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from controlplane_db.models import AiAgentEntitlement


async def verify_agent_entitlement(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    buyer_id: uuid.UUID,
    purchase_id: uuid.UUID,
    license_key: str,
) -> bool:
    digest = hashlib.sha256(license_key.encode("utf-8")).hexdigest()
    res = await session.execute(
        select(AiAgentEntitlement.id).where(
            AiAgentEntitlement.tenant_id == tenant_id,
            AiAgentEntitlement.buyer_id == buyer_id,
            AiAgentEntitlement.purchase_id == purchase_id,
            AiAgentEntitlement.license_key_sha256 == digest,
        )
    )
    return res.scalar_one_or_none() is not None
