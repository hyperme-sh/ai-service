"""Deliver immutable records from Plane and acknowledge only committed events."""
import os
from uuid import UUID

import httpx
from fastapi import HTTPException

from ai_service import plane


async def deliver(tenant, inference=None):
    batch = await plane.call(tenant, "outbox", params={"inference": str(inference)} if inference else None)
    for item in batch["items"]:
        event = str(UUID(item["event_id"]))
        envelope = item["envelope"]
        if (envelope["tenant_id"] != str(tenant) or envelope["service"] != "ai-service"
                or envelope["event_type"] != "tokens.used.v1"):
            raise HTTPException(503, "Unexpected outbox record")
        try:
            url = os.environ["EVENTS_URL"].rstrip("/") + "/events"
            headers = {"Authorization": "Bearer " + os.environ["AI_EVENTS_TOKEN"],
                       "Idempotency-Key": event}
            async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
                response = await client.post(url, headers=headers, json=item)
            response.raise_for_status()
            receipt = response.json()
            if receipt.get("event_id") != event or receipt.get("committed") is not True:
                raise ValueError
        except (KeyError, ValueError, AttributeError, httpx.HTTPError):
            raise HTTPException(503, "Usage delivery pending") from None
        await plane.call(tenant, f"outbox/{event}/ack", body={})
